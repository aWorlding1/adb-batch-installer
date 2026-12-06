#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""版本号单一来源收口（v5 M1）。

用法：
    python scripts/bump_version.py 5.1.0      # 改一处，全改
    python scripts/bump_version.py --check    # 只校验三处一致，不改

三处位置（必须一致）：
    1. adbinstall/__init__.py 的 __version__
    2. assets/version_info.txt 的 FileVersion / ProductVersion
       与 filevers / prodvers 元组
    3. adb_installer.spec 头注释里的「版本：X.Y.Z」标记行

改版时只改这里传入的新版本号，不要手工逐个文件改。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_PY = ROOT / "adbinstall" / "__init__.py"
VERSION_INFO = ROOT / "assets" / "version_info.txt"
SPEC = ROOT / "adb_installer.spec"

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def read_init_version() -> str:
    m = re.search(r'__version__\s*=\s*"([^"]+)"', INIT_PY.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit(f"在 {INIT_PY} 里找不到 __version__")
    return m.group(1)


def read_version_info_version() -> str:
    text = VERSION_INFO.read_text(encoding="utf-8")
    filevers = re.search(r"filevers=\((\d+),\s*(\d+),\s*(\d+),\s*0\)", text)
    prodvers = re.search(r"prodvers=\((\d+),\s*(\d+),\s*(\d+),\s*0\)", text)
    file_str = re.search(r"StringStruct\(u'FileVersion',\s*u'([^']+)'\)", text)
    prod_str = re.search(r"StringStruct\(u'ProductVersion',\s*u'([^']+)'\)", text)
    versions = set()
    for m in (filevers, prodvers):
        if m:
            versions.add(".".join(m.groups()))
    for m in (file_str, prod_str):
        if m:
            versions.add(m.group(1))
    if len(versions) != 1:
        raise SystemExit(f"{VERSION_INFO} 内版本号不一致或找不到：{sorted(versions)}")
    return versions.pop()


def read_spec_version() -> str:
    m = re.search(r"^# 版本：(\d+\.\d+\.\d+)", SPEC.read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit(f"在 {SPEC} 头注释里找不到「# 版本：X.Y.Z」标记行")
    return m.group(1)


def check() -> str:
    v_init = read_init_version()
    v_info = read_version_info_version()
    v_spec = read_spec_version()
    if not (v_init == v_info == v_spec):
        raise SystemExit(
            "版本号不一致："
            f"__init__.py={v_init}，version_info.txt={v_info}，spec={v_spec}"
        )
    print(f"版本号一致：{v_init}（三处：__init__.py / version_info.txt / spec）")
    return v_init


def bump(new_version: str) -> None:
    if not VERSION_RE.match(new_version):
        raise SystemExit(f"版本号格式不对：{new_version}（应为 X.Y.Z）")
    major, minor, patch = new_version.split(".")

    text = INIT_PY.read_text(encoding="utf-8")
    text = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new_version}"', text)
    INIT_PY.write_text(text, encoding="utf-8")

    text = VERSION_INFO.read_text(encoding="utf-8")
    text = re.sub(r"filevers=\(\d+,\s*\d+,\s*\d+,\s*0\)",
                  f"filevers=({major}, {minor}, {patch}, 0)", text)
    text = re.sub(r"prodvers=\(\d+,\s*\d+,\s*\d+,\s*0\)",
                  f"prodvers=({major}, {minor}, {patch}, 0)", text)
    text = re.sub(r"StringStruct\(u'FileVersion',\s*u'[^']+'\)",
                  f"StringStruct(u'FileVersion', u'{new_version}')", text)
    text = re.sub(r"StringStruct\(u'ProductVersion',\s*u'[^']+'\)",
                  f"StringStruct(u'ProductVersion', u'{new_version}')", text)
    VERSION_INFO.write_text(text, encoding="utf-8")

    text = SPEC.read_text(encoding="utf-8")
    text = re.sub(r"^# 版本：\d+\.\d+\.\d+", f"# 版本：{new_version}", text, flags=re.M)
    SPEC.write_text(text, encoding="utf-8")

    print(f"已把版本号改为 {new_version}（三处）")
    check()


def main(argv) -> int:
    if len(argv) == 2 and argv[1] == "--check":
        check()
        return 0
    if len(argv) == 2:
        bump(argv[1])
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
