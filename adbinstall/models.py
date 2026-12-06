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
    # M4（v4）：设备分组，一台设备可进 0~n 个组；分组定义与映射存在 settings.json
    groups: list[str] = field(default_factory=list)
    # M4：已装版本缓存 {包名: (versionName, versionCode)}，查不到为 (None, None)
    installed_versions: dict[str, tuple[str | None, int | None]] = field(default_factory=dict)
    installed_versions_at: float = 0.0
    free_space_bytes: int | None = None  # S1：df /data 剩余空间，未知为 None
    # S8（v4）：电量百分比（0~100，未知为 None）与上次在线时间（epoch 秒，
    # 从未在线为 0.0）；由 DeviceManager 维护，供设备卡片第二行展示。
    battery_level: int | None = None
    last_seen_at: float = 0.0
    # v5 P1-11：刷新后消失的设备标 OFFLINE 保留，disconnected=True 表示
    # “已断开”（USB 拔出也保留，选中不丢）；再次出现时由刷新清掉。
    disconnected: bool = False

    @property
    def display_name(self) -> str:
        return self.remark or self.model or self.id

    @property
    def serial_or_ip(self) -> str:
        return self.id

    def to_dict(self) -> dict:
        """序列化（只含元数据）。groups 缺失的旧记录由 from_dict() 补 []。"""
        return {
            "id": self.id,
            "connection_type": self.connection_type.value,
            "manufacturer": self.manufacturer,
            "model": self.model,
            "android_version": self.android_version,
            "sdk_level": self.sdk_level,
            "wifi_ip": self.wifi_ip,
            "wifi_ips": list(self.wifi_ips),
            "is_online": self.is_online,
            "is_selected": self.is_selected,
            "status": self.status.value,
            "props_fetched_at": self.props_fetched_at,
            "remark": self.remark,
            "ftp_endpoint_key": self.ftp_endpoint_key,
            "installed_versions": {
                k: [v[0], v[1]] for k, v in self.installed_versions.items()},
            "installed_versions_at": self.installed_versions_at,
            "free_space_bytes": self.free_space_bytes,
            "battery_level": self.battery_level,
            "last_seen_at": self.last_seen_at,
            "disconnected": self.disconnected,
            "groups": list(self.groups),
        }

    @staticmethod
    def from_dict(data: dict) -> "DeviceInfo":
        """反序列化：没有 groups 字段的旧记录默认为 []（兼容旧数据）。"""
        installed = {}
        for k, v in (data.get("installed_versions") or {}).items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                installed[k] = (v[0], v[1])
        return DeviceInfo(
            id=data.get("id", ""),
            connection_type=ConnectionType(data.get("connection_type", "USB")),
            manufacturer=data.get("manufacturer", ""),
            model=data.get("model", ""),
            android_version=data.get("android_version", ""),
            sdk_level=data.get("sdk_level"),
            wifi_ip=data.get("wifi_ip", ""),
            wifi_ips=list(data.get("wifi_ips") or []),
            is_online=bool(data.get("is_online", False)),
            is_selected=bool(data.get("is_selected", True)),
            status=DeviceStatus(data.get("status", "UNKNOWN")),
            props_fetched_at=float(data.get("props_fetched_at", 0) or 0),
            remark=data.get("remark", ""),
            ftp_endpoint_key=data.get("ftp_endpoint_key", ""),
            installed_versions=installed,
            installed_versions_at=float(data.get("installed_versions_at", 0) or 0),
            free_space_bytes=data.get("free_space_bytes"),
            battery_level=data.get("battery_level"),
            last_seen_at=float(data.get("last_seen_at", 0) or 0),
            disconnected=bool(data.get("disconnected", False)),
            groups=list(data.get("groups") or []),
        )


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
    # M7：签名 SHA-256（META-INF 证书 DER 的 SHA-256；解析失败为 None，
    # 详情显示“签名未知”，不拦安装）、权限、架构
    signature_sha256: str | None = None
    permissions: list[str] = field(default_factory=list)
    abis: list[str] = field(default_factory=list)
    # v6 S10：文件 SHA-256（传错文件时能对上号；解析时算，见 apk/parser）
    # 与渠道推断（文件名/签名推断，推断不出为 "未知渠道"，不猜）。
    sha256: str | None = None
    channel: str = "未知渠道"
    # M8：分包检测结果
    is_split: bool = False
    split_kind: str | None = None  # "apks" / "xapk" / "apkm" / "zip-splits"
    split_apks: list[str] = field(default_factory=list)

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
    # v6 M7：指纹合并后该设备全部 IP（未合并时为空列表，只含本行 host）；
    # v6 S5：是否缓存里的已知设备（扫描时置顶展示用），以及换 IP 前的旧 IP
    # （认出换 IP 的已知设备时填，供 UI 提示“IP 从 .101 变成了 .107”）。
    ips: list[str] = field(default_factory=list)
    known: bool = False
    ip_changed_from: str = ""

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
    # M8：分包 memo 计数——分包任务同时计入 success/failed（保持 total /
    # completed 不变量与 BatchEngine 合并口径），split_* 只说明其中有
    # 几个是分包；普通成功 = success - split_success
    split_success: int = 0
    split_failed: int = 0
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
