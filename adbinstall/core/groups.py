"""v4 M4：设备分组（纯核心逻辑，不 import Qt/Tk）。

存储结构（settings.json，与设备备注名 device_remarks 同处）：
- ``device_groups``：分组名列表，定义顺序即界面展示顺序。
- ``device_group_map``：设备 id -> 分组名列表（一台设备可进 0~n 个组）。

DeviceInfo.groups 是运行态字段：设备刷新后由 apply_groups_to_devices()
按 device_group_map 回填；改动后由 sync_groups_from_devices() / set_device_groups()
写回 settings.json。分组本身不删设备，删分组只脱组。
"""
from __future__ import annotations

from ..config import Settings
from ..models import DeviceInfo


def normalize_name(name: str) -> str:
    """分组名：去首尾空白；空串为非法名。"""
    return str(name or "").strip()


def _clean(names) -> list[str]:
    out: list[str] = []
    for g in (names or []):
        g = normalize_name(g)
        if g and g not in out:
            out.append(g)
    return out


def list_groups(settings: Settings) -> list[str]:
    return list(getattr(settings, "device_groups", None) or [])


def get_device_groups(settings: Settings, device_id: str) -> list[str]:
    mapping = getattr(settings, "device_group_map", None) or {}
    return _clean(mapping.get(device_id, []))


def add_group(settings: Settings, name: str) -> bool:
    """新增分组。已存在或空名返回 False，不改任何数据。"""
    name = normalize_name(name)
    if not name:
        return False
    groups = list_groups(settings)
    if name in groups:
        return False
    groups.append(name)
    settings.device_groups = groups
    return True


def rename_group(settings: Settings, old: str, new: str,
                 devices: list[DeviceInfo] | None = None) -> bool:
    """改名：定义列表与设备映射同步改名；在内存设备对象上也同步改名。

    不存在 / 新名为空 / 新名已被占用时返回 False，不改数据。
    """
    old, new = normalize_name(old), normalize_name(new)
    if not old or not new or old == new:
        return False
    groups = list_groups(settings)
    if old not in groups or new in groups:
        return False
    settings.device_groups = [new if g == old else g for g in groups]
    mapping = getattr(settings, "device_group_map", None) or {}
    settings.device_group_map = {
        dev_id: [new if g == old else g for g in _clean(gs)]
        for dev_id, gs in mapping.items()}
    for dev in (devices or []):
        if old in (dev.groups or []):
            dev.groups = [new if g == old else g for g in dev.groups]
    return True


def delete_group(settings: Settings, name: str,
                 devices: list[DeviceInfo] | None = None) -> bool:
    """删分组：只脱组，不删设备。定义与映射同步清除，内存设备对象也同步脱组。"""
    name = normalize_name(name)
    if not name:
        return False
    groups = list_groups(settings)
    if name not in groups:
        return False
    settings.device_groups = [g for g in groups if g != name]
    mapping = getattr(settings, "device_group_map", None) or {}
    new_map: dict[str, list[str]] = {}
    for dev_id, gs in mapping.items():
        keep = [g for g in _clean(gs) if g != name]
        if keep:
            new_map[dev_id] = keep
    settings.device_group_map = new_map
    for dev in (devices or []):
        if name in (dev.groups or []):
            dev.groups = [g for g in dev.groups if g != name]
    return True


def set_device_groups(settings: Settings, device_id: str, groups,
                      devices: list[DeviceInfo] | None = None) -> list[str]:
    """设置某台设备的分组。未定义的分组名自动新建（加入定义列表），
    这样界面“把设备放进新分组”一步即可完成，不用先建组再分配。"""
    clean = _clean(groups)
    defined = list_groups(settings)
    for g in clean:
        if g not in defined:
            defined.append(g)
    settings.device_groups = defined
    mapping = dict(getattr(settings, "device_group_map", None) or {})
    if clean:
        mapping[device_id] = clean
    else:
        mapping.pop(device_id, None)
    settings.device_group_map = mapping
    for dev in (devices or []):
        if dev.id == device_id:
            dev.groups = list(clean)
    return clean


def devices_in_group(devices: list[DeviceInfo], name: str) -> list[DeviceInfo]:
    """分组内当前全部设备（按传入列表顺序）。"""
    name = normalize_name(name)
    if not name:
        return []
    return [d for d in devices if name in (d.groups or [])]


def apply_groups_to_devices(settings: Settings,
                            devices: list[DeviceInfo]) -> list[DeviceInfo]:
    """按 device_group_map 回填 DeviceInfo.groups（设备刷新后调用，
    与备注名 device_remarks 的回填方式一致）。"""
    for dev in devices:
        dev.groups = get_device_groups(settings, dev.id)
    return devices


def sync_groups_from_devices(settings: Settings,
                             devices: list[DeviceInfo]) -> None:
    """把内存里各设备的 groups 写回 device_group_map（只动这些设备
    的映射条目，其他设备的映射不动）；映射里出现的分组自动补进定义。"""
    mapping = dict(getattr(settings, "device_group_map", None) or {})
    defined = list_groups(settings)
    for dev in devices:
        clean = _clean(dev.groups)
        for g in clean:
            if g not in defined:
                defined.append(g)
        if clean:
            mapping[dev.id] = clean
        else:
            mapping.pop(dev.id, None)
    settings.device_groups = defined
    settings.device_group_map = mapping
