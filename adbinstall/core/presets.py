"""M2 批次预设（一键复跑）。

Preset 存在 settings.json 旁的 presets.json 里：
- 设备按序列号 / IP / 备注匹配（任一命中即算匹配到）；
- v4 M4：设备条目也可写分组名（group），匹配分组内当前全部设备；
- APK 按包名 + 版本码匹配（路径变了也能找到）；
- 存安装选项 + 模式（ADB/FTP/mixed）。
匹配不到的设备/APK 必须列出来（resolve() 返回 missing_*），
绝不静默跳过——由调用方（UI）展示并让用户确认/移除后再跑。
只存元数据；密码绝不进预设。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path

from ..config import default_settings_dir
from ..logging_setup import get_logger
from ..models import ApkInfo, DeviceInfo

log = get_logger(__name__)


def _corrupt_stamp() -> str:
    """隔离文件名时间戳：毫秒 + 随机后缀，同一毫秒两次损坏也不覆盖。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_" + "%04x" % (time.time_ns() % 0xFFFF)


@dataclass
class PresetDevice:
    device_id: str = ""   # 序列号或 IP:端口
    wifi_ip: str = ""     # 备选匹配键
    remark: str = ""      # 备选匹配键
    # v4 M4：分组匹配键。非空时该条目按分组匹配（分组内当前全部设备都匹配），
    # 分组内设备增减后复跑不用改预设。分组条目不与序列号/IP/备注混用。
    group: str = ""
    # P2-4：解析时备注命中多台设备的歧义标记（解析态，不进预设文件）。
    ambiguous: bool = False


@dataclass
class PresetApk:
    package_name: str = ""
    version_code: int | None = None
    version_name: str | None = None
    path: str = ""  # 仅作提示/优先查找用，匹配以包名+版本码为准


@dataclass
class Preset:
    name: str
    devices: list[PresetDevice] = field(default_factory=list)
    apks: list[PresetApk] = field(default_factory=list)
    options: dict = field(default_factory=dict)  # 安装选项（replace/grant/...）
    mode: str = "mixed"  # ADB / FTP / mixed（每任务按设备来源分流）
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = asdict(self)
        # P2-4：ambiguous 是解析时态，不进预设文件。
        for dev in d.get("devices", []):
            dev.pop("ambiguous", None)
        return d

    @staticmethod
    def from_dict(data: dict) -> "Preset":
        devices = []
        for d in data.get("devices", []):
            if isinstance(d, dict):
                # 旧预设条目没有 group 字段 -> 默认 ""（按序列号/IP/备注匹配）。
                devices.append(PresetDevice(**{k: v for k, v in d.items()
                                               if k in PresetDevice.__dataclass_fields__}))
        apks = [PresetApk(**d) for d in data.get("apks", [])
                if isinstance(d, dict)]
        return Preset(name=data.get("name", ""),
                      devices=devices, apks=apks,
                      options=dict(data.get("options", {})),
                      mode=data.get("mode", "mixed"),
                      created_at=float(data.get("created_at", 0) or 0),
                      updated_at=float(data.get("updated_at", 0) or 0))


def preset_from_selection(name: str, devices: list[DeviceInfo],
                          apks: list[ApkInfo], options: dict | None = None,
                          mode: str = "mixed",
                          groups: list[str] | None = None) -> Preset:
    """从当前选中设备/APK 建一个预设（只存元数据，不存密码/文件内容）。

    groups：额外追加的分组条目（v4 M4），每个分组名存一条
    PresetDevice(group=...)，resolve 时匹配分组内当前全部设备。
    """
    devs = [PresetDevice(device_id=d.id, wifi_ip=(d.wifi_ip or ""),
                         remark=d.remark or "")
            for d in devices if d.is_selected]
    for g in (groups or []):
        g = str(g or "").strip()
        if g:
            devs.append(PresetDevice(group=g))
    pkgs = [PresetApk(package_name=a.package_name or "",
                      version_code=a.version_code,
                      version_name=a.version_name, path=a.path)
            for a in apks if a.is_selected]
    return Preset(name=name, devices=devs, apks=pkgs,
                  options=dict(options or {}), mode=mode)


class PresetStore:
    """presets.json 的读写：损坏时隔离，不抛错、不丢旧文件。"""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else default_settings_dir() / "presets.json"
        self._presets: dict[str, Preset] = {}
        self.load()

    def load(self) -> dict[str, Preset]:
        if not self.path.exists():
            self._presets = {}
            return self._presets
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("presets.json 顶层不是对象")
        except Exception as exc:  # noqa: BLE001
            stamp = _corrupt_stamp()
            corrupt = self.path.with_name(f"presets.corrupt.{stamp}.json")
            try:
                self.path.replace(corrupt)
            except OSError:
                pass
            log.warning("presets.json 损坏（%s），已隔离并恢复空预设", exc)
            self._presets = {}
            return self._presets
        out: dict[str, Preset] = {}
        for name, data in raw.items():
            if isinstance(data, dict):
                try:
                    data = dict(data)
                    data.setdefault("name", name)
                    out[name] = Preset.from_dict(data)
                except Exception as exc:  # noqa: BLE001 - 单条坏预设不毁全部
                    log.warning("预设 %s 损坏，已跳过：%s", name, exc)
        self._presets = out
        return out

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {name: p.to_dict() for name, p in self._presets.items()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)
        return self.path

    def list_names(self) -> list[str]:
        return sorted(self._presets)

    def get(self, name: str) -> Preset | None:
        return self._presets.get(name)

    def put(self, preset: Preset) -> None:
        if not preset.name:
            raise ValueError("预设必须有名字")
        preset.updated_at = time.time()
        self._presets[preset.name] = preset
        self.save()

    def delete(self, name: str) -> bool:
        if name in self._presets:
            del self._presets[name]
            self.save()
            return True
        return False

    # -- 匹配 -------------------------------------------------------------
    # 匹配优先级（同一条目内，按顺序取第一个命中的键；分组条目除外，见下）：
    #   1. 分组（group 非空）：分组是显式集合，分组内当前全部设备都匹配，
    #      分组内设备增减后复跑不用改预设；同一条目上的序列号/IP/备注
    #      在分组条目里被忽略（不与分组混用，避免一条目两种语义）。
    #   2. 序列号/id 精确匹配（最稳定的身份键）。
    #   3. WiFi IP（含 id 为 IP:端口、端口变了时按 IP 匹配）。
    #   4. 备注名（非唯一键：命中多台时歧义未匹配，绝不静默取第一台）。
    @staticmethod
    def match_devices(want: PresetDevice, devices: list[DeviceInfo]) -> list[DeviceInfo]:
        """v4 M4：分组条目匹配分组内当前全部设备（按传入列表顺序）。

        非分组条目走 match_device() 的单台匹配，这里返回至多一台的列表，
        供 resolve() 统一处理（去重逻辑只写一份）。
        """
        if want.group:
            from .groups import devices_in_group
            return devices_in_group(devices, want.group)
        got = PresetStore.match_device(want, devices)
        return [got] if got is not None else []

    @staticmethod
    def match_device(want: PresetDevice, devices: list[DeviceInfo]) -> DeviceInfo | None:
        """设备匹配：序列号/id 优先，其次 WiFi IP，再次备注名。

        分组条目（group 非空）不走这里——请用 match_devices()，它返回
        分组内全部设备；这里对分组条目返回 None，避免只取第一台的误用。

        P2-4：备注不是唯一键——纯备注匹配命中多台时返回 None（歧义未匹配），
        绝不静默取第一台；调用方（resolve）把该条目进缺失列表。
        序列号/IP 精确匹配优先于备注，不受歧义影响。
        """
        if want.group:
            return None
        if want.device_id:
            for d in devices:
                if d.id == want.device_id:
                    return d
        if want.wifi_ip:
            for d in devices:
                ips = ([d.wifi_ip] if d.wifi_ip else []) + (d.wifi_ips or [])
                if want.wifi_ip in ips:
                    return d
                if ":" in d.id and d.id.split(":")[0] == want.wifi_ip:
                    return d
        if want.device_id and ":" in want.device_id:
            # 预设里的 id 含 IP:端口时，端口变了（重连换端口）也按 IP 匹配
            want_ip = want.device_id.split(":")[0]
            for d in devices:
                ips = ([d.wifi_ip] if d.wifi_ip else []) + (d.wifi_ips or [])
                if want_ip in ips:
                    return d
                if ":" in d.id and d.id.split(":")[0] == want_ip:
                    return d
        if want.remark:
            hits = [d for d in devices if d.remark and d.remark == want.remark]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                log.warning("备注 %r 命中 %d 台设备，歧义未匹配（请用序列号/IP 区分）：%s",
                            want.remark, len(hits),
                            ", ".join(d.id for d in hits))
                return None
        return None

    @staticmethod
    def remark_matches(want: PresetDevice, devices: list[DeviceInfo]) -> list[DeviceInfo]:
        """P2-4：备注匹配到的全部设备（供 resolve 判断是否歧义）。"""
        if not want.remark:
            return []
        return [d for d in devices if d.remark and d.remark == want.remark]

    @staticmethod
    def match_apk(want: PresetApk, apks: list[ApkInfo]) -> ApkInfo | None:
        """APK 匹配：包名 + 版本码；版本码为空时只按包名；路径仅作决胜参考。"""
        if not want.package_name:
            # 无包名的条目只能按路径匹配（未解析的 APK）
            for a in apks:
                if want.path and a.path == want.path:
                    return a
            return None
        candidates = [a for a in apks if a.package_name == want.package_name]
        if not candidates:
            return None
        if want.version_code is not None:
            for a in candidates:
                if a.version_code == want.version_code:
                    return a
            return None
        if want.path:
            for a in candidates:
                if a.path == want.path:
                    return a
        return candidates[0]

    def resolve(self, preset: Preset, devices: list[DeviceInfo],
                apks: list[ApkInfo]) -> dict:
        """打开预设：返回匹配到的与缺失的，缺失项必须展示给用户确认。

        返回 {"devices": [...], "apks": [...],
              "missing_devices": [PresetDevice...], "missing_apks": [PresetApk...]}
        """
        matched_devs, missing_devs = [], []
        for want in preset.devices:
            # v4 M4：分组条目一次匹配多台；非分组条目一次匹配一台。
            # 去重（P2-3）复用同一段逻辑：同一设备被多个条目匹配到时只保留第一次。
            got_list = self.match_devices(want, devices)
            if not got_list:
                # P2-4：备注命中多台 -> 标“歧义未匹配”进缺失列表，不静默装错设备。
                if not want.group and len(self.remark_matches(want, devices)) > 1:
                    missing_devs.append(replace(want, ambiguous=True))
                    continue
                missing_devs.append(want)
                continue
            for got in got_list:
                if any(d.id == got.id for d in matched_devs):
                    log.info("预设去重：设备 %s 被多个条目匹配到，只保留第一次匹配",
                             got.id)
                    continue
                matched_devs.append(got)
        matched_apks, missing_apks = [], []
        for want in preset.apks:
            got = self.match_apk(want, apks)
            if got is None:
                missing_apks.append(want)
                continue
            # P2-3：同一 APK 被多个预设条目匹配到时只保留第一个。
            if any(a.path == got.path for a in matched_apks):
                log.info("预设去重：APK %s 被多个条目匹配到，只保留第一次匹配",
                         got.path)
                continue
            matched_apks.append(got)
        return {"devices": matched_devs, "apks": matched_apks,
                "missing_devices": missing_devs, "missing_apks": missing_apks}
