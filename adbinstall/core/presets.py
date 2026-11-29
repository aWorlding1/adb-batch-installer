"""M2 批次预设（一键复跑）。

Preset 存在 settings.json 旁的 presets.json 里：
- 设备按序列号 / IP / 备注匹配（任一命中即算匹配到）；
- APK 按包名 + 版本码匹配（路径变了也能找到）；
- 存安装选项 + 模式（ADB/FTP/mixed）。
匹配不到的设备/APK 必须列出来（resolve() 返回 missing_*），
绝不静默跳过——由调用方（UI）展示并让用户确认/移除后再跑。
只存元数据；密码绝不进预设。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..config import default_settings_dir
from ..logging_setup import get_logger
from ..models import ApkInfo, DeviceInfo

log = get_logger(__name__)


@dataclass
class PresetDevice:
    device_id: str = ""   # 序列号或 IP:端口
    wifi_ip: str = ""     # 备选匹配键
    remark: str = ""      # 备选匹配键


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
        return d

    @staticmethod
    def from_dict(data: dict) -> "Preset":
        devices = [PresetDevice(**d) for d in data.get("devices", [])
                   if isinstance(d, dict)]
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
                          mode: str = "mixed") -> Preset:
    """从当前选中设备/APK 建一个预设（只存元数据，不存密码/文件内容）。"""
    devs = [PresetDevice(device_id=d.id, wifi_ip=(d.wifi_ip or ""),
                         remark=d.remark or "")
            for d in devices if d.is_selected]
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
            stamp = time.strftime("%Y%m%d_%H%M%S")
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
    @staticmethod
    def match_device(want: PresetDevice, devices: list[DeviceInfo]) -> DeviceInfo | None:
        """设备匹配：序列号/id 优先，其次 WiFi IP，再次备注名。"""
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
            for d in devices:
                if d.remark and d.remark == want.remark:
                    return d
        return None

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
            got = self.match_device(want, devices)
            (matched_devs if got else missing_devs).append(got or want)
        matched_apks, missing_apks = [], []
        for want in preset.apks:
            got = self.match_apk(want, apks)
            (matched_apks if got else missing_apks).append(got or want)
        return {"devices": matched_devs, "apks": matched_apks,
                "missing_devices": missing_devs, "missing_apks": missing_apks}
