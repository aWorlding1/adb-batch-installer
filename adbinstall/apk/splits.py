"""分包格式检测（M8）：.apks / .xapk / .apkm 容器 + zip 内多 split APK。

检测规则（满足任一即分包）：
1. 扩展名是 .apks / .xapk / .apkm（容器格式，须走 bundletool 装）；
2. zip 内含 2 个或以上 *.apk 条目；
3. zip 内含 split_config.*.apk 条目。

纯核心逻辑，不 import Qt/Tk；只读 zip 目录，不解压。
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger(__name__)

SPLIT_EXTENSIONS = (".apks", ".xapk", ".apkm")
# 允许添加的扩展名（含普通 APK）：Qt/Tk 的添加文件过滤共用
APK_ADD_EXTENSIONS = (".apk", ".apks", ".xapk", ".apkm")


@dataclass
class SplitInfo:
    is_split: bool = False
    kind: str | None = None       # "apks" / "xapk" / "apkm" / "zip-splits"
    split_apks: list[str] = field(default_factory=list)  # 容器内全部 *.apk 条目
    base_apk: str | None = None   # 用于读包名/版本的内层 APK 条目名
    reason: str = ""              # 判定依据（展示用）


def _apk_entries(names: list[str]) -> list[str]:
    return sorted(n for n in names
                  if n.lower().endswith(".apk") and not n.endswith("/"))


def _pick_base(apk_entries: list[str]) -> str | None:
    if not apk_entries:
        return None
    for cand in ("base.apk", "base-master.apk"):
        if cand in apk_entries:
            return cand
    return apk_entries[0]


def detect_split(path: str | Path, zf: zipfile.ZipFile | None = None) -> SplitInfo:
    """检测一个文件是不是分包。zf 可传入已打开的 ZipFile（避免重复打开）。"""
    p = Path(path)
    ext = p.suffix.lower()
    close_after = False
    try:
        if zf is None:
            zf = zipfile.ZipFile(p)
            close_after = True
        names = zf.namelist()
    except (zipfile.BadZipFile, OSError) as exc:
        log.debug("分包检测：%s 不是 zip：%s", p.name, exc)
        return SplitInfo()
    finally:
        if close_after and zf is not None:
            try:
                zf.close()
            except Exception:  # noqa: BLE001
                pass
    entries = _apk_entries(names)
    has_split_config = any(
        Path(n).name.lower().startswith("split_config.") for n in entries)
    if ext in SPLIT_EXTENSIONS:
        kind = ext[1:]
        reason = (f"扩展名 {ext} 是分包容器"
                  + (f"，内含 {len(entries)} 个 APK" if entries else ""))
        return SplitInfo(is_split=True, kind=kind, split_apks=entries,
                         base_apk=_pick_base(entries), reason=reason)
    if has_split_config or len(entries) >= 2:
        reason = (f"zip 内含 {len(entries)} 个 APK 条目"
                  + ("（含 split_config.*.apk）" if has_split_config else ""))
        return SplitInfo(is_split=True, kind="zip-splits", split_apks=entries,
                         base_apk=_pick_base(entries), reason=reason)
    return SplitInfo()


def read_base_apk_bytes(path: str | Path, info: SplitInfo) -> bytes | None:
    """读出分包内容器里 base APK 的原始字节（供解析包名/版本/签名）。"""
    if not info.base_apk:
        return None
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.read(info.base_apk)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        log.debug("读分包内层 APK %s 失败：%s", info.base_apk, exc)
        return None
