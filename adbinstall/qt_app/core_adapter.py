"""Qt 界面与核心的唯一对接层（按真实核心 API 编写，已联调）。

核心 API 来源（已读源码，以其为准）：
- adbinstall.models：DeviceInfo（remark 备注名）、ApkInfo、InstallTask、
  FtpEndpoint、FtpScanResult、MdnsDevice；枚举均为 str Enum。
- adbinstall.config：SettingsStore / Settings（theme "Light"/"Dark"、
  install_mode "ADB"/"FTP"、ftp_remote_dir_default、device_remarks、
  scan_workers 默认 64、scan_tcp_timeout 默认 0.5、global_concurrency）。
- adbinstall.core.device_manager.DeviceManager：refresh(cancel, on_progress) /
  connect_wifi(address) / disconnect(device) / snapshot()。
- adbinstall.core.pairing：pair_wifi / auto_connect_after_pair。
- adbinstall.core.install_engine：InstallEngine(adb_path, options, on_task,
  on_log, on_engine).run(tasks) / cancel() / retry_failed()；
  build_tasks(devices, apks, mode) / precheck(devices, apks, options)。
- adbinstall.core.ftp_engine：FtpPushEngine(endpoints, ftp_parallel,
  on_task, on_log, on_engine).run(tasks)。
- adbinstall.apk.parser.parse_apk(path)。
- adbinstall.ftp.scanner.scan_subnet(subnet, ports, workers, tcp_timeout,
  cancel_event, on_result[批量 list], on_progress, adb_devices)。
- adbinstall.adb.mdns.discover_mdns(adb_path)。
- adbinstall.ftp.endpoints：load_endpoints / save_endpoints /
  endpoint_from_dict / endpoint_to_dict。
- adbinstall.adb.client.AdbClient.get_installed_version(device, package)
  （M1/M4：装后核对与已装版本对比，Qt 只做调用与展示）。
- adbinstall.core.export.export_csv(tasks, path)（P1-9：Qt 导出唯一出口）。

qt_app 其余文件只调本模块，不直接 import 核心 —— 核心 API 再变也只改这里。

P1-7（审计）：核心 import 失败即大声失败 —— 本模块不再提供任何核心逻辑
兜底（备用 AXML 解析器、备用网段扫描、build_tasks/precheck 兜底均已删除）。
只保留纯工具函数级 fallback（format_size / format_duration）。
启动时 MainWindow 调 require_core()，缺模块即弹框说明并退出。

已落地（v3 核心，Qt 直接调用，无假设接口）：
- adbinstall.core.presets：PresetStore(path).list_names/get/put/delete，
  Preset/PresetDevice/PresetApk + preset_from_selection + resolve()
  （M2 批次预设，存 settings.json 旁的 presets.json）。
- adbinstall.core.history：HistoryStore(path).record_run/list_runs/recent，
  build_run_record(summary, tasks)（M5 安装历史，history.json，保留 90 天）。
- adbinstall.core.batch_engine：BatchEngine(adb_engine, ftp_engine,
  on_task, on_log, on_engine).run/pause/resume/cancel/retry_failed
  （M3 混合并行编排；history_store 置空，历史由主窗口统一记一条）。
- 引擎暂停：InstallEngine/FtpPushEngine.pause()/resume()/is_paused（M10）。
- 卸载：AdbClient.uninstall(device, package, keep_data)（M6；
  另有 InstallEngine.uninstall_and_reinstall(task)）。
- 核对标记：InstallTask.verification（VerificationStatus 枚举：
  VERIFIED/MISMATCH/UNVERIFIED/UNCHECKED）+ installed_version_name/code（M1）。
- AdbClient.get_installed_version(device, package, timeout=5.0)。
- export_csv 8 列：设备/APK/模式/状态/耗时/信息/核对/原文（含 raw_output；
  远程路径列核心没有，Qt 以 TXT 日志补）。
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ---------------------------------------------------------------------------
# 核心 import（逐项记录就绪状态，供界面与汇报核对；缺失即大声失败）
# ---------------------------------------------------------------------------
CORE_STATUS: dict[str, str] = {}
CORE_MISSING: list[str] = []


def _try_import(name: str, import_fn):
    try:
        obj = import_fn()
        CORE_STATUS[name] = "core"
        return obj
    except Exception as exc:
        CORE_STATUS[name] = f"missing: {type(exc).__name__}: {exc}"
        CORE_MISSING.append(name)
        return None


_models = _try_import("models", lambda: __import__("adbinstall.models", fromlist=["DeviceInfo"]))
_config_mod = _try_import("config", lambda: __import__("adbinstall.config", fromlist=["SettingsStore"]))
_utils = _try_import("utils", lambda: __import__("adbinstall.utils", fromlist=["parse_subnet"]))
_locator = _try_import("adb_locator", lambda: __import__("adbinstall.adb.locator", fromlist=["find_adb"]))
_adb_client = _try_import("adb_client", lambda: __import__("adbinstall.adb.client", fromlist=["AdbClient"]))
_adb_process = _try_import("adb_process", lambda: __import__("adbinstall.adb.process", fromlist=["run_adb"]))
_dm_mod = _try_import("device_manager", lambda: __import__("adbinstall.core.device_manager", fromlist=["DeviceManager"]))
_install_engine = _try_import("install_engine", lambda: __import__("adbinstall.core.install_engine", fromlist=["InstallEngine"]))
_ftp_engine = _try_import("ftp_engine", lambda: __import__("adbinstall.core.ftp_engine", fromlist=["FtpPushEngine"]))
_pairing = _try_import("pairing", lambda: __import__("adbinstall.core.pairing", fromlist=["pair_wifi"]))
_mdns = _try_import("mdns", lambda: __import__("adbinstall.adb.mdns", fromlist=["discover_mdns"]))
_apk_parser = _try_import("apk_parser", lambda: __import__("adbinstall.apk.parser", fromlist=["parse_apk"]))
_ftp_scanner = _try_import("ftp_scanner", lambda: __import__("adbinstall.ftp.scanner", fromlist=["scan_subnet"]))
_ftp_endpoints = _try_import("ftp_endpoints", lambda: __import__("adbinstall.ftp.endpoints", fromlist=["load_endpoints"]))
_errors = _try_import("errors", lambda: __import__("adbinstall.errors", fromlist=["AdbNotFound"]))
_export_mod = _try_import("export", lambda: __import__("adbinstall.core.export", fromlist=["export_csv"]))

# 核心缺失即大声失败：界面不许悄悄跑兜底逻辑
ESSENTIAL = ["models", "config", "utils", "adb_locator", "adb_client",
             "device_manager", "install_engine", "ftp_engine", "pairing",
             "mdns", "apk_parser", "ftp_scanner", "ftp_endpoints", "errors",
             "export"]


def require_core() -> None:
    """核心缺失时抛错（启动弹框说明缺哪个模块并退出）。"""
    missing = [m for m in ESSENTIAL if m in CORE_MISSING]
    if missing:
        raise RuntimeError(
            "核心模块缺失，无法启动：\n" + "\n".join(
                f"  - {m}：{CORE_STATUS.get(m, '')}" for m in missing)
            + "\n请重新安装 / 恢复 adbinstall 核心文件后重试。")


if _models is not None:
    DeviceInfo = _models.DeviceInfo
    ApkInfo = _models.ApkInfo
    InstallTask = _models.InstallTask
    FtpEndpoint = _models.FtpEndpoint
    FtpScanResult = _models.FtpScanResult
    MdnsDevice = _models.MdnsDevice
    InstallMode = _models.InstallMode
    InstallStatus = _models.InstallStatus
    RunSummary = _models.RunSummary
    DeviceStatus = _models.DeviceStatus
    ConnectionType = _models.ConnectionType
    ParseStatus = _models.ParseStatus
else:  # pragma: no cover - 核心缺失时 require_core() 会先拦住，这里只防 import 崩
    DeviceInfo = ApkInfo = InstallTask = FtpEndpoint = FtpScanResult = MdnsDevice = None  # type: ignore
    InstallMode = InstallStatus = RunSummary = DeviceStatus = ConnectionType = ParseStatus = None  # type: ignore


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 设置：核心 SettingsStore 为单一事实来源 + Qt 专属 overlay（仅 Qt 才有的键）
# ---------------------------------------------------------------------------
# Qt 侧沿用的键 -> 核心 Settings 字段（键名不同时做映射）
_CORE_KEY_MAP = {
    "ftp_remote_dir": "ftp_remote_dir_default",
    "device_names": "device_remarks",
}
# overlay 只留核心 Settings 没有的 Qt 专属键（P1-8：删掉重复项）
_OVERLAY_KEYS = {"ftp_port", "dont_show_ftp_warning"}
OVERLAY_DEFAULTS = {"ftp_port": 2121, "dont_show_ftp_warning": False}
DEFAULTS: dict = {
    "adb_path": None,
    "usb_concurrency": 4,
    "wifi_concurrency": 2,
    "ftp_concurrency": 3,
    "global_concurrency": 8,
    "install_replace": True,
    "grant_permissions": True,
    "allow_downgrade": False,
    "allow_test_packages": False,
    "launch_after_install": False,
    "theme": "light",            # Qt 侧用 light/dark；核心用 Light/Dark
    "install_mode": "adb",       # Qt 侧用 adb/ftp；核心用 ADB/FTP
    "ftp_port": 2121,
    "ftp_remote_dir": "",
    "ftp_remember_password": False,
    "scan_workers": 64,
    "scan_tcp_timeout": 0.5,
    "last_scan_subnet": "",
    "window_width": 1280,
    "window_height": 800,
    "saved_wifi_devices": [],
    "device_names": {},
    "ftp_endpoints": {},
    "dont_show_ftp_warning": False,
    "ftp_speed_limit_mbps": 0.0,
    "scan_cache_ttl_seconds": 600,
    "theme_mode": "light",           # M10：follow_system/light/dark，默认 light 保持 v3 行为
    "track_devices_enabled": False,  # M9：USB 插拔自动刷新，默认关闭
}


class QtSettings:
    """核心 SettingsStore 包装：get/set 用 Qt 侧键名，内部映射到核心字段。"""

    def __init__(self) -> None:
        self._store = _config_mod.SettingsStore() if _config_mod else None
        self._core = self._store.load() if self._store else None
        # P1-13：核心设置损坏时 store.corrupt_file 指向隔离后的旧文件，界面要提示一次
        self.corrupt_file: Path | None = (
            getattr(self._store, "corrupt_file", None) if self._store else None)
        self._overlay_path = (
            _config_mod.default_settings_dir() / "qt_settings.json"
            if _config_mod else Path.home() / ".config" / "AdbBatchInstaller" / "qt_settings.json")
        self.overlay_corrupt_file: Path | None = None
        self._overlay: dict = dict(OVERLAY_DEFAULTS)
        try:
            if self._overlay_path.exists():
                raw = json.loads(self._overlay_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("qt_settings.json 顶层不是对象")
                self._overlay.update({k: v for k, v in raw.items() if k in _OVERLAY_KEYS})
        except Exception:
            # P1-13：overlay 损坏同样隔离、不静默丢弃
            try:
                stamp = time.strftime("%Y%m%d_%H%M%S")
                dest = self._overlay_path.with_name(
                    f"qt_settings.corrupt.{stamp}.json")
                self._overlay_path.replace(dest)
                self.overlay_corrupt_file = dest
            except OSError:
                self.overlay_corrupt_file = None
            self._overlay = dict(OVERLAY_DEFAULTS)
        self._qt_timer = None  # QTimer（save_debounced 用，退出时 cancel）

    # -- 映射 --
    def _core_key(self, key: str) -> str:
        return _CORE_KEY_MAP.get(key, key)

    def get(self, key: str, default=None):
        if key in _OVERLAY_KEYS:
            return self._overlay.get(key, OVERLAY_DEFAULTS.get(key, default))
        if self._core is None:
            return DEFAULTS.get(key, default)
        if key == "theme":
            return "dark" if getattr(self._core, "theme", "Light") == "Dark" else "light"
        if key == "install_mode":
            return str(getattr(self._core, "install_mode", "ADB")).lower()
        return getattr(self._core, self._core_key(key), DEFAULTS.get(key, default))

    def set(self, key: str, value) -> None:
        if key in _OVERLAY_KEYS:
            self._overlay[key] = value
            return
        if self._core is None:
            return
        if key == "theme":
            self._core.theme = "Dark" if value == "dark" else "Light"
        elif key == "install_mode":
            self._core.install_mode = "FTP" if str(value).lower() == "ftp" else "ADB"
        else:
            setattr(self._core, self._core_key(key), value)

    def update(self, **kwargs) -> None:
        for k, v in kwargs.items():
            self.set(k, v)

    def save(self) -> None:
        if self._store is not None and self._core is not None:
            self._store.save(self._core)
        self._save_overlay()

    def _save_overlay(self) -> None:
        import os
        try:
            self._overlay_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._overlay_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._overlay, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self._overlay_path)
        except Exception:
            pass  # overlay 写失败不影响核心设置；下次启动仍用默认值

    def save_debounced(self, delay: float = 0.5) -> None:
        """P1-8：用 Qt 定时器防抖；无 QApplication（如测试 import 阶段）则直接保存。"""
        self.cancel_pending_save()
        try:
            from PySide6.QtCore import QCoreApplication, QTimer
        except Exception:
            self.save()
            return
        if QCoreApplication.instance() is None:
            self.save()
            return
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(self.save)
        timer.start(int(delay * 1000))
        self._qt_timer = timer

    def cancel_pending_save(self) -> None:
        """退出时取消待写入的防抖保存（P1-8）。"""
        timer = self._qt_timer
        self._qt_timer = None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    def device_name(self, device_id: str) -> str:
        names = self.get("device_names") or {}
        return names.get(device_id, "")

    def set_device_name(self, device_id: str, name: str) -> None:
        names = dict(self.get("device_names") or {})
        if name:
            names[device_id] = name
        else:
            names.pop(device_id, None)
        self.set("device_names", names)
        self.save_debounced()

    # -- v4 M4：设备分组（核心 adbinstall.core.groups；存储在 settings.json，
    #    与 device_remarks 同处：device_groups 定义列表 + device_group_map 映射）--
    def list_device_groups(self) -> list[str]:
        from adbinstall.core import groups as _groups
        return _groups.list_groups(self._core) if self._core is not None else []

    def add_device_group(self, name: str) -> bool:
        from adbinstall.core import groups as _groups
        if self._core is None:
            return False
        ok = _groups.add_group(self._core, name)
        if ok:
            self.save()
        return ok

    def rename_device_group(self, old: str, new: str,
                            devices=None) -> bool:
        from adbinstall.core import groups as _groups
        if self._core is None:
            return False
        ok = _groups.rename_group(self._core, old, new, devices)
        if ok:
            self.save()
        return ok

    def delete_device_group(self, name: str, devices=None) -> bool:
        from adbinstall.core import groups as _groups
        if self._core is None:
            return False
        ok = _groups.delete_group(self._core, name, devices)
        if ok:
            self.save()
        return ok

    def set_device_groups(self, device_id: str, groups,
                          devices=None) -> list[str]:
        """设置某台设备的分组并保存（未定义的分组名自动新建）。"""
        from adbinstall.core import groups as _groups
        if self._core is None:
            return []
        out = _groups.set_device_groups(self._core, device_id, groups, devices)
        self.save()
        return out

    def apply_device_groups(self, devices) -> list:
        """按 settings 的映射回填各 DeviceInfo.groups（刷新后调用）。"""
        from adbinstall.core import groups as _groups
        if self._core is None:
            return list(devices)
        return _groups.apply_groups_to_devices(self._core, list(devices))


settings = QtSettings()


# v4 M4：设备分组的模块级入口（转发到 settings；dialogs/main_window 只调这里）。
def list_device_groups() -> list[str]:
    return settings.list_device_groups()


def add_device_group(name: str) -> bool:
    return settings.add_device_group(name)


def rename_device_group(old: str, new: str, devices=None) -> bool:
    return settings.rename_device_group(old, new, devices)


def delete_device_group(name: str, devices=None) -> bool:
    return settings.delete_device_group(name, devices)


def set_device_groups(device_id: str, groups, devices=None) -> list[str]:
    return settings.set_device_groups(device_id, groups, devices)


def apply_device_groups(devices) -> list:
    return settings.apply_device_groups(devices)

# ---------------------------------------------------------------------------
# 通用工具（优先用核心 utils；只保留纯工具函数级 fallback）
# ---------------------------------------------------------------------------

def format_size(n: int) -> str:
    if _utils is not None:
        return _utils.format_size(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.2f} GB"


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if _utils is not None:
        return _utils.format_duration(seconds)
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(seconds), 60)
    return f"{m} 分 {s} 秒"


def short_serial(serial: str) -> str:
    if len(serial) <= 8:
        return serial
    return f"{serial[:3]}…{serial[-3:]}"


def device_remark(dev) -> str:
    return getattr(dev, "remark", "") or getattr(dev, "nickname", "") or ""


def device_display_name(dev) -> str:
    if hasattr(dev, "display_name"):
        return dev.display_name
    return device_remark(dev) or getattr(dev, "model", "") or getattr(dev, "id", "")


def validate_ip_port(text: str) -> tuple[str, int] | None:
    """'192.168.1.10' -> 自动补 :5555；非法 -> None（核心 utils.parse_ip_port）。"""
    try:
        return _utils.parse_ip_port(text)
    except (ValueError, AttributeError):
        return None


def parse_subnet(text: str) -> list[str]:
    """核心 utils.parse_subnet：非法抛 ValueError（拒绝公网、掩码 < /16）。"""
    return _utils.parse_subnet(text)


def local_subnet() -> str:
    """核心 ftp.scanner.local_subnet（自动取本机网段）。"""
    return _ftp_scanner.local_subnet()


# ---------------------------------------------------------------------------
# adb 定位与状态
# ---------------------------------------------------------------------------
def find_adb() -> str | None:
    """找不到返回 None。定位器找不到时抛 AdbNotFound，这里按声明的返回
    类型收敛为 None（全部 8 处调用方都按 None 处理；make_adb_engine
    的 None 分支、adb_status 的 not path 分支才有意义）。"""
    try:
        return _locator.find_adb(settings_path=settings.get("adb_path"),
                                 app_root=_project_root())
    except Exception:
        return None


def adb_status() -> tuple[bool, str | None, str | None]:
    """(可用, 路径, 版本行)。"""
    path = find_adb()
    if not path:
        return False, path, None
    try:
        client = _adb_client.AdbClient(adb_path=path)
        ver = client.version()
        first = ver.splitlines()[0] if ver else ""
        return True, path, first or None
    except Exception:
        return False, path, None


# ---------------------------------------------------------------------------
# 设备管理（核心 DeviceManager 单例；adb 路径变了就重建）
# ---------------------------------------------------------------------------
_dm_instance: object | None = None
_dm_instance_adb: str | None = None


def get_device_manager():
    """核心 DeviceManager 单例；adb 路径变了就重建。"""
    global _dm_instance, _dm_instance_adb
    path = find_adb()
    if _dm_instance is not None and path != _dm_instance_adb:
        _dm_instance = None
        _dm_instance_adb = None
    if _dm_instance is None:
        client = _adb_client.AdbClient(adb_path=path)
        _dm_instance = _dm_mod.DeviceManager(client=client)
        _dm_instance_adb = path
    return _dm_instance


def refresh_devices(cancel=None, on_progress=None) -> list:
    """核心刷新；本机无 adb 时返回 []（界面显示 ADB 不可用引导，不崩）。"""
    mgr = get_device_manager()
    if mgr is None:
        return []
    try:
        return mgr.refresh(cancel=cancel, on_progress=on_progress)
    except Exception as exc:
        if _errors is not None and isinstance(exc, _errors.AdbNotFound):
            return []
        raise


def connect_wifi(address: str) -> tuple[bool, str, object | None]:
    """返回 (成功, 原文, DeviceInfo|None)。"""
    mgr = get_device_manager()
    path = find_adb()
    if mgr is None or _adb_client is None or path is None:
        return False, "未找到 adb", None
    try:
        client = _adb_client.AdbClient(adb_path=path)
        ok, raw = client.connect_wifi(address)
        if not ok:
            return False, raw, None
        dev = mgr.connect_wifi(address)
        if dev is None:
            dev = mgr.find(address)
        return True, raw, dev
    except Exception as exc:
        return False, str(exc), None


def disconnect_device(device) -> bool:
    """P0-3：核心 DeviceManager.disconnect（WiFi 调 adb disconnect、USB 仅移除）。"""
    mgr = get_device_manager()
    if mgr is None:
        return False
    try:
        return bool(mgr.disconnect(device))
    except Exception:
        return False


def discover_mdns() -> list[dict]:
    """核心 mDNS，按 IP 分组为 {ip, name, pair, connect}（供 WiFi 弹窗用）。"""
    path = find_adb()
    if path is None:
        return []
    try:
        found = _mdns.discover_mdns(path)
    except Exception:
        return []
    grouped: dict[str, dict] = {}
    for d in found:
        g = grouped.setdefault(d.host, {"ip": d.host, "name": d.instance_name,
                                        "pair": None, "connect": None})
        if d.is_pairing:
            g["pair"] = d.address
        else:
            g["connect"] = d.address
    return list(grouped.values())


def pair_device(host: str, code: str, cancel=None) -> tuple[bool, str, object | None]:
    """配对 + 自动连接。返回 (成功, 原文, 已连接 DeviceInfo|None)。"""
    path = find_adb()
    if path is None:
        return False, "未找到 adb", None
    try:
        ok, raw = _pairing.pair_wifi(path, host, code, cancel=cancel)
    except ValueError as exc:
        return False, str(exc), None
    except Exception as exc:
        return False, str(exc), None
    if not ok:
        return False, raw, None
    ip = host.rsplit(":", 1)[0]
    dev = None
    try:
        addr = _pairing.auto_connect_after_pair(path, ip, cancel=cancel)
        if addr:
            mgr = get_device_manager()
            dev = mgr.connect_wifi(addr) if mgr is not None else None
    except Exception:
        pass
    return True, raw, dev


# ---------------------------------------------------------------------------
# APK 解析（核心 parse_apk；缺失即大声失败，不再兜底）
# ---------------------------------------------------------------------------
def parse_apk(path: str):
    return _apk_parser.parse_apk(path)


# ---------------------------------------------------------------------------
# 已装版本 / 核对（M1/M4：复用核心 AdbClient.get_installed_version）
# ---------------------------------------------------------------------------
_installed_cache: dict[tuple[str, str], tuple[float, tuple]] = {}
INSTALLED_CACHE_TTL = 60.0  # v3-features M4：结果缓存 60 秒


def get_installed_version(device_id: str, package: str,
                          max_age: float = INSTALLED_CACHE_TTL
                          ) -> tuple[str | None, int | None]:
    """(versionName, versionCode)，查不到 -> (None, None)。带 60 秒缓存。"""
    key = (device_id, package)
    hit = _installed_cache.get(key)
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    path = find_adb()
    if path is None:
        return None, None
    try:
        client = _adb_client.AdbClient(adb_path=path)
        result = client.get_installed_version(device_id, package)
    except Exception:
        return None, None
    _installed_cache[key] = (time.monotonic(), result)
    return result


def clear_installed_cache() -> None:
    _installed_cache.clear()


def verify_install(device_id: str, apk) -> tuple[str, tuple[str | None, int | None]]:
    """M1 事后核对：比对设备上版本与 APK 版本。

    返回 (VERIFIED | MISMATCH | UNVERIFIED, (设备上 versionName, versionCode))。
    核对失败不改 SUCCESS，只追加验证标记（核心 lane 落地 InstallTask.verification
    后，本函数由引擎侧调用，Qt 只做展示）。
    """
    installed = get_installed_version(device_id, apk.package_name or "")
    if installed == (None, None):
        return "UNVERIFIED", installed
    want_code, got_code = getattr(apk, "version_code", None), installed[1]
    if want_code is not None and got_code is not None:
        return ("VERIFIED" if got_code == want_code else "MISMATCH"), installed
    want_name, got_name = getattr(apk, "version_name", None), installed[0]
    if want_name and got_name:
        return ("VERIFIED" if got_name == want_name else "MISMATCH"), installed
    return "UNVERIFIED", installed


# ---------------------------------------------------------------------------
# 卸载旧版（M6：核心 lane 应补 AdbClient.uninstall；未到位前经核心
# adb.process.run_adb 发一条 uninstall 命令，不在 Qt 层重写安装逻辑）
# ---------------------------------------------------------------------------
def uninstall_app(device_id: str, package: str) -> tuple[bool, str]:
    """adb uninstall <包名>。返回 (成功, 原文)。"""
    path = find_adb()
    if path is None:
        return False, "未找到 adb"
    # 假设接口：核心 AdbClient.uninstall(device_id, package) -> (ok, raw)
    try:
        client = _adb_client.AdbClient(adb_path=path)
        uninstall = getattr(client, "uninstall", None)
        if callable(uninstall):
            return uninstall(device_id, package)
    except Exception:
        pass
    try:
        res = _adb_process.run_adb(
            path, ["-s", device_id, "uninstall", package], timeout=60)
        raw = res.combined
        return ("success" in raw.lower()), raw
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# FTP 扫描 / 端点 / 测试连接
# ---------------------------------------------------------------------------
# M2 v4：socket 预热已下沉到核心 adbinstall.ftp.scanner.warm_up_socket()，
# Qt 侧的单侧预热（原 _warm_up_socket）已删除——Tk/CLI 走同一核心入口即受益，
# 这里不再重复预热。


def scan_subnet(subnet: str, ports: tuple[int, ...] = (2121, 21),
                workers: int = 64, tcp_timeout: float = 0.5,
                cancel_event=None, on_result=None, on_progress=None,
                adb_devices: list | None = None):
    """核心扫描（on_result 收批量 list）。"""
    return _ftp_scanner.scan_subnet(
        subnet, ports=ports, workers=workers, tcp_timeout=tcp_timeout,
        cancel_event=cancel_event, on_result=on_result,
        on_progress=on_progress, adb_devices=adb_devices)


# P1-1（M9）：扫描缓存落盘位置（测试可覆盖，与 PRESETS_PATH/HISTORY_PATH 同模式）。
SCAN_CACHE_PATH: Path | None = None


def _scan_cache_path() -> Path:
    return SCAN_CACHE_PATH or (_settings_dir() / "ftp_scan_cache.json")


def scan_with_cache(subnet: str, ports: tuple[int, ...] = (2121, 21),
                    workers: int = 64, tcp_timeout: float = 0.5,
                    cancel_event=None, on_result=None, on_progress=None,
                    adb_devices: list | None = None):
    """P1-1：两段扫描——先快速确认缓存里的 IP（经 on_result 先回传），
    再全扫补新设备；缓存落盘到设置目录（ftp_scan_cache.json），
    TTL 取核心 Settings.scan_cache_ttl_seconds（默认 600 秒）。"""
    from adbinstall.ftp.scanner import ScanCache
    from adbinstall.ftp.scanner import scan_with_cache as _core_scan_with_cache
    ttl = int(settings.get("scan_cache_ttl_seconds", 600) or 600)
    cache = ScanCache(cache_file=_scan_cache_path(), ttl_seconds=ttl)
    return _core_scan_with_cache(
        subnet, cache, ports=ports, workers=workers, tcp_timeout=tcp_timeout,
        cancel_event=cancel_event, on_result=on_result,
        on_progress=on_progress, adb_devices=adb_devices)


def storage_precheck_parallel(devices, apks, timeout: float = 5.0) -> list[str]:
    """P1-5：存储空间预检（并行、每台 5 秒超时、查不到放行）。

    先用线程池并行查每台 ADB 设备的剩余空间（每台超时 5 秒，超时/查不到
    记 None），再把查到的值喂给核心 storage_precheck（它只拦截“明显不够”，
    free 为 None 时放行）。FTP 设备没有 adb df，不参与预检。
    """
    adb_devs = []
    for d in devices or []:
        ct = str(getattr(getattr(d, "connection_type", None), "value",
                         getattr(d, "connection_type", ""))).upper()
        if ct != "FTP_ONLY":
            adb_devs.append(d)
    if not adb_devs:
        return []
    sel_apks = [a for a in (apks or []) if getattr(a, "is_selected", True)]
    if sum(getattr(a, "file_size", 0) or 0 for a in sel_apks) <= 0:
        return []
    try:
        client = _adb_client.AdbClient(adb_path=find_adb())
    except Exception:
        return []
    free: dict[str, int | None] = {}

    def _fetch(dev):
        try:
            return client.free_space_bytes(dev.id, timeout=timeout)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=max(1, len(adb_devs))) as ex:
        futs = {ex.submit(_fetch, d): d for d in adb_devs}
        for fut, dev in futs.items():
            try:
                free[dev.id] = fut.result(timeout=timeout)
            except Exception:
                free[dev.id] = None
    return _install_engine.storage_precheck(
        adb_devs, apks, free_space_fn=lambda dev: free.get(dev.id))


def get_free_space(device_id: str) -> int | None:
    """P2-13 free_space 动作：查一台设备的剩余空间（字节），查不到返回 None。"""
    try:
        client = _adb_client.AdbClient(adb_path=find_adb())
        return client.free_space_bytes(device_id, timeout=5.0)
    except Exception:
        return None


def list_remote_dir(endpoint, remote_dir: str = "") -> list[dict]:
    """S2：列出设备 FTP 远程目录（核心 FtpConnection.list_remote_dir：
    MLSD -> NLST 回落）。endpoint 可传面板 dict 或 FtpEndpoint；
    remote_dir 为空时用端点自带的 remote_dir。失败时抛异常（调用方回落手填）。"""
    from adbinstall.ftp.client import FtpConnection
    ep = endpoint if hasattr(endpoint, "host") else ftp_endpoint_from_ui_dict(endpoint)
    conn = FtpConnection(ep)
    try:
        return conn.list_remote_dir(remote_dir or ep.remote_dir or "")
    finally:
        conn.close()


def probe_ftp(host: str, ports: tuple[int, ...] = (2121, 21)) -> dict | None:
    """P1-6：对单个 IP 做轻量 FTP 探测（复用核心 scan_subnet 的单地址范围写法）。

    探测到 -> {"host","port","banner","auth_required"}；探测不到 -> None
    （调用方提示用户手动填端口/账号，不要硬编码 2121/anonymous）。
    """
    try:
        last = host.rsplit(".", 1)[-1]
        results = scan_subnet(
            f"{host.rsplit('.', 1)[0]}.{last}-{last}",
            ports=ports, workers=4, tcp_timeout=0.5)
    except Exception:
        return None
    if not results:
        return None
    r = results[0]
    return {"host": r.host, "port": r.port, "banner": r.banner,
            "auth_required": r.auth_required,
            "rtt_ms": getattr(r, "rtt_ms", None)}


def load_ftp_endpoints() -> dict:
    """settings 的 ftp_endpoints（raw dict）-> {key: FtpEndpoint}。"""
    return _ftp_endpoints.load_endpoints(settings.get("ftp_endpoints"))


def save_ftp_endpoint(ep, remember_password: bool = False) -> None:
    eps = load_ftp_endpoints()
    eps[ep.key] = ep
    settings.set("ftp_endpoints",
                 _ftp_endpoints.save_endpoints(eps, remember_password))
    settings.save()


def ftp_endpoint_from_ui_dict(d: dict):
    """UI 面板里的 FTP 设备 dict -> 核心 FtpEndpoint（nickname/remark 都认）。"""
    return FtpEndpoint(
        host=d.get("host", ""), port=int(d.get("port", 2121)),
        username=d.get("username", "anonymous"),
        password=d.get("password", "") or "",
        remote_dir=d.get("remote_dir", ""),
        passive=bool(d.get("passive", True)),
        auth_required=bool(d.get("auth_required", False)),
        remark=d.get("remark", "") or d.get("nickname", ""))


def test_ftp_connection(host: str, port: int, username: str, password: str,
                        remote_dir: str = "", timeout: int = 5) -> tuple[bool, str]:
    """测试连接：connect + login + NOOP + CWD，不传文件。"""
    import ftplib
    import socket
    try:
        ftp = ftplib.FTP()
        ftp.connect(host, port, timeout=timeout)
        ftp.login(username or "anonymous", password or "anonymous@example.com")
        ftp.voidcmd("NOOP")
        if remote_dir:
            ftp.cwd(remote_dir)
        ftp.quit()
        return True, "连接正常，可传包"
    except ftplib.error_perm as exc:
        return False, f"账号或密码不对（{exc}），请在 MT 管理器里核对"
    except ConnectionRefusedError:
        return False, "连不上：设备 FTP 服务可能没开，或端口不对"
    except (socket.timeout, TimeoutError):
        return False, "连接超时：请确认设备 FTP 服务已开启、手机与电脑在同一 WiFi"
    except Exception as exc:
        return False, f"连接失败：{exc}"


# ---------------------------------------------------------------------------
# 安装 / 推包引擎构造与任务
# ---------------------------------------------------------------------------
def _install_options(options: dict):
    # P1-8：global_concurrency 取核心 Settings，不再写死 8
    opts_cls = _install_engine.InstallOptions
    return opts_cls(
        replace=bool(options.get("replace", True)),
        grant=bool(options.get("grant", True)),
        downgrade=bool(options.get("downgrade", False)),
        test_only=bool(options.get("test", False)),
        launch_after=bool(options.get("launch", False)),
        usb_concurrency=int(options.get("usb_concurrency", 4)),
        wifi_concurrency=int(options.get("wifi_concurrency", 2)),
        global_concurrency=int(options.get(
            "global_concurrency", settings.get("global_concurrency", 8))))


def make_adb_engine(options: dict, on_task, on_log, on_engine):
    """InstallEngine(adb_path, InstallOptions, on_task, on_log, on_engine)。"""
    path = find_adb()
    if path is None:
        raise FileNotFoundError("未找到 adb")
    return _install_engine.InstallEngine(
        path, _install_options(options),
        on_task=on_task, on_log=on_log, on_engine=on_engine)


def make_ftp_engine(endpoints: dict, ftp_parallel: int, on_task, on_log, on_engine,
                    speed_limit_mbps: float | None = None):
    """P2-12：限速默认取核心 Settings.ftp_speed_limit_mbps（MB/s，0=不限）。"""
    if speed_limit_mbps is None:
        try:
            speed_limit_mbps = float(settings.get("ftp_speed_limit_mbps", 0) or 0)
        except (TypeError, ValueError):
            speed_limit_mbps = 0.0
    return _ftp_engine.FtpPushEngine(
        endpoints=endpoints, ftp_parallel=ftp_parallel,
        on_task=on_task, on_log=on_log, on_engine=on_engine,
        speed_limit_mbps=speed_limit_mbps)


def build_tasks(devices, apks, mode) -> list:
    """核心 build_tasks（笛卡尔积，按 is_selected 过滤）。mode 可传 "ADB"/"FTP"。"""
    m = InstallMode.FTP if str(mode).upper() == "FTP" else InstallMode.ADB
    return _install_engine.build_tasks(devices, apks, m)


def precheck(devices, apks, options: dict | None = None) -> list[str]:
    """核心 precheck（不调 adb）：设备/APK 未选、APK 不存在、离线、最低 SDK。"""
    return _install_engine.precheck(devices, apks,
                                    _install_options(options or {}))


def ftp_device_info(ep_dict: dict):
    """FTP 面板 dict -> DeviceInfo（connection_type=FTP_ONLY，供 FTP 引擎用）。"""
    key = ep_dict["key"]
    return DeviceInfo(
        id=key, connection_type=ConnectionType.FTP_ONLY,
        model=ep_dict.get("matched_name") or "",
        remark=ep_dict.get("nickname", "") or ep_dict.get("remark", ""),
        wifi_ip=ep_dict.get("host", ""),
        is_online=True, is_selected=True,
        status=DeviceStatus.ONLINE, ftp_endpoint_key=key)


# ---------------------------------------------------------------------------
# 导出（P1-9：Qt 改调核心 core/export.py，补远程路径与 adb 原文）
# ---------------------------------------------------------------------------
def export_results_csv(tasks, path) -> Path:
    """CSV 走核心 export_csv（列：设备/APK/模式/状态/耗时/信息）。"""
    return _export_mod.export_csv(tasks, path)


def export_results_log(tasks, path) -> Path:
    """详细文本日志（UX S8）：每任务含设备、APK、耗时、远程路径、adb 原文。

    核心 export_csv 的列不含远程路径与原文（待核心 lane 扩展 HEADER），
    导出 TXT 时由 Qt 在此补齐；CSV 本身仍走核心。
    """
    path = Path(path)
    lines = [f"ADB 批量安装工具 — 安装日志 {time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"共 {len(tasks)} 个任务", ""]
    for t in tasks:
        dev = t.device.display_name if getattr(t, "device", None) else ""
        apk = t.apk.display_name if getattr(t, "apk", None) else ""
        mode = t.mode.value if hasattr(getattr(t, "mode", None), "value") else str(getattr(t, "mode", ""))
        status = t.status.value if hasattr(getattr(t, "status", None), "value") else str(getattr(t, "status", ""))
        remote = getattr(t, "message", "") if status == "PUSHED" else ""
        lines.append(f"[{status}] {dev} | {apk} | {mode} | {t.duration:.1f}s")
        if remote:
            lines.append(f"  设备上位置：{remote}")
        if getattr(t, "message", ""):
            lines.append(f"  信息：{t.message}")
        if getattr(t, "raw_output", ""):
            lines.append(f"  adb 原文：{t.raw_output}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def export_results_html(tasks, path) -> Path:
    """HTML 汇总报告（M6）：单文件、内联样式，每台设备一行，失败标红。"""
    return _export_mod.export_html(tasks, path)


# ---------------------------------------------------------------------------
# 批次预设（M2）与安装历史（M5）—— 直接走核心落地接口，不做本地兜底。
# 核心缺失即大声失败（调用方抛异常，启动时弹框退出），绝不悄悄跑
# 一套手写 JSON 逻辑（P1-7）。
# - adbinstall.core.presets：PresetStore(path).list_names/get/put/delete，
#   Preset/PresetDevice/PresetApk dataclass + resolve()（缺失项绝不静默跳过）。
#   预设 dict 形状 = Preset.to_dict()：{name, devices:[{device_id,wifi_ip,
#   remark}], apks:[{package_name,version_code,version_name,path}],
#   options, mode, created_at, updated_at}。
# - adbinstall.core.history：HistoryStore(path).record_run/list_runs/
#   delete_entry/delete_by_id，build_run_record(summary, tasks)
#   （started_at/ended_at 为时间戳 float）。
# ---------------------------------------------------------------------------
PRESETS_PATH: Path | None = None   # 测试可覆盖：指向临时 presets.json
HISTORY_PATH: Path | None = None   # 测试可覆盖：指向临时 history.json
HISTORY_KEEP_DAYS = 90


def _settings_dir() -> Path:
    if _config_mod is not None:
        return _config_mod.default_settings_dir()
    return Path.home() / ".config" / "AdbBatchInstaller"


def _presets_path() -> Path:
    return PRESETS_PATH or (_settings_dir() / "presets.json")


def _history_path() -> Path:
    return HISTORY_PATH or (_settings_dir() / "history.json")


def _preset_store():
    from adbinstall.core.presets import PresetStore
    return PresetStore(_presets_path())


def _history_store():
    from adbinstall.core.history import HistoryStore
    return HistoryStore(_history_path())


# -- 预设（核心形状，见上） -------------------------------------------------
def list_presets() -> list[dict]:
    store = _preset_store()
    return [store.get(n).to_dict() for n in store.list_names()]


def save_preset(preset: dict) -> dict:
    from adbinstall.core.presets import Preset
    store = _preset_store()
    store.put(Preset.from_dict(dict(preset)))
    got = store.get(preset.get("name", ""))
    return got.to_dict() if got is not None else dict(preset)


def load_preset(name: str) -> dict | None:
    p = _preset_store().get(name)
    return p.to_dict() if p is not None else None


def delete_preset(name: str) -> bool:
    return bool(_preset_store().delete(name))


def resolve_preset(preset: dict, devices, apks) -> dict:
    """核心 PresetStore.resolve()：返回 {"devices", "apks",
    "missing_devices", "missing_apks"}；matched 是 DeviceInfo/ApkInfo 对象，
    missing 是 PresetDevice/PresetApk 对象。"""
    from adbinstall.core.presets import Preset
    return _preset_store().resolve(Preset.from_dict(dict(preset)),
                                   list(devices), list(apks))


# -- 历史（核心形状，见上） -------------------------------------------------
def record_history(run: dict) -> dict:
    return _history_store().record_run(dict(run))


def _history_key(run: dict):
    return (run.get("started_at"), run.get("ended_at"), run.get("mode"))


def list_history(limit: int = 100) -> list[dict]:
    return _history_store().list_runs(limit=limit)


def latest_history() -> dict | None:
    """S6：最新一条历史记录（按时间倒序第一条），没有返回 None。"""
    return _history_store().recent()


def delete_history_entry(rec) -> bool:
    """删一条历史。rec 是记录 dict（按 started_at+ended_at+mode 匹配）；
    传 str 时按旧版 id 匹配。走核心 HistoryStore 的正式删除接口。"""
    store = _history_store()
    if isinstance(rec, str):
        return store.delete_by_id(rec)
    started_at, ended_at, mode = _history_key(rec)
    return store.delete_entry(started_at, ended_at, mode)


def build_run_record(summary, tasks, preset_name: str = "") -> dict:
    """核心 build_run_record(summary: RunSummary, tasks)：一次运行转历史记录
    （白名单字段，无密码）。"""
    from adbinstall.core.history import build_run_record as _build
    return _build(summary, tasks, preset_name=preset_name)


def make_batch_engine(adb_engine, ftp_engine, on_task, on_log, on_engine):
    """M3：BatchEngine(adb_engine, ftp_engine, history_store=None, ...)。
    history_store 置空——历史由主窗口 _record_history 统一记一条，避免重复。"""
    from adbinstall.core.batch_engine import BatchEngine
    return BatchEngine(adb_engine, ftp_engine, history_store=None,
                       on_task=on_task, on_log=on_log, on_engine=on_engine)
