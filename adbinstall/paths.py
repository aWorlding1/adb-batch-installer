# -*- coding: utf-8 -*-
"""打包后路径解析：源码 / PyInstaller / Nuitka 三种形态统一入口。

v6.1 打包收尾新增。之前只有一处用到了 __file__ 相对路径
（qt_app/theme.py 读 styles/*.qss），其余读写路径本来就走
%APPDATA% / ~/.config（设置、日志），打包后不用改。

三种形态下“程序在哪”的区别：

- 源码运行：__file__ 就是源码位置，相对路径直接可用。
- PyInstaller：sys.frozen 为真；只读资源在 sys._MEIPASS 里
  （onedir 是 _internal/，onefile 是解包临时目录）；可执行文件
  在 sys.executable。
- Nuitka：不设 sys.frozen，检测标志是全局的 __compiled__；
  standalone/onefile 下 --file-reference-choice=runtime（默认）
  会让 __file__ 按二进制所在位置推算，包内数据文件
  （--include-package-data 打进去的 .qss）就在二进制旁边；
  onefile 时 sys.executable 是解包后的临时子进程，真正用户双击
  的那个 exe 是 sys.argv[0]，所以找“安装目录”
  （platform-tools 占位目录）时 argv[0] 所在目录也要算上。

本模块只做“按候选顺序找”，找不到就返回最可能的那一个，
调用方自行处理缺失（theme.load_qss 缺失时返回空字符串，
不崩；locator 找不到 adb 时报人话，不静默回落）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 源码根目录：adbinstall/ 的上一级。
_SOURCE_ROOT = Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    """是否跑在打包后的二进制里（PyInstaller 或 Nuitka）。"""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def candidate_app_roots() -> list[Path]:
    """候选“应用根目录”，按优先级去重保序。

    顺序：PyInstaller 解包目录 → 可执行文件目录 →
    argv[0] 目录（Nuitka onefile 的真实 exe 位置）→
    源码根目录 → 当前工作目录。
    """
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    try:
        roots.append(Path(sys.executable).resolve().parent)
    except Exception:  # noqa: BLE001 - sys.executable 异常时跳过该候选
        pass
    try:
        argv0 = Path(sys.argv[0]).expanduser()
        if argv0.is_file():
            roots.append(argv0.resolve().parent)
    except Exception:  # noqa: BLE001 - argv[0] 异常时跳过该候选
        pass
    roots.append(_SOURCE_ROOT)
    roots.append(Path.cwd())
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        key = os.path.normcase(str(r))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def resource_path(*parts: str) -> Path:
    """找打包进来的只读资源（如 qt_app/styles/dark.qss）。

    按候选目录顺序找第一个真实存在的文件；一个都没找到时返回
    源码根目录下的同路径（调用方按缺失处理，不抛错）。
    """
    for root in candidate_app_roots():
        p = root.joinpath(*parts)
        if p.exists():
            return p
    return _SOURCE_ROOT.joinpath(*parts)


def app_root() -> Path:
    """找“应用安装目录”（放 platform-tools、用户放 adb.exe 的地方）。

    优先含 platform-tools 目录的候选；都没有时，打包态返回
    argv[0] / 可执行文件所在目录（真实安装位置，不是 onefile
    的解包临时目录），源码态返回源码根目录。
    """
    roots = candidate_app_roots()
    for root in roots:
        if (root / "platform-tools").is_dir():
            return root
    if is_frozen():
        for root in roots:
            if root != _SOURCE_ROOT and root != Path.cwd():
                return root
    return _SOURCE_ROOT
