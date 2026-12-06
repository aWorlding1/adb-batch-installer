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
    corrupt: bool = False         # v5 P2-25：分包容器损坏（扩展名是分包但 zip 打不开）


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
    # v5 P2-25：扩展名已是分包容器、但 zip 打不开时，绝不能当成普通 APK
    # 走解析失败——直接识别为“分包容器损坏”，给可操作的提示。
    if ext in SPLIT_EXTENSIONS:
        try:
            probe = zf if zf is not None else zipfile.ZipFile(p)
            try:
                probe.namelist()
            finally:
                if zf is None:
                    probe.close()
        except (zipfile.BadZipFile, OSError) as exc:
            log.debug("分包检测：%s 是 %s 但 zip 已损坏：%s", p.name, ext, exc)
            return SplitInfo(is_split=True, kind=ext[1:], corrupt=True,
                             reason=f"分包容器损坏：{ext} 文件不是有效的 zip，"
                                    "打不开（文件可能没传完或已损坏），"
                                    "请重新下载/重新导出后再试")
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


def extract_split_apks(path: str | Path, dest_dir: str | Path,
                       info: SplitInfo | None = None) -> list[Path]:
    """v5 P1-1：把 .xapk/.apkm（或 zip-splits）容器里的 APK 全解出来。

    base APK 排第一位，其余按条目名排序；解包失败抛 ValueError（人话原因，
    调用方直接当任务失败消息）。dest_dir 由调用方建临时目录并负责清理。
    """
    p = Path(path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    if info is None:
        info = detect_split(p)
    if info.corrupt:
        raise ValueError(info.reason or f"分包容器损坏：{p.name} 打不开")
    if not info.is_split or not info.split_apks:
        raise ValueError(f"{p.name} 不是分包容器，内含 0 个 APK，无法解包安装")
    try:
        with zipfile.ZipFile(p) as zf:
            out: list[Path] = []
            ordered = ([info.base_apk] if info.base_apk else []) + [
                n for n in info.split_apks if n != info.base_apk]
            for entry in ordered:
                if not entry:
                    continue
                # 只取条目文件名，绝不按容器内路径写盘（防 Zip Slip）。
                target = dest / Path(entry).name
                target.write_bytes(zf.read(entry))
                out.append(target)
            return out
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise ValueError(f"分包容器损坏：解包 {p.name} 失败（{exc}），"
                         "请重新下载/重新导出后再试") from exc
