# -*- coding: utf-8 -*-
"""双击 / 命令行启动入口。

    python run.py                  # 打开图形界面（与 v3 一致）
    python run.py --help           # 查看全部命令行参数
    python run.py --list-presets   # 列出现有预设并退出
    python run.py --preset <名> --headless [--log <文件>]
                                   # v4 M5 静默模式：不打开界面直接跑预设

优先 PySide6，缺失时自动降级 Tk，无需任何参数。
命令行解析与静默模式实现在 adbinstall/__main__.py（build_parser /
run_headless），本文件只做转发。
"""
import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from adbinstall.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
