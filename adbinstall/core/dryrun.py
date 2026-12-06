"""v6 M9：--dry-run 预演——只做解析、匹配与预检，不装、不传。

plan_run(preset, devices, apks, settings) -> dict：
{"install": [...], "skip": [...], "fail": [...]}，每项
{"device": str, "apk": str, "reason": str}。

预检项（只用传进来的数据，不调 adb、不读设备）：
- 预设解析与匹配：复用 PresetStore.resolve（与 GUI/静默模式同一套
  匹配规则：设备按序列号/IP/备注/分组，APK 按包名+版本码）；
  匹配不到的设备/APK 进 fail（reason 写清缺什么）。
- 设备离线 -> fail；APK 文件不存在 -> fail；APK 最低 SDK 高于设备
  SDK -> fail；APK 总大小超设备剩余空间（device.free_space_bytes
  已知时）-> fail。
- 同包签名不一致（check_signature_conflicts）-> skip（只警告不硬拦，
  与 v5 S1 口径一致：reason 写清冲突）；同包同版本多路径疑似重复
  同样进 skip。
- 设备上已装版本比要装的新（device.installed_versions 缓存里有，
  且预设/设置不允许降级）-> skip（reason 写清需降级）。
- 其余进 install，reason 为 "可安装"。

settings 只读 precheck 相关字段（目前不用作拦截判断，拦截/只提示
的开关由 UI 侧用 core/precheck.assess_precheck 处理）；传 None 也行。
"""
from __future__ import annotations

from pathlib import Path

from ..apk.signature import check_signature_conflicts
from ..logging_setup import get_logger
from ..models import DeviceStatus
from .presets import PresetStore

log = get_logger(__name__)


def _item(device: str, apk: str, reason: str) -> dict:
    return {"device": device or "", "apk": apk or "", "reason": reason or ""}


def plan_run(preset, devices, apks, settings=None) -> dict:
    """预演一次运行：返回 {"install", "skip", "fail"} 三类清单。"""
    install: list[dict] = []
    skip: list[dict] = []
    fail: list[dict] = []
    if preset is None:
        return {"install": install, "skip": skip,
                "fail": [_item("", "", "预设不存在")]}
    devices = list(devices or [])
    apks = list(apks or [])
    try:
        resolved = PresetStore().resolve(preset, devices, apks)
    except Exception as exc:  # noqa: BLE001 - 匹配异常按“全缺失”报
        log.warning("预演匹配失败：%s", exc)
        return {"install": install, "skip": skip,
                "fail": [_item("", "", f"预设解析失败：{exc}")]}
    for want in resolved["missing_devices"]:
        tag = "（备注歧义，未匹配）" if getattr(want, "ambiguous", False) else ""
        fail.append(_item(want.device_id or want.remark or "?",
                          "", f"设备未找到{tag}"))
    for want in resolved["missing_apks"]:
        fail.append(_item("", want.package_name or "?",
                          "APK 未找到（包名/版本码未在传入的 APK 里匹配到）"))
    devices_ok = resolved["devices"]
    apks_ok = resolved["apks"]

    # 签名冲突只警告不硬拦：冲突涉及的（设备，APK）对进 skip。
    # 警告文案形如“包名 com.x 有 2 种不同签名（…）”，包名只含
    # [A-Za-z0-9_.]，用字符类取包名（不用子串匹配，避免 com.a 误命中
    # com.ab 的警告；也不用 \S+?，它会把“有 2 种不同签名”也吞进去）。
    import re as _re
    conflict_pkgs: set[str] = set()
    for warn in check_signature_conflicts(apks_ok):
        m = _re.search(r"包名\s+([A-Za-z0-9_.]+)", warn)
        if m:
            conflict_pkgs.add(m.group(1))
    conflict_warned: set[str] = set()

    total_size = sum(a.file_size or 0 for a in apks_ok)
    for dev in devices_ok:
        dev_label = dev.display_name or dev.id
        if dev.status is DeviceStatus.OFFLINE or not dev.is_online:
            for apk in apks_ok:
                fail.append(_item(dev_label, apk.display_name or apk.path,
                                  "设备离线"))
            continue
        for apk in apks_ok:
            apk_label = apk.display_name or apk.path
            if apk.path and not Path(apk.path).is_file():
                fail.append(_item(dev_label, apk_label, "APK 文件不存在"))
                continue
            if (apk.min_sdk is not None and dev.sdk_level is not None
                    and apk.min_sdk > dev.sdk_level):
                fail.append(_item(
                    dev_label, apk_label,
                    f"APK 要求最低 Android API {apk.min_sdk}，"
                    f"设备只有 API {dev.sdk_level}"))
                continue
            free = getattr(dev, "free_space_bytes", None)
            if (free is not None and total_size > 0 and total_size > free):
                from ..utils import format_size
                fail.append(_item(
                    dev_label, apk_label,
                    f"空间不足：设备剩余 {format_size(free)}，"
                    f"要装的 APK 共 {format_size(total_size)}"))
                continue
            if apk.package_name in conflict_pkgs:
                key = f"{dev.id}|{apk.package_name}"
                if key not in conflict_warned:
                    conflict_warned.add(key)
                    skip.append(_item(
                        dev_label, apk_label,
                        f"包名 {apk.package_name} 签名不一致/疑似重复，"
                        "请确认只装其中一种来源后再继续（只警告，不硬拦）"))
                # 同包冲突的每一对都跳过预演安装（只记一条 skip，不重复刷屏）。
                continue
            installed = (dev.installed_versions or {}).get(
                apk.package_name or "")
            if (installed and apk.version_code is not None
                    and installed[1] is not None
                    and installed[1] > apk.version_code):
                skip.append(_item(
                    dev_label, apk_label,
                    f"需要降级安装（设备上版本码 {installed[1]} > "
                    f"要装的 {apk.version_code}），预演不装"))
                continue
            install.append(_item(dev_label, apk_label, "可安装"))
    return {"install": install, "skip": skip, "fail": fail}
