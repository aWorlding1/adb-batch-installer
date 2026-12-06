"""v6 M5：APK 组——把常用的几个 APK 存成一组（如“门店标配 6 件套”），
添加时一键加一组。

存储文件 apk_groups.json，放在 presets.json 同目录（默认
~/.config/AdbBatchInstaller/apk_groups.json），复用预设的损坏隔离写法
（损坏时隔离为 apk_groups.corrupt.<时间戳>.json，其余组可用）。

文件格式（version 1）：
{"version": 1, "groups": {"组名": {"apks": [
    {"path": "/.../a.apk", "package": "com.example.a"}, ...]}}}

组内 APK 按包名匹配：resolve_group_files 先看存的路径还在不在，
不在了就在 search_dirs 里按包名找——文件换了文件夹也能找到；
挪走了（哪都找不到）标 found: False，不静默跳过（由调用方标红展示）。
只存元数据（路径 + 包名），不存文件内容、不存密码。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger(__name__)

STORE_VERSION = 1
DEFAULT_FILENAME = "apk_groups.json"


def _corrupt_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_" + "%04x" % (time.time_ns() % 0xFFFF)


def _default_path() -> Path:
    from ..config import default_settings_dir
    return default_settings_dir() / DEFAULT_FILENAME


def _resolve_path(store_path) -> Path:
    return Path(store_path) if store_path else _default_path()


def _load(store_path) -> dict:
    """读存储文件：不存在返回空；损坏时隔离并返回空（其余组可用）。"""
    path = _resolve_path(store_path)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("apk_groups.json 顶层不是对象")
        groups = raw.get("groups", {})
        if not isinstance(groups, dict):
            raise ValueError("apk_groups.json groups 不是对象")
    except Exception as exc:  # noqa: BLE001
        stamp = _corrupt_stamp()
        corrupt = path.with_name(f"apk_groups.corrupt.{stamp}.json")
        try:
            path.replace(corrupt)
        except OSError:
            pass
        log.warning("apk_groups.json 损坏（%s），已隔离并恢复空分组", exc)
        return {}
    out: dict[str, list[dict]] = {}
    for name, data in groups.items():
        if not isinstance(name, str) or not name.strip():
            continue
        apks = []
        entries = data.get("apks", []) if isinstance(data, dict) else []
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("path"):
                apks.append({"path": str(entry["path"]),
                             "package": entry.get("package") or None})
            elif isinstance(entry, str) and entry:
                apks.append({"path": entry, "package": None})
        out[name] = apks
    return out


def _save(store_path, groups: dict) -> Path:
    path = _resolve_path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": STORE_VERSION,
               "groups": {name: {"apks": apks}
                          for name, apks in groups.items()}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def _package_of(apk_path: str) -> str | None:
    """解析 APK 包名；解析失败返回 None（不拦建组，resolve 时按路径匹配）。"""
    try:
        from ..apk.parser import parse_apk
        info = parse_apk(apk_path)
        return info.package_name or None
    except Exception:  # noqa: BLE001 - 解析失败不拦建组
        return None


def list_groups(store_path=None) -> list[dict]:
    """全部 APK 组：[{"name": str, "apks": [{"path", "package"}]}]（按组名排序）。"""
    groups = _load(store_path)
    return [{"name": name, "apks": [dict(a) for a in apks]}
            for name, apks in sorted(groups.items())]


def create_group(store_path, name: str) -> bool:
    """新建空组。已存在或空名返回 False，不改数据。"""
    name = str(name or "").strip()
    if not name:
        return False
    groups = _load(store_path)
    if name in groups:
        return False
    groups[name] = []
    _save(store_path, groups)
    return True


def delete_group(store_path, name: str) -> bool:
    """删组（只删分组记录，不删 APK 文件）。不存在返回 False。"""
    name = str(name or "").strip()
    groups = _load(store_path)
    if name not in groups:
        return False
    del groups[name]
    _save(store_path, groups)
    return True


def rename_group(store_path, old: str, new: str) -> bool:
    """改组名。旧组不存在/新名为空/新名已被占用时返回 False，不改数据。"""
    old = str(old or "").strip()
    new = str(new or "").strip()
    if not old or not new or old == new:
        return False
    groups = _load(store_path)
    if old not in groups or new in groups:
        return False
    groups[new] = groups.pop(old)
    _save(store_path, groups)
    return True


def add_apk_to_group(store_path, group: str, apk_path: str) -> bool:
    """往组里加一个 APK（按路径去重；组不存在时自动建组）。

    包名在加入时解析一次存下来，供之后按包名匹配用；解析失败
    （文件不存在/解析不出包名）时 package 存 None，resolve 时只按路径找。
    路径已在组里时返回 False（不重复加）。
    """
    group = str(group or "").strip()
    apk_path = str(apk_path or "").strip()
    if not group or not apk_path:
        return False
    groups = _load(store_path)
    entries = groups.setdefault(group, [])
    if any(e.get("path") == apk_path for e in entries):
        return False
    entries.append({"path": apk_path, "package": _package_of(apk_path)})
    _save(store_path, groups)
    return True


def remove_apk_from_group(store_path, group: str, apk_path: str) -> bool:
    """从组里移除一个 APK（按路径匹配）。组/路径不存在返回 False。"""
    group = str(group or "").strip()
    apk_path = str(apk_path or "").strip()
    groups = _load(store_path)
    entries = groups.get(group)
    if entries is None:
        return False
    kept = [e for e in entries if e.get("path") != apk_path]
    if len(kept) == len(entries):
        return False
    groups[group] = kept
    _save(store_path, groups)
    return True


def _find_by_package(package: str, search_dirs) -> str | None:
    """在 search_dirs 里按包名找 APK 文件（递归扫 *.apk）。

    每个候选文件只解析包名（parse_apk），命中第一个即返回；解析失败
    的候选跳过。search_dirs 为空或包名为空时返回 None。
    """
    if not package:
        return None
    try:
        from ..apk.parser import parse_apk
    except Exception:  # noqa: BLE001
        return None
    for base in (search_dirs or []):
        try:
            root = Path(base)
            if not root.is_dir():
                continue
            candidates = sorted(root.rglob("*.apk"))
        except Exception:  # noqa: BLE001 - 该目录扫不到就换下一个
            continue
        for cand in candidates:
            try:
                if parse_apk(str(cand)).package_name == package:
                    return str(cand)
            except Exception:  # noqa: BLE001 - 解析失败的候选跳过
                continue
    return None


def resolve_group_files(store_path, group: str, search_dirs) -> list[dict]:
    """解析组内 APK 到实际文件：[{"path", "package", "found"}]。

    优先用组内存的路径（还在就直接用）；路径不在了按包名在 search_dirs
    里找（文件换文件夹也能找到，返回新路径）；哪都找不到标 found: False
    （返回存的老路径），不静默跳过。组不存在返回 []。
    """
    group = str(group or "").strip()
    groups = _load(store_path)
    entries = groups.get(group)
    if entries is None:
        return []
    out: list[dict] = []
    for entry in entries:
        path = entry.get("path") or ""
        package = entry.get("package")
        if path and Path(path).is_file():
            out.append({"path": path, "package": package, "found": True})
            continue
        found = _find_by_package(package, search_dirs) if package else None
        if found:
            out.append({"path": found, "package": package, "found": True})
        else:
            out.append({"path": path, "package": package, "found": False})
    return out
