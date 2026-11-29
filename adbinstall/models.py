"""全部数据模型。纯 dataclass，无 UI / IO 依赖。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum


class ConnectionType(str, Enum):
    USB = "USB"
    WIFI = "WIFI"
    FTP_ONLY = "FTP_ONLY"


class DeviceStatus(str, Enum):
    OFFLINE = "OFFLINE"
    UNAUTHORIZED = "UNAUTHORIZED"
    ONLINE = "ONLINE"
    CONNECTING = "CONNECTING"
    PAIRING = "PAIRING"
    UNKNOWN = "UNKNOWN"


class InstallStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    PUSHED = "PUSHED"  # 仅 FTP：已推送，待手动安装；绝不等于 SUCCESS
    UNVERIFIED = "UNVERIFIED"  # 仅 FTP：服务端不支持 SIZE，传完无法校验；绝不写“已送达”


class VerificationStatus(str, Enum):
    """M1 装后核对标记：核对失败不改 SUCCESS，只追加该标记。"""
    UNCHECKED = "UNCHECKED"    # 未核对（未开启核对 / 非 ADB 任务）
    VERIFIED = "VERIFIED"      # 设备上版本与 APK 一致
    MISMATCH = "MISMATCH"      # 设备上有该包，但版本与 APK 不符
    UNVERIFIED = "UNVERIFIED"  # 查不到设备上版本（设备断开 / 无该包 / 超时）


class InstallMode(str, Enum):
    ADB = "ADB"
    FTP = "FTP"


class ParseStatus(str, Enum):
    OK = "OK"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


@dataclass
class DeviceInfo:
    id: str
    connection_type: ConnectionType = ConnectionType.USB
    manufacturer: str = ""
    model: str = ""
    android_version: str = ""
    sdk_level: int | None = None
    wifi_ip: str = ""
    wifi_ips: list[str] = field(default_factory=list)
    is_online: bool = False
    is_selected: bool = True
    status: DeviceStatus = DeviceStatus.UNKNOWN
    props_fetched_at: float = 0.0
    remark: str = ""  # 用户备注名
    ftp_endpoint_key: str = ""  # 关联的 FTP 端点 key
    # M4：已装版本缓存 {包名: (versionName, versionCode)}，查不到为 (None, None)
    installed_versions: dict[str, tuple[str | None, int | None]] = field(default_factory=dict)
    installed_versions_at: float = 0.0
    free_space_bytes: int | None = None  # S1：df /data 剩余空间，未知为 None

    @property
    def display_name(self) -> str:
        return self.remark or self.model or self.id

    @property
    def serial_or_ip(self) -> str:
        return self.id


@dataclass
class ApkInfo:
    path: str
    file_name: str = ""
    file_size: int = 0
    package_name: str | None = None
    app_name: str | None = None
    version_name: str | None = None
    version_code: int | None = None
    min_sdk: int | None = None
    target_sdk: int | None = None
    icon_bytes: bytes | None = None
    parse_status: ParseStatus = ParseStatus.FAILED
    parse_error: str = ""
    is_selected: bool = True

    @property
    def display_name(self) -> str:
        if self.app_name:
            return f"{self.app_name} {self.version_name or ''}".strip()
        return self.file_name or self.path


@dataclass
class InstallTask:
    id: str = ""
    device: DeviceInfo | None = None
    apk: ApkInfo | None = None
    mode: InstallMode = InstallMode.ADB
    status: InstallStatus = InstallStatus.PENDING
    message: str = ""       # 翻译后的一句话（UI 显示）
    raw_output: str = ""    # 完整原文（日志/详情窗）
    started_at: float = 0.0
    ended_at: float = 0.0
    progress: float | None = 0.0  # ADB: 0/None/1；FTP: 0..1 真实字节进度
    bytes_sent: int = 0
    bytes_total: int = 0
    attempts: int = 0
    # M1：装后核对标记（SUCCESS 不变，只追加标记）+ 设备上实际版本
    verification: VerificationStatus = VerificationStatus.UNCHECKED
    installed_version_name: str | None = None
    installed_version_code: int | None = None
    # P1-16/M10：FTP 临时文件名后缀（每任务固定一次，取消/暂停后重传可断点续传）
    ftp_tmp_suffix: str = ""
    # F-S3：FTP 推送成功后设备上的完整路径（ADB 任务为空）
    remote_path: str = ""
    # M10/S4：该任务是否被单独取消/跳过（不影响其他任务）
    cancel_requested: bool = False

    @property
    def duration(self) -> float:
        if self.started_at and self.ended_at:
            return max(0.0, self.ended_at - self.started_at)
        return 0.0

    @staticmethod
    def make_id(device_id: str, apk_path: str, mode: InstallMode) -> str:
        return f"{device_id}|{apk_path}|{mode.value}"


@dataclass
class FtpEndpoint:
    host: str
    port: int = 2121
    username: str = "anonymous"
    password: str = ""  # 默认不保存；仅用户勾选“记住密码”时才持久化
    remote_dir: str = ""
    passive: bool = True
    last_seen_at: float = 0.0
    auth_required: bool = False
    remark: str = ""

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def display(self) -> str:
        return self.remark or self.key


@dataclass
class FtpScanResult:
    host: str
    port: int
    banner: str = ""
    auth_required: bool = False
    matched_device_id: str | None = None
    first_seen_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    rtt_ms: float | None = None  # 探针往返耗时（TCP connect + banner），无则 None

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class MdnsDevice:
    instance_name: str
    service_type: str  # _adb-tls-connect._tcp / _adb-tls-pairing._tcp
    host: str
    port: int

    @property
    def is_pairing(self) -> bool:
        return "pairing" in self.service_type.lower()

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class RunSummary:
    mode: InstallMode = InstallMode.ADB
    total: int = 0
    success: int = 0   # ADB 成功数
    pushed: int = 0    # FTP 已推送数（与 success 分开计）
    failed: int = 0
    skipped: int = 0
    verified: int = 0    # M1：核对一致
    mismatch: int = 0    # M1：核对版本不符
    unverified: int = 0  # M1 核对查不到 + P0-2 FTP 未校验（分开计，不混入 success/pushed）
    started_at: float = 0.0
    ended_at: float = 0.0
    cancelled: bool = False
    paused: bool = False  # M10：结束时是否处于暂停（未跑完）
    # M3：按模式分组统计 {"ADB": {"success": n, ...}, "FTP": {...}}
    by_mode: dict = field(default_factory=dict)

    @property
    def duration(self) -> float:
        return max(0.0, self.ended_at - self.started_at)

    @property
    def completed(self) -> int:
        return self.success + self.pushed + self.failed + self.skipped


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]
