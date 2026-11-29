"""ADB 批量安装工具 v2 — PySide6 界面（qt_app）。

核心（adbinstall.models / .core / .apk / .ftp / .config）由另一路并行实现；
本包只通过 core_adapter.py 与核心对接。核心 import 失败即大声失败
（启动弹框说明缺哪个模块并退出），不再静默兜底。
"""
from .main_window import MainWindow, main

__all__ = ["MainWindow", "main"]
