"""设置持久化：兼容原版 %APPDATA%/AdbBatchInstaller/settings.json 的 PascalCase 字段，
缺失补默认、损坏隔离为 settings.corrupt.<时间>.json；原子写。"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .logging_setup import get_logger

log = get_logger(__name__)

# 原版 PascalCase 字段 -> 本模块 snake_case 字段
_LEGACY_MAP = {
    "AdbPath": "adb_path",
    "UsbConcurrency": "usb_concurrency",
    "WifiConcurrency": "wifi_concurrency",
    "InstallReplace": "install_replace",
    "GrantPermissions": "grant_permissions",
    "AllowDowngrade": "allow_downgrade",
    "AllowTestPackages": "allow_test_packages",
    "LaunchAfterInstall": "launch_after_install",
    "SavedWifiDevices": "saved_wifi_devices",
    "Theme": "theme",
    "WindowWidth": "window_width",
    "WindowHeight": "window_height",
    "SplitMainDistance": "split_main_distance",
    "SplitMidDistance": "split_mid_distance",
}


@dataclass
class Settings:
    # 原版字段（默认值与原版 AppSettings 一致，单一事实来源）
    adb_path: str | None = None
    usb_concurrency: int = 4
    wifi_concurrency: int = 2
    install_replace: bool = True
    grant_permissions: bool = True
    allow_downgrade: bool = False
    allow_test_packages: bool = False
    launch_after_install: bool = False
    saved_wifi_devices: list[str] = field(default_factory=list)
    theme: str = "Light"
    window_width: int = 1280
    window_height: int = 800
    split_main_distance: int = 380
    split_mid_distance: int = 480
    # v2 新增 snake_case 字段
    install_mode: str = "ADB"
    ftp_concurrency: int = 3
    ftp_endpoints: dict = field(default_factory=dict)
    last_scan_subnet: str = ""
    ftp_remote_dir_default: str = ""
    ftp_remember_password: bool = False
    scan_workers: int = 64
    scan_tcp_timeout: float = 0.5
    device_remarks: dict = field(default_factory=dict)
    # v4 M4：设备分组。device_groups 为分组名列表（定义顺序即界面展示顺序）；
    # device_group_map 为设备 id -> 分组名列表（与 device_remarks 同处 settings.json）。
    device_groups: list[str] = field(default_factory=list)
    device_group_map: dict = field(default_factory=dict)
    global_concurrency: int = 8
    # v3 新增
    ftp_speed_limit_mbps: float = 0.0  # S12：每设备 FTP 限速 MB/s，0=不限
    scan_cache_ttl_seconds: int = 600  # M9：扫描缓存 10 分钟
    history_retention_days: int = 90  # M5：安装历史保留 90 天
    # v4 新增（核心缺口代理）
    theme_mode: str = "light"  # M10：follow_system/light/dark，默认 light 保持 v3 行为
    track_devices_enabled: bool = False  # M9：插拔自动刷新，默认关闭
    # v5 新增
    auto_retry_failed: bool = True  # M4：超时/瞬断类失败自动重跑一次，默认开
    timeout_multiplier: float = 1.0  # M5：超时倍率 0.5×–2×，默认 1×
    ftp_scan_ports: list[int] = field(default_factory=lambda: [2121, 21])  # M6
    wifi_reconnect_enabled: bool = True  # M10：WiFi 断线自动重连，默认开
    log_retention_days: int = 30  # S3：日志按天滚动保留天数，默认 30 天
    # v6 新增
    concurrency_mode: str = "manual"  # M8：并发自动/手动（auto/manual），默认手动
    precheck_mode: str = "warn"  # S2：预检“拦截/只提示”（block/warn），默认只提示
    check_update_on_startup: bool = True  # v6 新 P2-16：启动时检查更新，默认开

    def clamp(self) -> None:
        def _int(v, default):
            try:
                return int(v)
            except (TypeError, ValueError):
                return default
        self.usb_concurrency = max(1, min(16, _int(self.usb_concurrency, 4)))
        self.wifi_concurrency = max(1, min(8, _int(self.wifi_concurrency, 2)))
        self.ftp_concurrency = max(1, min(4, _int(self.ftp_concurrency, 3)))
        self.global_concurrency = max(1, min(16, _int(self.global_concurrency, 8)))
        self.scan_workers = max(1, min(128, _int(self.scan_workers, 64)))
        try:
            self.scan_tcp_timeout = max(0.1, min(2.0, float(self.scan_tcp_timeout)))
        except (TypeError, ValueError):
            self.scan_tcp_timeout = 0.5
        try:
            self.ftp_speed_limit_mbps = max(0.0, min(1000.0, float(self.ftp_speed_limit_mbps)))
        except (TypeError, ValueError):
            self.ftp_speed_limit_mbps = 0.0
        self.scan_cache_ttl_seconds = max(60, min(3600, _int(self.scan_cache_ttl_seconds, 600)))
        self.history_retention_days = max(1, min(365, _int(self.history_retention_days, 90)))
        # v5 M4/M5/M6/M10/S3：布尔归一、倍率与端口列表校验。
        def _bool(v, default):
            if isinstance(v, str):
                return v.strip().lower() in ("1", "true", "yes", "on")
            return bool(v) if v is not None else default
        self.auto_retry_failed = _bool(self.auto_retry_failed, True)
        self.wifi_reconnect_enabled = _bool(self.wifi_reconnect_enabled, True)
        self.check_update_on_startup = _bool(self.check_update_on_startup, True)
        try:
            self.timeout_multiplier = max(
                0.5, min(2.0, float(self.timeout_multiplier)))
        except (TypeError, ValueError):
            self.timeout_multiplier = 1.0
        self.log_retention_days = max(1, min(365, _int(self.log_retention_days, 30)))
        # M6：端口列表只留 1–65535 的整数，去重保序；全非法/为空时回落默认。
        # v6 G-12（新 P2-20）：float 与 bool 显式拒绝并记 warning——
        # 2121.5 静默截成 2121、True 变成端口 1 都是“以为填对了其实没对”。
        # 字符串数字（如 "2121"）仍接受（对话框输入走字符串）。
        ports: list[int] = []
        try:
            raw_ports = list(self.ftp_scan_ports or [])
        except TypeError:
            raw_ports = []
        for p in raw_ports:
            if isinstance(p, bool):
                log.warning("扫描端口 %r 是布尔值，已忽略（端口应为 1–65535 的整数）", p)
                continue
            if isinstance(p, float):
                log.warning("扫描端口 %r 是浮点数，已忽略（端口应为 1–65535 的整数，"
                            "不做静默截断）", p)
                continue
            try:
                n = int(p)
            except (TypeError, ValueError):
                continue
            if 1 <= n <= 65535 and n not in ports:
                ports.append(n)
        self.ftp_scan_ports = ports or [2121, 21]
        # v6 新 P2-19：端口数无上限，但超 5 个时提示——扫描耗时随端口数
        # 线性增长（主机数 × 端口数 × 超时 / 线程数），填 50 个端口全网段
        # 扫下来要 100 秒以上；提示只警告，不硬拦（不改用户已存的配置）。
        if len(self.ftp_scan_ports) > 5:
            log.warning("扫描端口共 %d 个（超过 5 个），扫描耗时随端口数线性增长，"
                        "建议只保留常用的几个端口", len(self.ftp_scan_ports))
        # v6 M8/S2：新开关只认两档，非法值回落默认（手动 / 只提示）。
        if str(self.concurrency_mode or "").strip().lower() not in ("auto", "manual"):
            self.concurrency_mode = "manual"
        else:
            self.concurrency_mode = str(self.concurrency_mode).strip().lower()
        if str(self.precheck_mode or "").strip().lower() not in ("block", "warn"):
            self.precheck_mode = "warn"
        else:
            self.precheck_mode = str(self.precheck_mode).strip().lower()
        if self.install_mode not in ("ADB", "FTP"):
            self.install_mode = "ADB"
        if self.theme not in ("Light", "Dark"):
            self.theme = "Light"
        # M10：theme_mode 只认三档，非法值回落 light（保持 v3 行为）。
        if str(self.theme_mode or "").strip().lower() not in (
                "follow_system", "light", "dark"):
            self.theme_mode = "light"
        else:
            self.theme_mode = str(self.theme_mode).strip().lower()
        # M9：默认关闭；旧设置里可能是字符串，做一次布尔归一。
        if isinstance(self.track_devices_enabled, str):
            self.track_devices_enabled = self.track_devices_enabled.strip().lower() in (
                "1", "true", "yes", "on")
        else:
            self.track_devices_enabled = bool(self.track_devices_enabled)
        # v4 M4：分组名去重保序、去空白；映射只留已定义分组（删分组后残留自动清掉）；
        # 映射里出现的分组自动补进定义列表（旧 settings 只有映射没有定义时也能恢复）。
        seen: set[str] = set()
        clean_groups: list[str] = []
        for g in (self.device_groups or []):
            g = str(g).strip()
            if g and g not in seen:
                seen.add(g)
                clean_groups.append(g)
        clean_map: dict = {}
        for dev_id, gs in (self.device_group_map or {}).items():
            keep = []
            for g in (gs or []):
                g = str(g).strip()
                if g and g not in keep:
                    keep.append(g)
                    if g not in seen:
                        seen.add(g)
                        clean_groups.append(g)
            if keep:
                clean_map[str(dev_id)] = keep
        self.device_groups = clean_groups
        self.device_group_map = clean_map


def default_settings_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home()))
        return base / "AdbBatchInstaller"
    return Path.home() / ".config" / "AdbBatchInstaller"


class SettingsStore:
    """读写 settings.json；损坏时隔离并恢复默认（不抛错、不丢旧文件）。"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_settings_dir() / "settings.json"
        self.settings = Settings()
        self.corrupt_file: Path | None = None

    def load(self) -> Settings:
        if not self.path.exists():
            self.settings = Settings()
            return self.settings
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings.json 顶层不是对象")
        except Exception as exc:  # noqa: BLE001 - 损坏隔离
            stamp = (time.strftime("%Y%m%d_%H%M%S")
                     + f"_{int(time.time() * 1000) % 1000:03d}_{time.time_ns() % 0xFFFF:04x}")
            self.corrupt_file = self.path.with_name(f"settings.corrupt.{stamp}.json")
            try:
                self.path.replace(self.corrupt_file)
            except OSError:
                self.corrupt_file = None
            log.warning("settings.json 损坏（%s），已隔离并恢复默认", exc)
            self.settings = Settings()
            return self.settings
        data: dict = {}
        for key, value in raw.items():
            if key in _LEGACY_MAP:
                data[_LEGACY_MAP[key]] = value
            elif key in Settings.__dataclass_fields__:
                data[key] = value
            # 未知字段直接丢弃
        merged = Settings()
        for key, value in data.items():
            try:
                setattr(merged, key, value)
            except Exception:  # noqa: BLE001
                continue
        merged.clamp()
        self.settings = merged
        return merged

    def save(self, settings: Settings | None = None) -> Path:
        settings = settings or self.settings
        settings.clamp()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(settings)
        fd, tmp = tempfile.mkstemp(prefix="settings.", suffix=".tmp",
                                   dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.settings = settings
        return self.path
