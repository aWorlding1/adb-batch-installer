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
- Tk 自有状态（仅 Tk 专属项，如“不再提示”）存在设置目录旁的
  tk_state.json 里，与核心 settings.json 分开，不污染核心设置。
  预设 / 历史走核心存储（见本模块“预设 / 历史统一存储”一节），与
  Qt 共用同一份 presets.json / history.json。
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
                                       "build_tasks", "precheck",
                                       "storage_precheck"],
    "adbinstall.core.ftp_engine": ["FtpPushEngine"],
    "adbinstall.core.events": ["TaskEvent", "LogEvent", "EngineEvent"],
    "adbinstall.core.export": ["export_csv"],
    "adbinstall.core.pairing": ["pair_wifi", "auto_connect_after_pair",
                                "validate_pair_inputs"],
    "adbinstall.ftp.scanner": ["scan_subnet", "scan_with_cache", "ScanCache",
                               "local_subnet", "local_ip"],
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
                       adb_devices: list | None = None,
                       cache_path: "Path | str | None" = None,
                       cache_ttl_seconds: int = 600,
                       ports: tuple[int, ...] | list[int] | None = None) -> None:
    """调核心扫描器（P1-1：走 scan_with_cache，不再全扫）。

    v6 M6：ports 为扫描端口列表（唯一来源是设置里的 ftp_scan_ports，
    调用方用 ftp.scanner.get_default_scan_ports(settings) 取）；传了
    ports 就用它，不传时按旧口径由 port 推导（port, 21），保持旧调用方
    与旧测试可用。缓存文件落盘到设置目录（与 Qt 同一目录、同一文件名
    ftp_scan_cache.json，见 scan_cache_path）；第二次扫描先回传缓存里
    已确认的设备，再全扫补新设备。缓存绝不代替全扫。
    回调全部翻译成 queue 事件（与原来 scan_subnet 版事件形状一致）。
    """
    scan_with_cache = _optional("adbinstall.ftp.scanner", "scan_with_cache")
    if scan_with_cache is None:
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
        if ports is not None:
            scan_ports = tuple(int(p) for p in ports)
        elif isinstance(port, (list, tuple)):
            scan_ports = tuple(int(p) for p in port)
        else:
            scan_ports = (port, 21) if port != 21 else (21,)
        cache = scan_cache(cache_path=cache_path,
                           ttl_seconds=cache_ttl_seconds)
        scan_with_cache(network_text, cache, ports=scan_ports, workers=workers,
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
# M9 扫描缓存：缓存文件与 Qt 同一目录、同一文件名
# ---------------------------------------------------------------------------
SCAN_CACHE_PATH: Path | None = None   # 测试可覆盖：指向临时 ftp_scan_cache.json


def scan_cache_path(settings_path: Path | None = None,
                    cache_path: "Path | str | None" = None) -> Path:
    """扫描缓存文件路径：设置目录下的 ftp_scan_cache.json（与 Qt 同一份文件）。"""
    if cache_path is not None:
        return Path(cache_path)
    if SCAN_CACHE_PATH is not None:
        return Path(SCAN_CACHE_PATH)
    if settings_path:
        return Path(settings_path).parent / "ftp_scan_cache.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "ftp_scan_cache.json"


def scan_cache(settings_path: Path | None = None,
               cache_path: "Path | str | None" = None,
               ttl_seconds: int = 600):
    """核心 ScanCache（落盘到 ftp_scan_cache.json，TTL 默认 600 秒）。"""
    from ..ftp.scanner import ScanCache

    return ScanCache(cache_file=scan_cache_path(settings_path, cache_path),
                     ttl_seconds=ttl_seconds)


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
# Tk 自有状态：只剩 Tk 专属项（如“不再提示”），存在设置目录旁的
# tk_state.json 里，与核心 settings.json 分开，不污染核心设置。
# 预设 / 历史（v4 M3）不再存这里：Tk 与 Qt 共用核心
# core/presets.py（presets.json）与 core/history.py（history.json），
# 见下节“预设 / 历史统一存储”；旧 tk_state.json 里的预设/历史由
# migrate_legacy_tk_state() 在首次启动时迁进核心文件。
# ---------------------------------------------------------------------------
def tk_state_path(settings_path: Path | None = None) -> Path:
    if settings_path:
        return Path(settings_path).parent / "tk_state.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "tk_state.json"


def load_tk_state(settings_path: Path | None = None) -> dict:
    """读 Tk 专属状态。文件损坏时按核心同款口径隔离为
    tk_state.corrupt.<时间戳>.json（毫秒 + 随机后缀），并返回 {}，
    不静默丢掉旧文件（P2-19）。文件不存在返回 {}，不隔离。"""
    path = tk_state_path(settings_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("tk_state.json 顶层不是对象")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        stamp = (time.strftime("%Y%m%d_%H%M%S")
                 + f"_{int(time.time() * 1000) % 1000:03d}_{time.time_ns() % 0xFFFF:04x}")
        corrupt = path.with_name(f"tk_state.corrupt.{stamp}.json")
        try:
            path.replace(corrupt)
        except OSError:
            corrupt = None
        log.warning("tk_state.json 损坏（%s），已隔离为 %s 并恢复空状态",
                    exc, corrupt)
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
    """仅作兼容保留：历史保留/清理以核心 HistoryStore.prune() 为准，
    新代码不再调本函数（_append_history 已改走核心 HistoryStore）。"""
    cutoff = time.time() - keep_days * 86400
    kept = [h for h in history if h.get("ended_at", 0) >= cutoff]
    return kept[-max_entries:]


# ---------------------------------------------------------------------------
# 预设 / 历史统一存储（v4 M3）—— Tk 与 Qt 共用同一份核心文件
#
# 路径（与 Qt 的 qt_app/core_adapter._presets_path/_history_path 完全一致）：
#   default_settings_dir() / "presets.json"   （核心 PresetStore 默认路径）
#   default_settings_dir() / "history.json"   （核心 HistoryStore 默认路径）
# 即 settings.json 旁边。settings_path 传入时取其所在目录（测试用）。
# PRESETS_PATH / HISTORY_PATH 为测试覆盖点（与 Qt 侧同名变量对应）。
# 每次调用都 new 一个 Store（现读现写），不长期持有，避免 Qt/CLI 在
# Tk 运行期间写入后 Tk 读到旧快照。
# 损坏隔离：只走核心 PresetStore/HistoryStore 自带的隔离逻辑（损坏文件
# 改名 *.corrupt.<时间戳>.json 并恢复空数据），Tk 侧不另写静默恢复。
# ---------------------------------------------------------------------------
PRESETS_PATH: Path | None = None   # 测试可覆盖：指向临时 presets.json
HISTORY_PATH: Path | None = None   # 测试可覆盖：指向临时 history.json


def _presets_path(settings_path: Path | None = None) -> Path:
    if PRESETS_PATH is not None:
        return Path(PRESETS_PATH)
    if settings_path:
        return Path(settings_path).parent / "presets.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "presets.json"


def _history_path(settings_path: Path | None = None) -> Path:
    if HISTORY_PATH is not None:
        return Path(HISTORY_PATH)
    if settings_path:
        return Path(settings_path).parent / "history.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "history.json"


def preset_store(settings_path: Path | None = None):
    """核心 PresetStore（与 Qt 同一份 presets.json）。"""
    from ..core.presets import PresetStore

    return PresetStore(_presets_path(settings_path))


def history_store(settings_path: Path | None = None):
    """核心 HistoryStore（与 Qt 同一份 history.json）。"""
    from ..core.history import HistoryStore

    return HistoryStore(_history_path(settings_path))


def list_preset_names(settings_path: Path | None = None) -> list[str]:
    return preset_store(settings_path).list_names()


def load_preset(name: str, settings_path: Path | None = None) -> dict | None:
    """读一个预设，返回核心 Preset.to_dict() 形状的 dict，不存在返回 None。"""
    p = preset_store(settings_path).get(name)
    return p.to_dict() if p is not None else None


def save_preset(preset: dict, settings_path: Path | None = None) -> dict:
    """存一个核心形状的预设 dict。返回写盘后读回的 dict。"""
    from ..core.presets import Preset

    store = preset_store(settings_path)
    store.put(Preset.from_dict(dict(preset)))
    got = store.get(preset.get("name", ""))
    return got.to_dict() if got is not None else dict(preset)


def save_preset_from_selection(name: str, devices, apks, options: dict,
                               mode: str, settings_path: Path | None = None) -> dict:
    """从当前选中设备/APK 建核心预设并保存（只存元数据，不存密码）。
    mode 用 Qt 一致的小写串（"adb"/"ftp"；混合批次由两路选中决定）。"""
    from ..core.presets import preset_from_selection

    preset = preset_from_selection(name, list(devices), list(apks),
                                   dict(options or {}), mode)
    preset_store(settings_path).put(preset)
    return preset.to_dict()


def delete_preset(name: str, settings_path: Path | None = None) -> bool:
    return bool(preset_store(settings_path).delete(name))


def resolve_preset(preset: dict, devices, apks,
                   settings_path: Path | None = None) -> dict:
    """核心 PresetStore.resolve()：返回 {"devices", "apks",
    "missing_devices", "missing_apks"}；matched 是 DeviceInfo/ApkInfo 对象，
    missing 是 PresetDevice/PresetApk 对象。"""
    from ..core.presets import Preset

    return preset_store(settings_path).resolve(
        Preset.from_dict(dict(preset)), list(devices), list(apks))


def list_history(limit: int = 100,
                 settings_path: Path | None = None) -> list[dict]:
    """核心历史记录，按时间倒序（最新的在前）。"""
    return history_store(settings_path).list_runs(limit=limit)


def record_history_run(record: dict,
                       settings_path: Path | None = None) -> dict:
    """往核心 history.json 追加一条运行记录（90 天保留由核心 prune 执行）。"""
    return history_store(settings_path).record_run(dict(record))


def delete_history_entry(rec, settings_path: Path | None = None) -> bool:
    """删一条核心历史记录。rec 是记录 dict（按 started_at+ended_at+mode
    匹配）；传 str 时按旧版 id 匹配。走核心 HistoryStore 的正式删除接口。"""
    store = history_store(settings_path)
    if isinstance(rec, str):
        return store.delete_by_id(rec)
    return store.delete_entry(rec.get("started_at"), rec.get("ended_at"),
                              rec.get("mode"))


def build_run_record(summary, tasks, preset_name: str = "") -> dict:
    """核心 build_run_record(summary: RunSummary, tasks)：一次运行转历史记录
    （白名单字段，无密码）。"""
    from ..core.history import build_run_record as _build

    return _build(summary, tasks, preset_name=preset_name)


# ---------------------------------------------------------------------------
# 旧 tk_state.json 迁移（v4 M3，首次启动一次）
#
# 旧格式（v3 Tk 自有状态）：
#   presets: {name: {"mode": "ADB"/"FTP", "device_ids": [id...],
#                     "apk_keys": ["包名|版本码|路径"...],
#                     "options": {"replace"/"grant"/"downgrade"/
#                                 "test_only"/"launch_after"}}}
#   history: [{ended_at, mode, devices:[展示名], apks:[展示名],
#              success/pushed/failed/skipped, duration,
#              device_ids:[...], apk_keys:["包名|版本码|路径"...]}]
# 迁移规则（写死，不静默取舍）：
#   - 预设：同名冲突时以核心文件为准（已在核心里的预设不动，旧的跳过并记日志）；
#     其余原样转核心 Preset 形状写入。
#   - 历史：按 (started_at, ended_at, mode) 去重，核心里已有的跳过；其余转
#     核心记录形状写入（started_at = ended_at - duration；缺失的核对计数
#     补 0；tasks 明细为空——旧格式没有逐任务状态，不伪造；
#     device_ids/apk_keys/devices/apks 旧字段原样保留在记录里，供 Tk 重跑
#     与展示回落使用，HistoryStore 只过滤密码类字段）。
#   - 字段脏到无法解析的记录（ended_at 非数字等）跳过并记 warning，不阻断
#     其余记录；迁移不因单条脏记录失败。
#   - 迁移完成后：tk_state.json 里若还有 Tk 专属键（如
#     dont_show_ftp_warning），只把已迁走的 presets/history 分支清掉，
#     原文件留着继续用，不改名；专属键一个不剩时才把整个文件改名
#     tk_state.json.bak（已存在则加时间戳后缀），不删除。改名后文件即
#     消失，下次启动无旧数据可迁——迁移天然幂等；即使旧文件被恢复回来
#     再迁一次，去重规则也会阻止重复导入。
#   - tk_state.json 里没有 presets/history 分支（或都为空）时不做任何事，
#     不改名——文件里剩下的 Tk 专属状态（如 dont_show_ftp_warning）继续用。
# ---------------------------------------------------------------------------
def _legacy_preset_to_core(name: str, data: dict):
    """旧 Tk 预设 dict → 核心 Preset。"""
    from ..core.presets import Preset, PresetApk, PresetDevice

    devices = [PresetDevice(device_id=str(d))
               for d in (data.get("device_ids") or []) if d]
    apks = []
    for key in (data.get("apk_keys") or []):
        parts = str(key).split("|")
        pkg = parts[0] if parts else ""
        code = None
        if len(parts) >= 2 and parts[1] != "":
            try:
                code = int(parts[1])
            except ValueError:
                code = None
        apks.append(PresetApk(package_name=pkg, version_code=code,
                              path=parts[2] if len(parts) >= 3 else ""))
    return Preset(name=name, devices=devices, apks=apks,
                  options=dict(data.get("options") or {}),
                  mode=str(data.get("mode") or "mixed"))


def _legacy_history_to_core(rec: dict) -> dict | None:
    """旧 Tk 历史记录 dict → 核心记录形状。无法解析时返回 None（跳过该条）。"""
    try:
        ended = float(rec.get("ended_at", 0) or 0)
    except (TypeError, ValueError):
        return None
    try:
        duration = float(rec.get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0

    def _count(key: str) -> int:
        try:
            return int(rec.get(key, 0) or 0)
        except (TypeError, ValueError):
            return 0

    success, pushed = _count("success"), _count("pushed")
    failed, skipped = _count("failed"), _count("skipped")
    return {
        "started_at": ended - duration,
        "ended_at": ended,
        "duration": round(duration, 2),
        "mode": str(rec.get("mode") or ""),
        "preset": "",
        "total": success + pushed + failed + skipped,
        "success": success, "pushed": pushed,
        "failed": failed, "skipped": skipped,
        "verified": 0, "mismatch": 0, "unverified": 0,
        "cancelled": False, "by_mode": {}, "tasks": [],
        # 旧字段原样保留：Tk 重跑（device_ids/apk_keys）与展示
        # （devices/apks 展示名）回落时用；核心只过滤密码类字段。
        "device_ids": list(rec.get("device_ids") or []),
        "apk_keys": list(rec.get("apk_keys") or []),
        "devices": list(rec.get("devices") or []),
        "apks": list(rec.get("apks") or []),
    }


def migrate_legacy_tk_state(settings_path: Path | None = None,
                            presets_path: Path | None = None,
                            history_path: Path | None = None) -> dict:
    """把 tk_state.json 里的旧预设/历史迁进核心文件（见上节规则）。
    返回 {"migrated_presets", "skipped_presets", "migrated_history",
    "skipped_history", "renamed_to"}。无旧数据/文件不存在时全为 0 且
    不改名。调用方（TkApp 启动时）应包 try/except：迁移失败只记日志，
    不拦启动。"""
    summary = {"migrated_presets": 0, "skipped_presets": [],
               "migrated_history": 0, "skipped_history": 0,
               "renamed_to": None}
    state_path = tk_state_path(settings_path)
    if not state_path.exists():
        return summary
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 旧文件损坏时不迁、不改名、不删
        log.warning("tk_state.json 无法解析，跳过迁移（文件保留）：%s", exc)
        return summary
    if not isinstance(raw, dict):
        return summary
    legacy_presets = raw.get("presets") if isinstance(raw.get("presets"),
                                                      dict) else {}
    legacy_history = raw.get("history") if isinstance(raw.get("history"),
                                                      list) else []
    if not legacy_presets and not legacy_history:
        return summary

    from ..core.history import HistoryStore
    from ..core.presets import PresetStore

    pstore = PresetStore(Path(presets_path) if presets_path
                         else _presets_path(settings_path))
    hstore = HistoryStore(Path(history_path) if history_path
                          else _history_path(settings_path))
    for name, data in legacy_presets.items():
        if not isinstance(data, dict):
            log.warning("旧预设 %s 形状不对，已跳过", name)
            summary["skipped_presets"].append(name)
            continue
        if pstore.get(name) is not None:
            # 同名冲突：核心文件为准，旧的跳过。
            log.info("迁移跳过预设 %s：核心文件里已有同名预设，以核心为准",
                     name)
            summary["skipped_presets"].append(name)
            continue
        try:
            pstore.put(_legacy_preset_to_core(name, data))
            summary["migrated_presets"] += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断其余
            log.warning("迁移预设 %s 失败，已跳过：%s", name, exc)
            summary["skipped_presets"].append(name)
    try:
        _existing_runs = hstore.list_runs()
    except Exception as exc:  # noqa: BLE001 - 核心历史脏记录导致
        # list_runs() 本身抛错时（见 v5-audit P2-24），去重信息拿不到也
        # 不阻断迁移：按空去重集继续，单条仍以 _legacy_history_to_core 校验。
        log.warning("读核心历史去重时失败（%s），按无已有记录继续迁移", exc)
        _existing_runs = []
    existing_keys = set()
    for r in _existing_runs:
        if not isinstance(r, dict):
            continue
        try:
            existing_keys.add((round(float(r.get("started_at", 0) or 0), 2),
                               round(float(r.get("ended_at", 0) or 0), 2),
                               r.get("mode")))
        except (TypeError, ValueError):
            # P2-19：核心历史里有脏时间戳记录时跳过该条，不炸掉整个迁移。
            log.warning("核心历史里有脏时间戳记录，迁移去重时已跳过：%r", r)
            continue
    for rec in legacy_history:
        if not isinstance(rec, dict):
            summary["skipped_history"] += 1
            continue
        core_rec = _legacy_history_to_core(rec)
        if core_rec is None:
            log.warning("旧历史记录无法解析，已跳过：%s", rec)
            summary["skipped_history"] += 1
            continue
        key = (round(core_rec["started_at"], 2),
               round(core_rec["ended_at"], 2), core_rec["mode"])
        if key in existing_keys:
            summary["skipped_history"] += 1
            continue
        try:
            hstore.record_run(core_rec)
        except Exception as exc:  # noqa: BLE001 - 单条失败不阻断其余
            log.warning("迁移历史记录失败，已跳过：%s", exc)
            summary["skipped_history"] += 1
            continue
        existing_keys.add(key)
        summary["migrated_history"] += 1
    # P2-19：迁移只迁走 presets/history 两个分支，Tk 专属键（如
    # dont_show_ftp_warning、wifi_auto_reconnect）必须保留在原文件里，
    # 不能整个 tk_state.json 改名 .bak 就丢掉。还有专属键时只把已迁走的
    # 分支清掉、原文件留着（下次启动无旧数据可迁，天然幂等）；专属键
    # 一个不剩时才按旧规则改名 .bak。
    remaining = {k: v for k, v in raw.items()
                 if k not in ("presets", "history")}
    if remaining:
        try:
            save_tk_state(remaining, settings_path)
        except Exception as exc:  # noqa: BLE001 - 写回失败只记日志
            log.warning("迁移后 Tk 专属键写回失败：%s", exc)
        log.info("Tk 旧状态迁移完成：预设迁入 %d 个、跳过 %d 个，历史迁入 %d 条、"
                 "跳过 %d 条；Tk 专属键 %s 已保留在 tk_state.json，未改名",
                 summary["migrated_presets"], len(summary["skipped_presets"]),
                 summary["migrated_history"], summary["skipped_history"],
                 sorted(remaining))
        return summary
    bak = state_path.with_name(state_path.name + ".bak")
    if bak.exists():
        stamp = time.strftime("%Y%m%d_%H%M%S")
        bak = state_path.with_name(f"{state_path.name}.{stamp}.bak")
    try:
        state_path.replace(bak)
    except OSError as exc:
        log.warning("迁移完成但旧文件改名失败（%s），下次启动会按去重规则重迁", exc)
        return summary
    summary["renamed_to"] = str(bak)
    log.info("Tk 旧状态迁移完成：预设迁入 %d 个、跳过 %d 个，历史迁入 %d 条、"
             "跳过 %d 条，旧文件已改名 %s",
             summary["migrated_presets"], len(summary["skipped_presets"]),
             summary["migrated_history"], summary["skipped_history"], bak)
    return summary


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


# ---------------------------------------------------------------------------
# S1 存储空间预检（P1-5）—— 只调核心 storage_precheck
# 每台设备查剩余空间最多等 timeout_per_device 秒（默认 5 秒）；
# 查不到（None / 异常）时核心直接放行，不拦截。
# ---------------------------------------------------------------------------
def storage_precheck_by_device(devices, apks, adb_path: str | None = None,
                               timeout_per_device: float = 5.0,
                               free_space_fn=None) -> dict[str, str]:
    """返回 {device_id: 问题文案}；没有空间问题的设备不在 dict 里。
    devices/apks 应为已选中的列表（核心只对 is_selected 的计）。
    free_space_fn 仅供测试注入（fn(dev) -> 剩余字节或 None）；不传时
    用 AdbClient.free_space_bytes（每台最多等 timeout_per_device 秒）。"""
    storage_precheck = _optional("adbinstall.core.install_engine",
                                 "storage_precheck")
    if storage_precheck is None:
        return {}
    if free_space_fn is None:
        from ..adb.client import AdbClient

        client = AdbClient(adb_path, app_root=APP_ROOT)

        def _free(dev):
            return client.free_space_bytes(dev.id, timeout=timeout_per_device)
        free_space_fn = _free

    try:
        problems = list(storage_precheck(devices, apks,
                                         free_space_fn=free_space_fn))
    except Exception as exc:  # noqa: BLE001 - 预检本身失败时放行，不拦安装
        log.warning("storage_precheck 调用失败，放行：%s", exc)
        return {}
    return _map_problems_to_devices(problems, devices)


def _map_problems_to_devices(problems: list[str], devices) -> dict[str, str]:
    """把预检问题文案按设备展示名定位到 device_id（文案里没带设备名
    的问题无法定位，不进 dict，仍保留在 problems 列表里）。"""
    by_device: dict[str, str] = {}
    for p in problems:
        for dev in devices:
            if dev.display_name and dev.display_name in p:
                by_device.setdefault(dev.id, p)
                break
    return by_device


def storage_precheck_problems(devices, apks, adb_path: str | None = None,
                              timeout_per_device: float = 5.0,
                              free_space_fn=None) -> list[str]:
    """S1 预检的问题文案列表（空表示全部放行）。查不到剩余空间的设备
    不进列表。free_space_fn 仅供测试注入，见 storage_precheck_by_device。"""
    storage_precheck = _optional("adbinstall.core.install_engine",
                                 "storage_precheck")
    if storage_precheck is None:
        return []
    if free_space_fn is None:
        from ..adb.client import AdbClient

        client = AdbClient(adb_path, app_root=APP_ROOT)
        free_space_fn = lambda dev: client.free_space_bytes(  # noqa: E731
            dev.id, timeout=timeout_per_device)
    try:
        return list(storage_precheck(devices, apks,
                                     free_space_fn=free_space_fn))
    except Exception as exc:  # noqa: BLE001
        log.warning("storage_precheck 调用失败，放行：%s", exc)
        return []


def storage_precheck_thread(adb_path: str | None, devices, apks,
                            event_q: "queue.Queue[dict]",
                            timeout_per_device: float = 5.0,
                            free_space_fn=None) -> None:
    """在工作线程里跑 S1 预检；完成后发
    {"kind": "storage_precheck_done", "problems": [...],
     "by_device": {device_id: 问题文案}}。预检失败时 problems 为空（放行）。"""
    try:
        problems = storage_precheck_problems(devices, apks, adb_path,
                                             timeout_per_device, free_space_fn)
        by_device = _map_problems_to_devices(problems, devices)
    except Exception as exc:  # noqa: BLE001
        log.warning("存储预检线程失败，放行：%s", exc)
        problems, by_device = [], {}
    event_q.put({"kind": "storage_precheck_done", "problems": problems,
                 "by_device": by_device})


# ---------------------------------------------------------------------------
# v5：FTP 扫描端口解析 / 签名冲突检查 / 失败日志打包 / 设备电量空间抓取 /
# WiFi 自动重连 —— 只调核心（核心未落地时按各函数说明降级，绝不静默
# 编造结果；界面侧按返回值决定提示与按钮状态）。
# ---------------------------------------------------------------------------
def parse_ftp_scan_ports(text, default=(2121, 21)) -> list[int]:
    """v5 M6：设置里的扫描端口列表（逗号分隔，如 "2121, 21, 2122"）。

    每项须为 1–65535 的整数，重复项去重保序；空串回落默认端口。
    不合法时抛 ValueError（文案直接给界面弹框用）。纯函数，可直接测试。"""
    if text is None or not str(text).strip():
        return list(default)
    ports: list[int] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            port = int(part)
        except ValueError:
            raise ValueError(f"端口“{part}”不是数字，应在 1–65535 之间")
        if not 1 <= port <= 65535:
            raise ValueError(f"端口 {port} 超出范围，应在 1–65535 之间")
        if port not in ports:
            ports.append(port)
    if not ports:
        return list(default)
    return ports


def check_signature_conflicts(apks) -> list[str]:
    """v5 S1：装前同包签名冲突检查。优先调核心 check_signature_conflicts
    （核心侧落地位置未定，按 install_engine → apk.signature →
    core.export 的顺序找）；核心未提供时用已解析的 ApkInfo 字段
    （package_name + signature_sha256）做最小可用检查：同一包名签
    名不一致、或同包同版本不同路径疑似重复时各给一条警告文案。
    返回警告文案列表（空表示无冲突），只警告、不硬拦。"""
    for mod in ("adbinstall.core.install_engine", "adbinstall.apk.signature",
                "adbinstall.core.export"):
        fn = _optional(mod, "check_signature_conflicts")
        if fn is not None:
            try:
                return list(fn(apks) or [])
            except Exception as exc:  # noqa: BLE001 - 核心检查失败时走本地比对
                log.warning("核心 check_signature_conflicts 调用失败：%s", exc)
                break
    # 核心未落地时的最小可用比对（只用已解析字段，不重新解析 APK）。
    by_package: dict[str, dict] = {}
    for apk in (apks or []):
        pkg = getattr(apk, "package_name", None)
        if not pkg:
            continue
        entry = by_package.setdefault(pkg, {"sigs": {}, "paths": {}})
        sig = getattr(apk, "signature_sha256", None)
        if sig:
            entry["sigs"].setdefault(sig, []).append(apk)
        ver = getattr(apk, "version_code", None)
        entry["paths"].setdefault(ver, set()).add(getattr(apk, "path", ""))
    warnings: list[str] = []
    for pkg, entry in by_package.items():
        if len(entry["sigs"]) > 1:
            warnings.append(
                f"包 {pkg}：签名不一致（{len(entry['sigs'])} 个不同签名），"
                "可能是不同渠道的包，混装会冲突；确认后才继续安装。")
        for ver, paths in entry["paths"].items():
            if len(paths) > 1:
                warnings.append(
                    f"包 {pkg}（版本码 {ver}）：疑似重复，{len(paths)} 个不同路径"
                    "的文件同时在列表里，请确认保留哪一个。")
    return warnings


def build_failure_log_zip(failed_tasks, devices, settings_snapshot,
                          log_text, out_dir) -> str | None:
    """v5 M9：调核心 core/export.build_failure_log_zip 打包失败日志，
    返回 zip 路径（str）。核心未提供该函数时返回 None（界面提示核心
    未提供打包能力，不自己另写一份打包逻辑与核心版分叉）。"""
    fn = _optional("adbinstall.core.export", "build_failure_log_zip")
    if fn is None:
        log.warning("核心 build_failure_log_zip 未提供，无法打包失败日志")
        return None
    try:
        return str(fn(failed_tasks, devices, settings_snapshot, log_text,
                      out_dir))
    except Exception as exc:  # noqa: BLE001
        log.warning("核心 build_failure_log_zip 调用失败：%s", exc)
        return None


def fetch_device_extras_thread(manager, devices,
                               event_q: "queue.Queue[dict]") -> None:
    """v5 M3：后台线程调核心 DeviceManager.get_device_extras()，给在线
    的 ADB 设备补电量/剩余空间/Android 版本（写回 device 字段）。
    单台 5 秒超时、查不到放行（核心保证）；完成后发
    {"kind": "device_extras"}，界面重绘设备列表即可。"""
    if manager is None:
        return
    get_extras = getattr(manager, "get_device_extras", None)
    if get_extras is None:
        return

    def _work():
        try:
            from concurrent.futures import ThreadPoolExecutor

            online = [d for d in (devices or [])
                      if getattr(d, "is_online", False)]
            if not online:
                return

            def _one(dev):
                try:
                    get_extras(dev)
                except Exception as exc:  # noqa: BLE001 - 单台失败不卡列表
                    log.debug("取 %s 电量/空间失败：%s", dev.id, exc)

            with ThreadPoolExecutor(
                    max_workers=min(4, len(online))) as ex:
                list(ex.map(_one, online))
        except Exception as exc:  # noqa: BLE001
            log.debug("取设备电量/空间失败：%s", exc)
        finally:
            event_q.put({"kind": "device_extras"})

    threading.Thread(target=_work, daemon=True).start()


def make_wifi_reconnect_manager(connect_fn, event_q: "queue.Queue[dict]",
                                enabled: bool = True):
    """v5 M10：建核心 WifiReconnectManager。connect_fn(device) -> bool
    由调用方提供（同步连接，成功返 True）；重连成功/放弃时经事件队
    列发 {"kind": "wifi_reconnected"/"wifi_reconnect_gave_up",
    "device": device}，界面在主线程处理。核心未落地时返回 None
    （不断线重连，但不报错、不拦启动）。"""
    cls = _optional("adbinstall.core.wifi_reconnect",
                    "WifiReconnectManager")
    if cls is None:
        log.debug("核心 WifiReconnectManager 未提供，WiFi 自动重连不可用")
        return None

    def _on_reconnected(device):
        try:
            event_q.put({"kind": "wifi_reconnected", "device": device})
        except Exception:  # noqa: BLE001
            pass

    def _on_gave_up(device):
        try:
            event_q.put({"kind": "wifi_reconnect_gave_up", "device": device})
        except Exception:  # noqa: BLE001
            pass

    try:
        return cls(connect_fn, on_reconnected=_on_reconnected,
                   on_gave_up=_on_gave_up, enabled=enabled)
    except Exception as exc:  # noqa: BLE001
        log.warning("创建 WifiReconnectManager 失败：%s", exc)
        return None


# ---------------------------------------------------------------------------
# S4 单任务取消（P1-4）+ S2 远程目录浏览 —— 只调核心，不自己实现
# ---------------------------------------------------------------------------
def skip_task(runner, task_id: str) -> bool:
    """对 EngineRunner 当前引擎调 cancel_task(task_id)。
    排队的任务在边界处标 SKIPPED，在跑的杀进程/中断传输后标 SKIPPED。
    引擎不存在或找不到该任务时返回 False。"""
    engine = getattr(runner, "engine", None)
    if engine is None:
        return False
    try:
        return bool(engine.cancel_task(task_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("单任务取消失败 %s：%s", task_id, exc)
        return False


def list_remote_dir(endpoint, remote_dir: str = "",
                    connection_factory=None) -> list[dict]:
    """S2：调核心 FtpConnection.list_remote_dir 列远程目录。
    返回 [{name, size（字节，目录/未知为 None）, is_dir}]。
    MLSD/NLST 解析失败时核心抛 FtpError，由调用方回落手填。"""
    from ..ftp.client import FtpConnection

    factory = connection_factory or FtpConnection
    conn = factory(endpoint)
    try:
        return list(conn.list_remote_dir(remote_dir))
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def list_remote_dir_thread(endpoint, remote_dir: str,
                           event_q: "queue.Queue[dict]",
                           connection_factory=None) -> None:
    """在工作线程里列远程目录；成功发 {"kind": "ftp_browse",
    "remote_dir": ..., "entries": [...]}，失败发
    {"kind": "ftp_browse_error", "detail": ...}（界面回落手填）。"""
    try:
        entries = list_remote_dir(endpoint, remote_dir, connection_factory)
        event_q.put({"kind": "ftp_browse", "remote_dir": remote_dir,
                     "entries": entries})
    except Exception as exc:  # noqa: BLE001
        event_q.put({"kind": "ftp_browse_error", "remote_dir": remote_dir,
                     "detail": str(exc)})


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
                                       on_engine=self._on_engine,
                                       # P2-12：设置里的限速（MB/s，0=不限）
                                       speed_limit_mbps=getattr(
                                           settings, "ftp_speed_limit_mbps",
                                           0.0) or 0.0)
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


def export_results_html(tasks, path: Path) -> Path:
    """导出 HTML 汇总报告（v4 M6），只走核心 core.export.export_html。"""
    from ..core.export import export_html
    from ..models import InstallTask

    tasks = [t for t in (tasks or []) if isinstance(t, InstallTask)]
    if not tasks:
        raise ValueError("没有可导出的安装任务（引擎未产出任务对象）。")
    return Path(export_html(tasks, path))


# ---------------------------------------------------------------------------
# v6：断网/断电续跑快照（M1）、APK 组（M5）、仪表盘（M6）、扫描去重（M7）、
# 设备上下线历史（S4/S5）、预设/历史导出导入（S5）、自检摘要（P2-16）
#
# 核心层若已提供同名函数（core/resume.py、core/apk_groups.py、
# core/dashboard.py、core/scan_dedup.py、core/device_history.py、
# core/bundle.py::preview_bundle），优先调核心；未提供时用本模块的
# 最小可用实现（只读写 history.json / presets.json 旁的同名文件，
# 格式与功能策划报告 v6-features.md §2.1 的约定一致），不静默编造结果。
# ---------------------------------------------------------------------------
RESUME_SNAPSHOT_PATH: Path | None = None
APK_GROUPS_PATH: Path | None = None


def _core_fn(mod: str, name: str):
    return _optional(mod, name)


def resume_snapshot_path(settings_path: Path | None = None) -> Path:
    """续跑快照文件：history.json 同目录的 resume_snapshot.json。"""
    if RESUME_SNAPSHOT_PATH is not None:
        return Path(RESUME_SNAPSHOT_PATH)
    if settings_path:
        return Path(settings_path).parent / "resume_snapshot.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "resume_snapshot.json"


def build_resume_snapshot(devices, apks, mode: str) -> dict:
    """一次运行的任务快照：设备×APK 的任务清单，全部 pending；
    只含设备 id / APK 路径与包名，不含密码。

    格式与核心 core/resume.py::build_snapshot 一致（任务用 state 键、
    device_label、key、attempts；顶层 created_at/options），这样核心的
    pending_count / mark_task_done / load_snapshot 都能直接读 Tk 写出的
    快照，不再各说各话。
    """
    from datetime import datetime

    tasks = []
    for d in (devices or []):
        for a in (apks or []):
            did = getattr(d, "id", "")
            apath = getattr(a, "path", "")
            tasks.append({"key": f"{did}|{apath}",
                          "device_id": did,
                          "device_label": getattr(d, "display_name", "") or did,
                          "apk_path": apath,
                          "package": getattr(a, "package_name", "") or "",
                          "mode": str(mode or "").lower() or "adb",
                          "state": "pending",
                          "attempts": 0})
    return {"version": 1,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "options": {"mode": str(mode or "")},
            "tasks": tasks}


def save_resume_snapshot(snapshot: dict, settings_path: Path | None = None) -> Path:
    fn = _core_fn("adbinstall.core.resume", "save_snapshot")
    if fn is not None:
        try:
            return Path(fn(resume_snapshot_path(settings_path), snapshot))
        except Exception as exc:  # noqa: BLE001
            log.warning("核心 save_snapshot 调用失败，改走本地写盘：%s", exc)
    path = resume_snapshot_path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def load_resume_snapshot(settings_path: Path | None = None) -> dict | None:
    fn = _core_fn("adbinstall.core.resume", "load_snapshot")
    if fn is not None:
        try:
            return fn(resume_snapshot_path(settings_path))
        except Exception as exc:  # noqa: BLE001
            log.warning("核心 load_snapshot 调用失败，改走本地读盘：%s", exc)
    path = resume_snapshot_path(settings_path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pending_count(snapshot: dict | None) -> int:
    if not isinstance(snapshot, dict):
        return 0
    fn = _core_fn("adbinstall.core.resume", "pending_count")
    if fn is not None:
        try:
            return int(fn(snapshot))
        except Exception:  # noqa: BLE001
            pass
    # 本地回退：与核心同口径，只数 state == "pending"；老快照没有 state
    # 键时按 status 认（"pending" 算未完成，其余不算）。
    n = 0
    for t in (snapshot.get("tasks") or []):
        if not isinstance(t, dict):
            continue
        state = t.get("state", t.get("status"))
        if state == "pending":
            n += 1
    return n


def mark_resume_task_done(snapshot: dict, device_id: str, apk_path: str) -> dict:
    """把快照里匹配的任务标 done（设备 id + APK 路径双匹配）。

    写 state 键（与核心 core/resume.py 同口径）；status 键也同步写，
    兼容 v6 之前写出的老快照读法。
    """
    for t in (snapshot.get("tasks") or []):
        if isinstance(t, dict) and t.get("device_id") == device_id \
                and t.get("apk_path") == apk_path:
            t["state"] = "done"
            t["status"] = "done"
    return snapshot


def clear_resume_snapshot(settings_path: Path | None = None) -> None:
    try:
        resume_snapshot_path(settings_path).unlink(missing_ok=True)
    except OSError:
        pass


# -- APK 组（M5）：apk_groups.json，存 presets.json 旁边 -------------------
def apk_groups_path(settings_path: Path | None = None) -> Path:
    if APK_GROUPS_PATH is not None:
        return Path(APK_GROUPS_PATH)
    if settings_path:
        return Path(settings_path).parent / "apk_groups.json"
    from ..config import default_settings_dir

    return default_settings_dir() / "apk_groups.json"


def _read_apk_groups(settings_path: Path | None = None) -> list[dict]:
    path = apk_groups_path(settings_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []
    out = []
    for g in groups:
        if isinstance(g, dict) and g.get("name"):
            apks = [a for a in (g.get("apks") or [])
                    if isinstance(a, dict) and a.get("path")]
            out.append({"name": str(g["name"]), "apks": apks})
    return out


def _write_apk_groups(groups: list[dict], settings_path: Path | None = None) -> None:
    path = apk_groups_path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"groups": groups}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)


def list_apk_groups(settings_path: Path | None = None) -> list[dict]:
    """返回 [{"name": str, "apks": [{"path", "package"}]}]。"""
    return _read_apk_groups(settings_path)


def create_apk_group(name: str, apks, settings_path: Path | None = None) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("分组名不能为空")
    groups = _read_apk_groups(settings_path)
    if any(g["name"] == name for g in groups):
        raise ValueError(f"分组“{name}”已存在")
    group = {"name": name,
             "apks": [{"path": str(a.get("path", "")), "package": str(a.get("package", "") or "")}
                      for a in (apks or []) if isinstance(a, dict) and a.get("path")]}
    groups.append(group)
    _write_apk_groups(groups, settings_path)
    return group


def delete_apk_group(name: str, settings_path: Path | None = None) -> bool:
    groups = _read_apk_groups(settings_path)
    kept = [g for g in groups if g["name"] != name]
    if len(kept) == len(groups):
        return False
    _write_apk_groups(kept, settings_path)
    return True


def rename_apk_group(old: str, new: str, settings_path: Path | None = None) -> bool:
    new = str(new or "").strip()
    if not new:
        return False
    groups = _read_apk_groups(settings_path)
    if any(g["name"] == new for g in groups):
        return False
    for g in groups:
        if g["name"] == old:
            g["name"] = new
            _write_apk_groups(groups, settings_path)
            return True
    return False


def resolve_apk_group_files(group: dict, search_dirs=None) -> list[dict]:
    """组内 APK 逐项核对文件在不在：返回 [{"path", "package", "found"}]。

    search_dirs 备用：path 找不到时按包名在这些目录里找同名文件
    （组内 APK 按包名匹配，文件换了文件夹也能找到）；找不到则 found=False。
    """
    out = []
    for a in ((group or {}).get("apks") or []):
        path = str(a.get("path", ""))
        package = str(a.get("package", "") or "")
        found = bool(path) and Path(path).is_file()
        if not found and package and search_dirs:
            for d in search_dirs:
                try:
                    for cand in Path(d).rglob("*.apk"):
                        if cand.is_file() and cand.name == Path(path).name:
                            path = str(cand)
                            found = True
                            break
                except OSError:
                    continue
                if found:
                    break
        out.append({"path": path, "package": package, "found": found})
    return out


# -- 仪表盘（M6）：只读 history.json 做聚合 ---------------------------------
def compute_dashboard_stats(runs=None, settings_path: Path | None = None) -> dict:
    """返回 {"total_installs", "success_rate", "top_apks", "top_devices",
    "daily_30d"}。runs 为 None 时读核心 history.json。"""
    fn = _core_fn("adbinstall.core.dashboard", "compute_stats")
    if runs is None:
        try:
            runs = list_history(10000, settings_path)
        except Exception:  # noqa: BLE001
            runs = []
    if fn is not None:
        try:
            return dict(fn(runs))
        except Exception as exc:  # noqa: BLE001
            log.warning("核心 compute_stats 调用失败，改走本地聚合：%s", exc)
    from collections import Counter
    from datetime import date, timedelta

    total = 0
    success = 0
    apk_counter: Counter = Counter()
    dev_counter: Counter = Counter()
    by_day: dict[str, dict] = {}
    today = date.today()
    for i in range(30):
        d = (today - timedelta(days=i)).isoformat()
        by_day[d] = {"date": d, "total": 0, "success": 0}
    for rec in (runs or []):
        if not isinstance(rec, dict):
            continue
        total += int(rec.get("total") or 0)
        success += int(rec.get("success") or 0)
        for t in (rec.get("tasks") or []):
            if not isinstance(t, dict):
                continue
            pkg = t.get("package") or Path(str(t.get("apk_path") or "")).name
            if pkg:
                apk_counter[pkg] += 1
            dev = t.get("device_name") or t.get("device_id") or ""
            if dev:
                dev_counter[dev] += 1
        try:
            day = date.fromtimestamp(float(rec.get("ended_at") or 0)).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        if day in by_day:
            by_day[day]["total"] += int(rec.get("total") or 0)
            by_day[day]["success"] += int(rec.get("success") or 0)
    rate = round(100.0 * success / total, 1) if total else 0.0
    return {
        "total_installs": total,
        "success_rate": rate,
        "top_apks": [{"name": n, "count": c} for n, c in apk_counter.most_common(5)],
        "top_devices": [{"name": n, "count": c} for n, c in dev_counter.most_common(5)],
        "daily_30d": [by_day[d] for d in sorted(by_day)],
    }


# -- 扫描去重（M7）：指纹一致才合并 -------------------------------------------
def scan_merge_key(result) -> tuple | None:
    """双 IP 合并的指纹：banner + 是否需认证 + 已关联的 ADB 设备 id。

    banner 为空且未关联到已知设备时返回 None（指纹不确定，不合并，
    宁可两行，不可错并）。核心 scan_dedup.merge_scan_results 落地后
    仍以本指纹为准做 Tk 侧合并（核心函数签名与 Tk 的逐条事件流不匹配，
    逐条合并在界面层做更直接）。
    """
    banner = str(getattr(result, "banner", "") or "").strip()
    matched = getattr(result, "matched_device_id", None) or ""
    if not banner and not matched:
        return None
    return (banner, bool(getattr(result, "auth_required", False)), str(matched))


def scan_results_merge(a, b) -> bool:
    """两条扫描结果能否合并成一行：指纹一致且非空。"""
    ka, kb = scan_merge_key(a), scan_merge_key(b)
    return ka is not None and ka == kb


# -- 设备上下线历史（S4/S5）：存在 tk_state.json 里 ---------------------------
def record_device_event(settings_path: Path | None, device_id: str,
                        event: str) -> None:
    """记一台设备一次上下线（event 为 "online"/"offline"），只留最近 20 条。"""
    fn = _core_fn("adbinstall.core.device_history", "record_event")
    if fn is not None:
        try:
            fn(settings_path, device_id, event)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        state = load_tk_state(settings_path)
    except Exception:  # noqa: BLE001
        return
    hist = state.get("device_history") or {}
    if not isinstance(hist, dict):
        hist = {}
    events = [e for e in (hist.get(device_id) or []) if isinstance(e, dict)]
    events.append({"ts": time.time(), "event": event})
    hist[device_id] = events[-20:]
    state["device_history"] = hist
    save_tk_state(state, settings_path)


def recent_device_events(settings_path: Path | None, device_id: str,
                         limit: int = 10) -> list[dict]:
    fn = _core_fn("adbinstall.core.device_history", "recent_events")
    if fn is not None:
        try:
            return list(fn(settings_path, device_id, limit=limit))
        except Exception:  # noqa: BLE001
            pass
    try:
        state = load_tk_state(settings_path)
    except Exception:  # noqa: BLE001
        return []
    hist = state.get("device_history") or {}
    events = [e for e in (hist.get(device_id) or []) if isinstance(e, dict)]
    return events[-limit:]


def is_device_unstable(settings_path: Path | None, device_id: str) -> bool:
    """最近 10 次事件里掉线 ≥4 次即“连接不稳定”（与核心同口径）。"""
    fn = _core_fn("adbinstall.core.device_history", "is_unstable")
    if fn is not None:
        try:
            return bool(fn(settings_path, device_id))
        except Exception:  # noqa: BLE001
            pass
    # 本地回退：与核心同口径，最近 10 次事件里掉线 ≥4 次即“连接不稳定”。
    events = recent_device_events(settings_path, device_id, limit=10)
    return sum(1 for e in events if e.get("event") == "offline") >= 4


# -- 预设/历史导出导入（S5）：调核心 bundle.py --------------------------------
def export_bundle_file(path, settings_path: Path | None = None,
                       settings=None) -> Path:
    from ..core.bundle import export_bundle

    return Path(export_bundle(path, presets=preset_store(settings_path),
                              history_runs=list_history(10000, settings_path),
                              settings=settings))


def preview_bundle_file(path) -> dict:
    """导入前预览：返回 {"presets": [名...], "history_runs": int,
    "errors": [...]}。文件损坏/格式不对时抛 ValueError（调用方弹框报错）。"""
    fn = _core_fn("adbinstall.core.bundle", "preview_bundle")
    if fn is not None:
        try:
            return dict(fn(path))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(str(exc)) from exc
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"导入文件损坏：不是有效的 JSON（{exc}），请确认文件是"
                         " ADB 批量安装工具导出的预设/历史文件") from exc
    if not isinstance(raw, dict) or raw.get("format") != "adb-installer-bundle":
        raise ValueError("导入文件损坏：不是 ADB 批量安装工具的预设/历史导出文件"
                         "（format 字段不对），请重新导出后再试")
    presets = raw.get("presets", {})
    history = raw.get("history", [])
    errors = []
    if not isinstance(presets, dict):
        errors.append("presets 字段不是对象")
        presets = {}
    if not isinstance(history, list):
        errors.append("history 字段不是数组")
        history = []
    return {"presets": sorted(str(k) for k in presets),
            "history_runs": len(history), "errors": errors}


def import_bundle_file(path, settings_path: Path | None = None) -> dict:
    from ..core.bundle import import_bundle

    return dict(import_bundle(path, preset_store=preset_store(settings_path),
                              history_store=history_store(settings_path)))


# -- 历史备注（S8）--------------------------------------------------------------
def update_history_note(record: dict, note: str,
                        settings_path: Path | None = None) -> bool:
    """给一条历史记录写备注（按 started_at+ended_at+mode 定位），返回是否写上。"""
    store = history_store(settings_path)
    want = (record.get("started_at"), record.get("ended_at"), record.get("mode"))
    for r in store._runs:
        if (r.get("started_at"), r.get("ended_at"), r.get("mode")) == want:
            r["note"] = str(note or "")
            store._save()
            return True
    return False


# -- 自检摘要（P2-16）：CI 工作流 + 版本号三处一致 ------------------------------
def self_check_summary(app_root=None, settings_store=None) -> list[dict]:
    """返回 [{"name", "ok", "detail"}]：adb、CI 工作流文件、版本号三处一致、
    设置文件是否损坏。版本号三处以 scripts/bump_version.py 的口径为准
    （__init__.py / assets/version_info.txt / adb_installer.spec）。"""
    import re

    root = Path(app_root) if app_root else APP_ROOT
    checks: list[dict] = []
    adb_path = None
    try:
        if settings_store is not None:
            adb_path, _text = locate_adb(settings_store.load())
        else:
            from ..adb.locator import find_adb

            adb_path = find_adb()
    except Exception:  # noqa: BLE001
        adb_path = None
    checks.append({"name": "adb", "ok": adb_path is not None,
                   "detail": f"已找到：{adb_path}" if adb_path else "未找到 adb"})
    ci_path = root / ".github" / "workflows" / "ci.yml"
    checks.append({"name": "CI 工作流", "ok": ci_path.is_file(),
                   "detail": "存在（.github/workflows/ci.yml）" if ci_path.is_file()
                             else "缺失：.github/workflows/ci.yml 不在仓库里"})
    versions: dict[str, str | None] = {}
    try:
        text = (root / "adbinstall" / "__init__.py").read_text(encoding="utf-8")
        m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
        versions["__init__.py"] = m.group(1) if m else None
    except OSError:
        versions["__init__.py"] = None
    try:
        text = (root / "assets" / "version_info.txt").read_text(encoding="utf-8")
        found = set(re.findall(r"StringStruct\(u'FileVersion',\s*u'([^']+)'\)", text))
        found |= set(re.findall(r"StringStruct\(u'ProductVersion',\s*u'([^']+)'\)", text))
        versions["version_info.txt"] = found.pop() if len(found) == 1 else None
    except OSError:
        versions["version_info.txt"] = None
    try:
        text = (root / "adb_installer.spec").read_text(encoding="utf-8")
        m = re.search(r"^# 版本：(\d+\.\d+\.\d+)", text, re.M)
        versions["spec"] = m.group(1) if m else None
    except OSError:
        versions["spec"] = None
    vals = set(versions.values())
    ok = len(vals) == 1 and next(iter(vals)) is not None
    checks.append({"name": "版本号三处一致", "ok": ok,
                   "detail": f"一致：v{next(iter(vals))}" if ok
                             else "不一致：" + "、".join(
                                 f"{k}={v or '未找到'}" for k, v in versions.items())})
    corrupt = getattr(settings_store, "corrupt_file", None) if settings_store else None
    checks.append({"name": "设置文件", "ok": corrupt is None,
                   "detail": "正常" if corrupt is None else f"已损坏，已恢复默认，旧文件在 {corrupt}"})
    return checks


__all__ = [
    "APP_ROOT", "EngineRunner", "Settings", "SettingsStore",
    "build_failure_log_zip", "build_options", "build_run_record",
    "check_signature_conflicts", "connect_wifi_thread",
    "core_missing_summary", "delete_history_entry", "delete_preset",
    "discover_mdns_thread", "disconnect_wifi_thread", "export_results_csv",
    "export_results_html", "fetch_device_extras_thread",
    "format_duration", "format_size", "history_store",
    "installed_versions_thread", "list_history", "list_preset_names",
    "load_ftp_endpoints", "load_preset", "load_tk_state", "local_subnet",
    "locate_adb", "make_device_manager", "make_wifi_reconnect_manager",
    "migrate_legacy_tk_state",
    "pair_wifi_thread", "parse_apk_file", "parse_ftp_scan_ports",
    "parse_ip_port", "parse_subnet",
    "precheck_problems", "preset_store", "probe_core", "prune_history",
    "record_history_run", "refresh_devices_thread", "resolve_preset",
    "save_ftp_endpoints", "save_preset", "save_preset_from_selection",
    "save_tk_state", "scan_cache", "scan_cache_path", "scan_subnet_thread",
    "skip_task", "storage_precheck_by_device", "storage_precheck_problems",
    "storage_precheck_thread", "list_remote_dir", "list_remote_dir_thread",
    "tk_state_path", "translate_install_failure", "uninstall_thread",
    "verify_installed_thread",
    # v6
    "resume_snapshot_path", "build_resume_snapshot", "save_resume_snapshot",
    "load_resume_snapshot", "pending_count", "mark_resume_task_done",
    "clear_resume_snapshot", "apk_groups_path", "list_apk_groups",
    "create_apk_group", "delete_apk_group", "rename_apk_group",
    "resolve_apk_group_files", "compute_dashboard_stats", "scan_merge_key",
    "scan_results_merge", "record_device_event", "recent_device_events",
    "is_device_unstable", "export_bundle_file", "preview_bundle_file",
    "import_bundle_file", "update_history_note", "self_check_summary",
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

