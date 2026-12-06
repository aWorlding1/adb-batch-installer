"""v4 M4：设备分组（纯核心逻辑，不 import Qt/Tk）。

存储结构（settings.json，与设备备注名 device_remarks 同处）：
- ``device_groups``：分组名列表，定义顺序即界面展示顺序。
- ``device_group_map``：设备 id -> 分组名列表（一台设备可进 0~n 个组）。

DeviceInfo.groups 是运行态字段：设备刷新后由 apply_groups_to_devices()
按 device_group_map 回填；改动后由 sync_groups_from_devices() / set_device_groups()
写回 settings.json。分组本身不删设备，删分组只脱组。

v5 P2-21：分组名大小写归一——比较一律按 casefold，只存首次出现的拼写，
“GroupA”与“groupa”是同一个组，不会并存两个；set_device_groups() 不再
自动新建未定义的分组（打错字即多一个分组的污染口子已堵上），未定义名
只记一条 warning 并丢弃——新建分组请先调 add_group()（UI 侧：分配弹窗
里输了新名要先建组再分配，见 Qt/Tk 接线说明）。
"""
from __future__ import annotations

from ..config import Settings
from ..logging_setup import get_logger
from ..models import DeviceInfo

log = get_logger(__name__)


def normalize_name(name: str) -> str:
    """分组名：去首尾空白；空串为非法名。"""
    return str(name or "").strip()


def _key(name: str) -> str:
    """分组名比较键：大小写归一（casefold），拼写以首次出现为准。"""
    return normalize_name(name).casefold()


def _clean(names) -> list[str]:
    """去空白、去重（大小写归一后去重，保留首次拼写）。"""
    out: list[str] = []
    seen: set[str] = set()
    for g in (names or []):
        g = normalize_name(g)
        if g and _key(g) not in seen:
            seen.add(_key(g))
            out.append(g)
    return out


def _canonical(defined: list[str], name: str) -> str | None:
    """把 name 映射到定义列表里的规范拼写；未定义返回 None。"""
    want = _key(name)
    for g in defined:
        if _key(g) == want:
            return g
    return None


def ensure_groups(settings: Settings, names) -> list[str]:
    """v6 P1-1 核心配合：对未定义的分组名先调 add_group 建组，
    返回规范化后的已定义名列表（定义里的拼写，去重保序）。

    供 Qt/Tk 两路的分组分配弹窗调用——弹窗里输了新分组名，先调本函数
    建组再调 set_device_groups 分配，新分组不再被静默丢弃。
    set_device_groups 本身仍保持 v5 定死的“不自动建组”语义，不改。
    空名/空白名跳过（不建组、不进返回列表）。
    """
    defined = list_groups(settings)
    out: list[str] = []
    for name in _clean(names):
        canon = _canonical(defined, name)
        if canon is None:
            if add_group(settings, name):
                defined = list_groups(settings)
                canon = _canonical(defined, name)
            else:
                continue
        if canon is not None and canon not in out:
            out.append(canon)
    return out


def list_groups(settings: Settings) -> list[str]:
    return list(getattr(settings, "device_groups", None) or [])


def get_device_groups(settings: Settings, device_id: str) -> list[str]:
    mapping = getattr(settings, "device_group_map", None) or {}
    defined = list_groups(settings)
    out: list[str] = []
    for g in _clean(mapping.get(device_id, [])):
        # 大小写归一：映射里的名字按定义里的规范拼写返回。
        canon = _canonical(defined, g)
        name = canon if canon is not None else g
        if name not in out:
            out.append(name)
    return out


def add_group(settings: Settings, name: str) -> bool:
    """新增分组。已存在（大小写归一后相同也算存在）或空名返回 False，不改任何数据。"""
    name = normalize_name(name)
    if not name:
        return False
    groups = list_groups(settings)
    if _canonical(groups, name) is not None:
        return False
    groups.append(name)
    settings.device_groups = groups
    return True


def rename_group(settings: Settings, old: str, new: str,
                 devices: list[DeviceInfo] | None = None) -> bool:
    """改名：定义列表与设备映射同步改名；在内存设备对象上也同步改名。

    不存在 / 新名为空 / 新名已被占用（大小写归一后相同也算占用）时
    返回 False，不改数据。
    """
    old, new = normalize_name(old), normalize_name(new)
    if not old or not new or _key(old) == _key(new):
        return False
    groups = list_groups(settings)
    canonical_old = _canonical(groups, old)
    if canonical_old is None or _canonical(groups, new) is not None:
        return False
    settings.device_groups = [new if _key(g) == _key(old) else g for g in groups]
    mapping = getattr(settings, "device_group_map", None) or {}
    settings.device_group_map = {
        dev_id: [new if _key(g) == _key(old) else g for g in _clean(gs)]
        for dev_id, gs in mapping.items()}
    for dev in (devices or []):
        if _key(old) in [_key(g) for g in (dev.groups or [])]:
            dev.groups = [new if _key(g) == _key(old) else g for g in dev.groups]
    return True


def delete_group(settings: Settings, name: str,
                 devices: list[DeviceInfo] | None = None) -> bool:
    """删分组：只脱组，不删设备。定义与映射同步清除，内存设备对象也同步脱组。"""
    name = normalize_name(name)
    if not name:
        return False
    groups = list_groups(settings)
    if _canonical(groups, name) is None:
        return False
    settings.device_groups = [g for g in groups if _key(g) != _key(name)]
    mapping = getattr(settings, "device_group_map", None) or {}
    new_map: dict[str, list[str]] = {}
    for dev_id, gs in mapping.items():
        keep = [g for g in _clean(gs) if _key(g) != _key(name)]
        if keep:
            new_map[dev_id] = keep
    settings.device_group_map = new_map
    for dev in (devices or []):
        if _key(name) in [_key(g) for g in (dev.groups or [])]:
            dev.groups = [g for g in dev.groups if _key(g) != _key(name)]
    return True


def set_device_groups(settings: Settings, device_id: str, groups,
                      devices: list[DeviceInfo] | None = None) -> list[str]:
    """设置某台设备的分组（只接受已定义的分组名）。

    v5 P2-21：未定义的分组名不再自动新建——记一条 warning 后丢弃，
    返回实际设上的分组（规范拼写）。新建分组请先调 add_group()。
    大小写归一：传入名与定义名仅大小写不同时，按定义里的拼写归一。
    """
    defined = list_groups(settings)
    clean: list[str] = []
    for g in _clean(groups):
        canon = _canonical(defined, g)
        if canon is None:
            log.warning("分组 %r 未定义，不自动建组，已忽略该分组的分配"
                        "（请先在分组管理里新建分组）：设备 %s", g, device_id)
            continue
        if canon not in clean:
            clean.append(canon)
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
    """分组内当前全部设备（按传入列表顺序；大小写归一后匹配）。"""
    name = normalize_name(name)
    if not name:
        return []
    return [d for d in devices
            if _key(name) in [_key(g) for g in (d.groups or [])]]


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
