# -*- coding: utf-8 -*-
"""Tk 界面与核心层之间的桥接（只属于 tk_app，不属于核心）。

职责：
- 用真实已落地的核心模块（models / config / errors / utils /
  adb.locator / adb.process / adb.parser / logging_setup /
  apk.parser / core.device_manager / core.install_engine /
  core.ftp_engine / core.events / core.export / core.pairing /
  ftp.scanner / ftp.client / ftp.endpoints / adb.client / adb.mdns）。
- 核心缺失即大声失败：启动时由 run_tk() 调 probe_core() 检查，
  缺任何一个模块/名字就弹框说明并退出，绝不静默降级、绝不用本地
  手写逻辑顶替核心（P1-7 已修：parse_apk_file / load_ftp_endpoints /
  save_ftp_endpoints / export_results_csv 的本地 fallback 已全部删除）。
- Tk 自有状态（预设 / 历史 / “不再提示”）存在设置目录旁的
  tk_state.json 里，与核心 settings.json 分开，不污染核心设置。
线程规则：本模块只在工作线程里调核心 / 发事件到 queue；绝不在
工作线程里碰任何 tkinter 控件。界面侧用 queue.Queue + after() 轮询。
"""
from __future__ import annotations

import importlib
import json
import queue
import threading
import time
from pathlib import Path

from ..adb.locator import find_adb
from ..config import Settings, SettingsStore
from ..errors import AdbNotFound, translate_install_failure
from ..logging_setup import get_logger
from ..models import (
    ApkInfo,
    ConnectionType,
    DeviceInfo,
    DeviceStatus,
    FtpEndpoint,
    FtpScanResult,
    InstallMode,
    ParseStatus,
)
from ..utils import format_duration, format_size, parse_ip_port, parse_subnet

log = get_logger(__name__)

APP_ROOT = Path(__file__).resolve().parent.parent.parent

# ---------------------------------------------------------------------------
# 核心模块探测：按架构文档约定的模块名 / 函数名探测
# ---------------------------------------------------------------------------
_OPTIONAL = {
    # 模块路径: 要用的名字（2026-11-29 按落地代码核对过）
    "adbinstall.apk.parser": ["parse_apk"],
    "adbinstall.core.device_manager": ["DeviceManager"],
    "adbinstall.core.install_engine": ["InstallEngine", "InstallOptions",
                                       "build_tasks", "precheck"],
    "adbinstall.core.ftp_engine": ["FtpPushEngine"],
    "adbinstall.core.events": ["TaskEvent", "LogEvent", "EngineEvent"],
    "adbinstall.core.export": ["export_csv"],
    "adbinstall.core.pairing": ["pair_wifi", "auto_connect_after_pair",
                                "validate_pair_inputs"],
    "adbinstall.ftp.scanner": ["scan_subnet", "local_subnet", "local_ip"],
    "adbinstall.ftp.client": ["FtpConnection"],
    "adbinstall.ftp.endpoints": ["load_endpoints", "save_endpoints"],
    "adbinstall.adb.client": ["AdbClient"],
    "adbinstall.adb.mdns": ["discover_mdns"],
}


def probe_core() -> dict[str, dict[str, bool]]:
    """探测各核心模块是否存在、名字是否对得上。只读，不改核心。"""
    status: dict[str, dict[str, bool]] = {}
    for mod, names in _OPTIONAL.items():
        try:
            m = importlib.import_module(mod)
        except ImportError:
            status[mod] = {n: False for n in names}
            continue
        status[mod] = {n: hasattr(m, n) for n in names}
    return status


def core_missing_summary(status: dict[str, dict[str, bool]] | None = None) -> list[str]:
    """返回缺失的核心能力（给界面状态栏 / 汇报用）。"""
    status = status or probe_core()
    missing: list[str] = []
    for mod, names in status.items():
        for name, ok in names.items():
            if not ok:
                missing.append(f"{mod}.{name}")
    return missing


def _optional(mod: str, name: str):
    try:
        m = importlib.import_module(mod)
    except ImportError:
        return None
    return getattr(m, name, None)


# ---------------------------------------------------------------------------
# 网段
# ---------------------------------------------------------------------------
def local_subnet() -> tuple[str, str]:
    """自动取本机所在网段。只用核心 ftp.scanner.local_subnet() /
    local_ip()（与核心同一事实来源）；核心调用失败时返回默认网段
    192.168.101.0/24，不自己重写网段算法。
    返回 (网段文本, 本机 IP)。"""
    scanner_local_subnet = _optional("adbinstall.ftp.scanner", "local_subnet")
    scanner_local_ip = _optional("adbinstall.ftp.scanner", "local_ip")
    if scanner_local_subnet is not None:
        try:
            subnet = scanner_local_subnet()
            ip = scanner_local_ip() if scanner_local_ip else ""
            return subnet, ip or ""
        except Exception:  # noqa: BLE001
            log.warning("核心 local_subnet 调用失败，改用默认网段")
    return "192.168.101.0/24", ""


# ---------------------------------------------------------------------------
# APK 解析 —— 直接调核心 apk.parser.parse_apk，无本地 fallback。
# 核心缺失时启动 gate 已拦截（见 run_tk）；解析失败只记 FAILED，不阻断安装。
# ---------------------------------------------------------------------------
def parse_apk_file(path: str) -> ApkInfo:
    from ..apk.parser import parse_apk

    p = Path(path)
    try:
        info = parse_apk(path)
        if isinstance(info, ApkInfo):
            return info
    except Exception as exc:  # noqa: BLE001 - 解析失败只降级，不阻断
        log.warning("APK 解析失败 %s：%s", path, exc)
        return ApkInfo(path=path, file_name=p.name,
                       file_size=p.stat().st_size if p.exists() else 0,
                       parse_status=ParseStatus.FAILED,
                       parse_error=f"解析失败：{exc}（仍可安装）")
    size = p.stat().st_size if p.exists() else 0
    return ApkInfo(path=path, file_name=p.name, file_size=size,
                   parse_status=ParseStatus.FAILED,
                   parse_error="APK 解析未返回结果（仍可安装）")


# ---------------------------------------------------------------------------
# adb 状态
# ---------------------------------------------------------------------------
def locate_adb(settings: Settings) -> tuple[str | None, str]:
    """返回 (adb 路径或 None, 状态文案)。"""
    try:
        found = find_adb(settings.adb_path, app_root=APP_ROOT)
        return found, f"ADB: ✓ 可用（{found}）"
    except AdbNotFound as exc:
        return None, f"ADB: ✗ 未找到——{exc}"
    except Exception as exc:  # noqa: BLE001
        return None, f"ADB: ✗ 检测失败——{exc}"


# ---------------------------------------------------------------------------
# 设备管理 / WiFi 连接 / 配对 —— 走核心 DeviceManager / pairing
# DeviceManager 是有状态的（_upsert 保留勾选与备注）：调用方应长期持有
# 同一个实例（见 make_device_manager），不要每次刷新都 new 一个。
# ---------------------------------------------------------------------------
def make_device_manager(adb_path: str | None):
    """建一个 DeviceManager（AdbClient 直传 adb_path）。核心缺失返回 None。"""
    DeviceManager = _optional("adbinstall.core.device_manager", "DeviceManager")
    AdbClient = _optional("adbinstall.adb.client", "AdbClient")
    if DeviceManager is None or AdbClient is None:
        return None
    try:
        return DeviceManager(AdbClient(adb_path, app_root=APP_ROOT))
    except Exception as exc:  # noqa: BLE001
        log.warning("创建 DeviceManager 失败：%s", exc)
        return None


def refresh_devices_thread(manager, event_q: "queue.Queue[dict]",
                           cancel: threading.Event) -> None:
    """核心 DeviceManager.refresh()（并行取属性，单台失败不拖垮整批）。

    完成后发 {"kind": "devices", "devices": [...]}；
    失败发 {"kind": "devices_error", "detail": ...}。
    """
    if manager is None:
        event_q.put({"kind": "core_missing", "what": "core.device_manager",
                     "detail": "设备管理核心不可用（core/device_manager.py 缺失或加载失败），暂不能刷新设备。"})
        return
    try:
        devices = manager.refresh(cancel=cancel)
        event_q.put({"kind": "devices", "devices": list(devices)})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "devices_error", "detail": str(exc)})


def connect_wifi_thread(manager, address: str,
                        event_q: "queue.Queue[dict]") -> None:
    """核心 DeviceManager.connect_wifi()。失败返回 None，但原文存在
    manager.last_connect_error 里，界面读它展示（修审计 B9）；成功发 wifi_connected。"""
    if manager is None:
        event_q.put({"kind": "core_missing", "what": "core.device_manager",
                     "detail": "设备管理核心不可用，暂不能连接 WiFi 设备。"})
        return
    try:
        dev = manager.connect_wifi(address)
        if dev is None:
            raw = getattr(manager, "last_connect_error", None) or ""
            raise RuntimeError(
                "连接失败：adb connect 未成功，或连接后状态不是 device"
                "（可能未授权，请在手机上点“允许 USB 调试”）"
                + (f"；adb 原文：{raw}" if raw else ""))
        event_q.put({"kind": "wifi_connected", "device": dev})
    except Exception as exc:  # noqa: BLE001
        from ..errors import translate_device_error
        event_q.put({"kind": "wifi_error",
                     "detail": translate_device_error(str(exc))})


def disconnect_wifi_thread(manager, devices: list,
                           event_q: "queue.Queue[dict]") -> None:
    """核心 DeviceManager.disconnect()：WiFi 才调 adb disconnect；
    USB 只从列表移除（核心行为）。"""
    if manager is None:
        event_q.put({"kind": "core_missing", "what": "core.device_manager",
                     "detail": "设备管理核心不可用，暂不能断开设备。"})
        return
    try:
        for dev in devices:
            try:
                manager.disconnect(dev)
            except Exception as exc:  # noqa: BLE001
                log.warning("断开 %s 失败：%s", dev.id, exc)
        event_q.put({"kind": "wifi_disconnected",
                     "ids": [d.id for d in devices]})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "devices_error", "detail": str(exc)})


def pair_wifi_thread(adb_path: str, pair_host: str, code: str,
                     event_q: "queue.Queue[dict]") -> None:
    """核心 pairing.pair_wifi() + auto_connect_after_pair()。

    pair_wifi 返回 (ok, 原文)；成功后自动连接三步（mDNS → 5555-5564
    每端口独立超时 1.5s → adb devices 匹配），返回 IP:端口或 None。
    """
    pair_wifi = _optional("adbinstall.core.pairing", "pair_wifi")
    auto_connect = _optional("adbinstall.core.pairing", "auto_connect_after_pair")
    if pair_wifi is None or auto_connect is None:
        event_q.put({"kind": "core_missing", "what": "core.pairing",
                     "detail": "配对核心不可用（core/pairing.py 缺失或加载失败），暂不能配对。"})
        return
    try:
        ok, raw = pair_wifi(adb_path, pair_host, code)
        if not ok:
            from ..errors import translate_pairing_failure
            raise RuntimeError(translate_pairing_failure(raw))
        ip, _port = parse_ip_port(pair_host, default_port=0)
        connected = auto_connect(adb_path, ip)
        if connected:
            event_q.put({"kind": "pair_done", "detail":
                         f"配对成功，已自动连接：{connected}",
                         "connect_target": connected})
        else:
            event_q.put({"kind": "pair_done", "detail":
                         "配对成功，但未能自动连接。请在手机“无线调试”页查看主端口号，"
                         f"手动连接 {ip}:5555",
                         "connect_target": f"{ip}:5555"})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "pair_error", "detail": str(exc)})


# ---------------------------------------------------------------------------
# FTP 扫描 —— 必须走核心 ftp/scanner.py，没有就不扫（不自己重写扫描器）
# ---------------------------------------------------------------------------
def scan_subnet_thread(network_text: str, port: int,
                       event_q: "queue.Queue[dict]",
                       cancel: threading.Event,
                       workers: int = 64, tcp_timeout: float = 0.5,
                       adb_devices: list | None = None) -> None:
    """调核心扫描器。回调全部翻译成 queue 事件。

    落地签名（ftp/scanner.py）：
    scan_subnet(subnet, ports=(2121, 21), workers=64, tcp_timeout=0.5,
                cancel_event, on_result, on_progress, adb_devices=None,
                batch_size=10, batch_interval=0.2) -> list[FtpScanResult]
    - on_result 收到的是一批结果（list[FtpScanResult]），每攒 10 条或 0.2 秒发一次；
    - on_progress(scanned, total, found) 三个参数；
    - 传 adb_devices 后核心直接填 matched_device_id（展示层关联）。
    """
    scan_subnet = _optional("adbinstall.ftp.scanner", "scan_subnet")
    if scan_subnet is None:
        event_q.put({"kind": "core_missing", "what": "ftp/scanner.py",
                     "detail": "局域网 FTP 扫描核心不可用（ftp/scanner.py 缺失或加载失败），"
                               "暂不能扫描。请先用“手动添加 FTP 设备”。"})
        return
    try:
        hosts = parse_subnet(network_text)
    except ValueError as exc:
        event_q.put({"kind": "scan_error", "detail": str(exc)})
        return
    started = time.monotonic()
    found_count = [0]

    def _on_result(batch) -> None:
        # 核心批量回传：batch 是 list[FtpScanResult]
        items = batch if isinstance(batch, list) else [batch]
        for result in items:
            found_count[0] += 1
            event_q.put({"kind": "scan_result", "result": result})

    def _on_progress(scanned: int, total: int, found: int) -> None:
        event_q.put({"kind": "scan_progress", "scanned": scanned,
                     "total": total, "found": found,
                     "elapsed": time.monotonic() - started})

    try:
        ports = (port, 21) if port != 21 else (21,)
        scan_subnet(network_text, ports=ports, workers=workers,
                    tcp_timeout=tcp_timeout, cancel_event=cancel,
                    on_result=_on_result, on_progress=_on_progress,
                    adb_devices=adb_devices)
        event_q.put({"kind": "scan_done", "found": found_count[0],
                     "scanned": len(hosts),
                     "elapsed": time.monotonic() - started,
                     "cancelled": cancel.is_set()})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "scan_error",
                     "detail": f"扫描核心调用失败（API 可能与文档约定不一致）：{exc}"})


# ---------------------------------------------------------------------------
# mDNS 局域网发现（P1-17）—— 只复用核心 adb/mdns.discover_mdns，不自己解析
# ---------------------------------------------------------------------------
def discover_mdns_thread(adb_path: str, event_q: "queue.Queue[dict]") -> None:
    """调核心 discover_mdns(adb_path)，返回 MdnsDevice 列表。
    无 adb / 无服务时返回空列表，不报错。"""
    from ..adb.mdns import discover_mdns

    if not adb_path:
        event_q.put({"kind": "mdns_error", "detail": "ADB 未找到，无法做局域网发现。"})
        return
    try:
        devices = discover_mdns(adb_path)
        event_q.put({"kind": "mdns_result", "devices": list(devices)})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "mdns_error", "detail": f"局域网发现失败：{exc}"})


# ---------------------------------------------------------------------------
# 装后核对 / 已装版本对比（M1 / M4 最小可用版）—— 只调核心
# AdbClient.get_installed_version(device_id, package)。
# ---------------------------------------------------------------------------
def verify_installed_thread(adb_path: str, checks: list[dict],
                            event_q: "queue.Queue[dict]") -> None:
    """checks: [{task_id, device_id, package, version_name, version_code}]。
    每项发 {"kind": "verify_result", task_id, state, installed_name,
    installed_code}，state 为 verified / mismatch / unverified。
    核对失败不改任务的 SUCCESS 状态，只追加验证标记。"""
    from ..adb.client import AdbClient

    client = AdbClient(adb_path, app_root=APP_ROOT)
    for c in checks:
        try:
            name, code = client.get_installed_version(c["device_id"], c["package"])
        except Exception as exc:  # noqa: BLE001
            log.warning("核对 %s / %s 失败：%s", c["device_id"], c["package"], exc)
            name, code = None, None
        if name is None and code is None:
            state = "unverified"
        elif (c.get("version_name") and name != c["version_name"]) or (
                c.get("version_code") is not None and code is not None
                and code != c["version_code"]):
            state = "mismatch"
        else:
            state = "verified"
        event_q.put({"kind": "verify_result", "task_id": c["task_id"],
                     "state": state, "installed_name": name,
                     "installed_code": code})


def installed_versions_thread(adb_path: str, device_ids: list[str],
                              packages: list[str],
                              event_q: "queue.Queue[dict]") -> None:
    """查每台设备上各包的已装版本。发 {"kind": "installed_versions",
    "rows": [{device_id, package, version_name, version_code}]}。"""
    from ..adb.client import AdbClient

    client = AdbClient(adb_path, app_root=APP_ROOT)
    rows: list[dict] = []
    for dev_id in device_ids:
        for pkg in packages:
            try:
                name, code = client.get_installed_version(dev_id, pkg)
            except Exception as exc:  # noqa: BLE001
                log.warning("查已装版本 %s / %s 失败：%s", dev_id, pkg, exc)
                name, code = None, None
            rows.append({"device_id": dev_id, "package": pkg,
                         "version_name": name, "version_code": code})
    event_q.put({"kind": "installed_versions", "rows": rows})


# ---------------------------------------------------------------------------
# 卸载旧版再装（M6）—— 只调核心 adb 进程层 run_adb uninstall。
# 调用方必须先做二次确认弹窗（会丢失应用数据）。
# ---------------------------------------------------------------------------
def uninstall_thread(adb_path: str, device_id: str, package: str,
                     task_id: str, event_q: "queue.Queue[dict]") -> None:
    from ..adb.process import run_adb

    try:
        res = run_adb(adb_path, ["-s", device_id, "uninstall", package])
        ok = res.exit_code == 0 and "success" in res.combined.lower()
        event_q.put({"kind": "uninstall_done", "task_id": task_id,
                     "ok": ok, "detail": res.combined.strip()[:500]})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "uninstall_done", "task_id": task_id,
                     "ok": False, "detail": str(exc)})


# ---------------------------------------------------------------------------
# Tk 自有状态：预设 / 历史 / “不再提示”（存在设置目录旁的 tk_state.json，
# 与核心 settings.json 分开；密码绝不进这里）。
# ---------------------------------------------------------------------------
def tk_state_path(settings_path: Path | None = None) -> Path:
    if settings_path:
        return Path(settings_path).parent / "tk_state.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "tk_state.json"


def load_tk_state(settings_path: Path | None = None) -> dict:
    path = tk_state_path(settings_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_tk_state(state: dict, settings_path: Path | None = None) -> None:
    path = tk_state_path(settings_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # noqa: BLE001
        log.warning("保存 Tk 状态失败：%s", exc)


def prune_history(history: list[dict], keep_days: int = 90,
                  max_entries: int = 100) -> list[dict]:
    cutoff = time.time() - keep_days * 86400
    kept = [h for h in history if h.get("ended_at", 0) >= cutoff]
    return kept[-max_entries:]



# ---------------------------------------------------------------------------
# 安装 / 推送引擎 —— 必须走核心 InstallEngine / FtpPushEngine
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 安装 / 推送引擎 —— 走核心 InstallEngine / FtpPushEngine（落地签名）
# ---------------------------------------------------------------------------
def build_options(settings: Settings):
    """按设置拼 InstallOptions（单一事实来源：config.Settings）。"""
    InstallOptions = _optional("adbinstall.core.install_engine", "InstallOptions")
    if InstallOptions is None:
        return None
    return InstallOptions(
        replace=settings.install_replace,
        grant=settings.grant_permissions,
        downgrade=settings.allow_downgrade,
        test_only=settings.allow_test_packages,
        launch_after=settings.launch_after_install,
        usb_concurrency=settings.usb_concurrency,
        wifi_concurrency=settings.wifi_concurrency,
        global_concurrency=settings.global_concurrency)


def precheck_problems(devices, apks, options) -> list[str]:
    """核心 precheck（不调 adb）：返回问题列表，空表示可开始。"""
    precheck = _optional("adbinstall.core.install_engine", "precheck")
    if precheck is None:
        return []
    try:
        return list(precheck(devices, apks, options))
    except Exception as exc:  # noqa: BLE001
        log.warning("precheck 调用失败：%s", exc)
        return []


class EngineRunner:
    """在工作线程里跑核心引擎；回调翻译成 queue 事件。

    落地 API（core/install_engine.py、core/ftp_engine.py）：
    - InstallEngine(adb_path, options, executor=None,
                    on_task, on_log, on_engine)
    - FtpPushEngine(endpoints, ftp_parallel=3, connection_factory=None,
                    on_task, on_log, on_engine)
    - tasks = build_tasks(devices, apks, mode)  # 模块级函数
    - engine.run(tasks) -> RunSummary  # 同步阻塞，跑在工作线程里
    - engine.cancel()  # 置位事件，在跑的 adb 被杀进程
    - engine.retry_failed() -> list[InstallTask]  # 只重置，不重跑；
      重跑由本类再调一次 run(failed)
    - 回调：TaskEvent(task_id, status, message, progress, bytes_sent,
      bytes_total, completed, total)、LogEvent(text, level)、
      EngineEvent(kind="started"/"finished", summary=dict)
    - 注意：TaskEvent 里没有 raw_output / duration，详情窗要到
      engine.tasks 里按 task_id 找 InstallTask 拿（见 find_task）。
    """

    def __init__(self, event_q: "queue.Queue[dict]"):
        self.event_q = event_q
        self.cancel_event = threading.Event()
        # M10 暂停：置位后，在跑的任务跑完当前这一个，排队的在任务边界等待；
        # 暂停不杀进程、不丢 .part 续传点。由注入的 executor / factory 在
        # 每个任务开始前检查（核心引擎本身无 pause 入口，Tk 不改核心）。
        self.pause_event = threading.Event()
        self.engine = None
        self._thread: threading.Thread | None = None

    def pause(self) -> None:
        self.pause_event.set()

    def resume(self) -> None:
        self.pause_event.clear()

    @property
    def is_paused(self) -> bool:
        return self.pause_event.is_set()

    @property
    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def join(self, timeout: float | None = None) -> bool:
        """等待引擎线程真正结束；返回 True 表示已结束。"""
        t = self._thread
        if t is None:
            return True
        t.join(timeout=timeout)
        return not t.is_alive()

    def _wait_if_paused(self, cancel: threading.Event) -> None:
        """暂停时在任务边界等待；等待期间被取消则抛 AdbCancelledError，
        由引擎标为 SKIPPED。先查取消再查暂停，避免 cancel() 清掉暂停
        标志后等待线程悄悄正常返回。"""
        from ..errors import AdbCancelledError

        while True:
            if cancel.is_set():
                raise AdbCancelledError("已取消")
            if not self.pause_event.is_set():
                return
            time.sleep(0.2)

    # -- 回调：核心调它们，本方法只往 queue 里放事件 ----------------------
    def _on_task(self, event) -> None:
        try:
            self.event_q.put({"kind": "task",
                              "task_id": getattr(event, "task_id", ""),
                              "status": getattr(event, "status", ""),
                              "message": getattr(event, "message", ""),
                              "progress": getattr(event, "progress", None),
                              "completed": getattr(event, "completed", 0),
                              "total": getattr(event, "total", 0),
                              "bytes_sent": getattr(event, "bytes_sent", 0),
                              "bytes_total": getattr(event, "bytes_total", 0)})
        except Exception:  # noqa: BLE001
            pass

    def _on_log(self, event) -> None:
        text = getattr(event, "text", None)
        if text is None:
            text = str(event)
        self.event_q.put({"kind": "log", "text": text})

    def _on_engine(self, event) -> None:
        self.event_q.put({"kind": "engine",
                          "event": str(getattr(event, "kind", event)),
                          "summary": getattr(event, "summary", None)})

    @property
    def tasks(self) -> list:
        engine = self.engine
        return list(getattr(engine, "tasks", []) or [])

    def find_task(self, task_id: str):
        for t in self.tasks:
            if getattr(t, "id", "") == task_id:
                return t
        return None

    def start(self, mode: InstallMode, devices: list[DeviceInfo],
              apks: list[ApkInfo], settings: Settings,
              adb_path: str | None = None,
              endpoints: dict | None = None) -> bool:
        """启动一次运行。核心缺失时返回 False 并已发事件说明原因。"""
        if self._thread and self._thread.is_alive():
            return False
        self.cancel_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(mode, devices, apks, settings, adb_path, endpoints),
            daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> None:
        self.cancel_event.set()
        self.pause_event.clear()  # 取消时先解除暂停，让等待中的任务能退出
        engine = self.engine
        if engine is not None:
            try:
                engine.cancel()
            except Exception:  # noqa: BLE001
                pass

    def retry_failed(self) -> bool:
        """只重试 FAILED（SKIPPED 不重试，核心语义）。成功时在后台线程
        重跑失败任务并返回 True；无引擎 / 无失败项返回 False。"""
        engine = self.engine
        if engine is None:
            return False
        try:
            failed = engine.retry_failed()
        except Exception as exc:  # noqa: BLE001
            self.event_q.put({"kind": "core_api_mismatch", "what": "retry_failed",
                             "detail": str(exc)})
            return False
        if not failed:
            return False
        self.cancel_event.clear()

        def _rerun():
            try:
                engine.run(failed)
            except Exception as exc:  # noqa: BLE001
                self.event_q.put({"kind": "core_api_mismatch",
                                 "what": "retry_run", "detail": str(exc)})
                self.event_q.put({"kind": "engine", "event": "error",
                                  "summary": None})

        self._thread = threading.Thread(target=_rerun, daemon=True)
        self._thread.start()
        return True

    # -- 内部 ----------------------------------------------------------------
    def _run(self, mode: InstallMode, devices, apks, settings: Settings,
             adb_path: str | None, endpoints: dict | None) -> None:
        try:
            if mode == InstallMode.ADB:
                InstallEngine = _optional("adbinstall.core.install_engine",
                                          "InstallEngine")
                build_tasks = _optional("adbinstall.core.install_engine",
                                        "build_tasks")
                options = build_options(settings)
                if InstallEngine is None or build_tasks is None or options is None:
                    raise ImportError("core.install_engine 不可用")
                if not adb_path:
                    raise RuntimeError("ADB 未找到：请先安装 platform-tools "
                                       "或在设置里指定 adb 路径")
                tasks = build_tasks(devices, apks, mode)
                # 暂停实现：注入 executor 包装核心 install_apk，在每个任务
                # 开始前检查 pause_event；安装逻辑本身仍是核心的。
                from ..adb.client import AdbClient
                from ..adb.installer import install_apk

                client = AdbClient(adb_path, app_root=APP_ROOT)
                runner = self

                def _adb_executor(task, cancel):
                    runner._wait_if_paused(cancel)
                    return install_apk(
                        adb_path, task.device.id, task.apk,
                        replace=options.replace, grant=options.grant,
                        downgrade=options.downgrade,
                        test_only=options.test_only,
                        launch_after=options.launch_after, cancel=cancel,
                        on_line=lambda line, _t=task: runner._on_log(
                            f"[{_t.device.id}] {line}"),
                        client=client)

                engine = InstallEngine(adb_path, options, executor=_adb_executor,
                                       on_task=self._on_task,
                                       on_log=self._on_log,
                                       on_engine=self._on_engine)
            else:
                FtpPushEngine = _optional("adbinstall.core.ftp_engine",
                                          "FtpPushEngine")
                build_tasks = _optional("adbinstall.core.install_engine",
                                        "build_tasks")
                if FtpPushEngine is None or build_tasks is None:
                    raise ImportError("core.ftp_engine 不可用")
                tasks = build_tasks(devices, apks, mode)
                # 暂停实现：包装 connection_factory，在每个任务连接前检查
                # pause_event；传输本身仍是核心 FtpConnection。
                from ..errors import TransferCancelled
                from ..ftp.client import FtpConnection

                runner = self

                def _ftp_factory(ep):
                    runner._wait_if_paused(runner.cancel_event)
                    if runner.cancel_event.is_set():
                        raise TransferCancelled("已取消")
                    return FtpConnection(ep)

                engine = FtpPushEngine(endpoints or {},
                                       ftp_parallel=settings.ftp_concurrency,
                                       connection_factory=_ftp_factory,
                                       on_task=self._on_task,
                                       on_log=self._on_log,
                                       on_engine=self._on_engine)
            self.engine = engine
            engine.run(tasks)
        except ImportError as exc:
            self.event_q.put({"kind": "core_missing", "what": "engine",
                             "detail": f"{'安装' if mode == InstallMode.ADB else '推送'}引擎核心"
                                       f"不可用（{exc}），暂不能开始。"})
            self.event_q.put({"kind": "engine", "event": "not_started",
                              "summary": None})
        except Exception as exc:  # noqa: BLE001
            log.exception("引擎运行失败")
            self.event_q.put({"kind": "core_api_mismatch", "what": "engine",
                             "detail": f"引擎调用失败：{exc}"})
            self.event_q.put({"kind": "engine", "event": "error", "summary": None})

# ---------------------------------------------------------------------------
# 导出 CSV —— 只走核心 core/export.export_csv，无本地 fallback。
# 入参必须是 InstallTask 列表；拿不到任务时由调用方提示，不静默写一份
# 字段不全的 CSV。
# ---------------------------------------------------------------------------
def load_ftp_endpoints(raw: dict | None) -> dict:
    """核心 ftp.endpoints.load_endpoints。核心缺失时抛错（启动 gate 已拦截）。"""
    from ..ftp.endpoints import load_endpoints

    return load_endpoints(raw)


def save_ftp_endpoints(endpoints: dict, remember_password: bool) -> dict:
    """核心 ftp.endpoints.save_endpoints。核心缺失时抛错。"""
    from ..ftp.endpoints import save_endpoints

    return save_endpoints(endpoints, remember_password)


def export_results_csv(tasks, path: Path) -> Path:
    """导出 CSV，只走核心 core.export.export_csv(tasks, path)。
    tasks 为空时抛 ValueError，由调用方提示。"""
    from ..core.export import export_csv
    from ..models import InstallTask

    tasks = [t for t in (tasks or []) if isinstance(t, InstallTask)]
    if not tasks:
        raise ValueError("没有可导出的安装任务（引擎未产出任务对象）。")
    return Path(export_csv(tasks, path))


__all__ = [
    "APP_ROOT", "EngineRunner", "Settings", "SettingsStore",
    "build_options", "connect_wifi_thread", "core_missing_summary",
    "discover_mdns_thread", "disconnect_wifi_thread", "export_results_csv",
    "format_duration", "format_size", "installed_versions_thread",
    "load_ftp_endpoints", "load_tk_state", "local_subnet", "locate_adb",
    "make_device_manager", "pair_wifi_thread", "parse_apk_file",
    "parse_ip_port", "parse_subnet", "precheck_problems", "probe_core",
    "prune_history", "refresh_devices_thread", "save_ftp_endpoints",
    "save_tk_state", "scan_subnet_thread", "tk_state_path",
    "translate_install_failure", "uninstall_thread",
    "verify_installed_thread",
]

# 与架构文档约定不一致处（2026-11-29 按落地代码核对，核心不改，Tk 侧适配）：
# 1. 架构 §2.1/§6.4 说 core/events.py 有 ProgressEvent/DeviceEvent/ScanEvent，
#    落地为 TaskEvent/LogEvent/EngineEvent/ScanEvent（名字不同，字段基本一致）。
# 2. 架构没写引擎构造签名；落地为 InstallEngine(adb_path, options,
#    on_task/on_log/on_engine) + 模块级 build_tasks(devices, apks, mode) +
#    engine.run(tasks)，重试 retry_failed() 只重置不重跑，需再调 run(failed)。
# 3. 架构 §9.2 说扫描 on_result 逐条回传；落地为批量回传（list，每攒 10 条或
#    0.2 秒一次），on_progress(scanned, total, found) 为三个参数。
# 4. 架构 §2 树状图把 config 放在 adbinstall/config.py，§10.1 又写
#    core/config.py；落地在 adbinstall/config.py（Tk 用后者）。
# 5. 架构 §9.2 扫描并发 64 / 超时 0.5s / 目标 3–6 秒；UX §6.1 写并发 32 /
#    超时 800ms / 10–20 秒。落地核心用 64 / 0.5s / 3–6 秒；Tk 默认值跟核心
#    （设置里可改），README 按任务要求写 3–6 秒。
# 6. 架构 §8.2 说 FTP 传输超时“空闲 60s 断开”；落地 ftp/client 细节以
#    核心代码为准，Tk 不复述具体数值。

