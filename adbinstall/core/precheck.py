"""v6 S2：预检补两项的核心支持——电量 <15% 与空间不足的判定函数。

UI 侧（Qt/Tk）负责提示/拦截的展示；本模块只做判定，返回结构化结果，
供 UI 与静默模式共用：

assess_precheck(devices, apks, settings=None, free_space_fn=None) -> dict：
{"warnings": [str...], "blocks": [str...]}
- 电量：device.battery_level 已知且 < 15 时提示“电量低，安装中可能关机”
  （< 5 时文案加重）；未知电量不提示、不拦截。
- 空间：APK 总大小 > 设备剩余空间时提示/拦截；剩余空间未知
  （free_space_fn 返回 None 或查不到）时放行，不拦截。
- settings.precheck_mode 读 Settings（"warn" 只提示 / "block" 拦截），
  默认 "warn"（只提示，不误拦）；settings 为 None 时按 "warn"。
- free_space_fn(device) -> 剩余字节数或 None；为 None 时用
  DeviceManager.get_free_space（需要 adb，查不到放行）。

check_battery(device, threshold=15) / check_space(devices, apks,
free_space_fn=None) 是两个单项判定函数，供 UI 单独调用。
"""
from __future__ import annotations

from ..logging_setup import get_logger
from ..utils import format_size

log = get_logger(__name__)

LOW_BATTERY_THRESHOLD = 15
CRITICAL_BATTERY_THRESHOLD = 5


def check_battery(device, threshold: int = LOW_BATTERY_THRESHOLD) -> str | None:
    """电量判定：电量已知且 < threshold 时返回提示文案，否则 None。

    < 5% 时文案加重（随时可能关机）。电量未知（None）返回 None。
    """
    level = getattr(device, "battery_level", None)
    if level is None:
        return None
    try:
        level = int(level)
    except (TypeError, ValueError):
        return None
    name = getattr(device, "display_name", "") or getattr(device, "id", "")
    if level < CRITICAL_BATTERY_THRESHOLD:
        return (f"电量极低：{name} 仅剩 {level}%（低于 {CRITICAL_BATTERY_THRESHOLD}%），"
                "安装中很可能关机，建议先充电")
    if level < threshold:
        return (f"电量低：{name} 仅剩 {level}%（低于 {threshold}%），"
                "安装中可能关机")
    return None


def check_space(devices, apks, free_space_fn=None) -> list[str]:
    """空间判定：返回每台空间不足设备的提示文案列表（空 = 都够）。

    APK 总大小 > 设备剩余空间时才报；剩余空间查不到（None）放行。
    free_space_fn 为 None 时用 DeviceManager.get_free_space 查
    （需要 adb；查不到放行，不抛错）。
    """
    sel_devs = [d for d in (devices or []) if getattr(d, "is_selected", True)]
    sel_apks = [a for a in (apks or []) if getattr(a, "is_selected", True)]
    total = sum(int(getattr(a, "file_size", 0) or 0) for a in sel_apks)
    if total <= 0 or not sel_devs:
        return []
    if free_space_fn is None:
        from .device_manager import DeviceManager
        manager = DeviceManager()
        free_space_fn = manager.get_free_space
    problems: list[str] = []
    for dev in sel_devs:
        try:
            free = free_space_fn(dev)
        except Exception as exc:  # noqa: BLE001 - 查不到不拦截
            log.debug("查 %s 剩余空间失败：%s", getattr(dev, "id", "?"), exc)
            continue
        if free is None:
            continue
        if total > free:
            name = getattr(dev, "display_name", "") or getattr(dev, "id", "")
            problems.append(
                f"空间不足：{name} 剩余 {format_size(free)}，"
                f"要装的 APK 共 {format_size(total)}，"
                f"还差 {format_size(total - free)}")
    return problems


def assess_precheck(devices, apks, settings=None,
                    free_space_fn=None) -> dict:
    """两项预检一起算：返回 {"warnings": [...], "blocks": [...]}。

    settings.precheck_mode == "block" 时问题进 blocks（调用方应拦截），
    否则进 warnings（只提示）。默认 "warn"。
    """
    mode = ""
    if settings is not None:
        mode = str(getattr(settings, "precheck_mode", "") or "").strip().lower()
    blocking = (mode == "block")
    warnings: list[str] = []
    blocks: list[str] = []
    for dev in (devices or []):
        if not getattr(dev, "is_selected", True):
            continue
        warn = check_battery(dev)
        if warn:
            (blocks if blocking else warnings).append(warn)
    for problem in check_space(devices, apks, free_space_fn=free_space_fn):
        (blocks if blocking else warnings).append(problem)
    return {"warnings": warnings, "blocks": blocks}
