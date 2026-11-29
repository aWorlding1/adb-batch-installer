# -*- coding: utf-8 -*-
"""启动分发：``python -m adbinstall``。

两阶段（照搬 winftpx-v2 的做法）：
- (a) import PySide6：失败 = “PySide6 未安装”，打印提示后自动降级 Tk。
- (b) PySide6 能 import 但 Qt 界面本身起不来（Qt 界面未就绪、显示问题等），
  也是运行时失败，同样降级 Tk；两种都失败才给可读报错并退出码 1。

注意：本文件只做分发。核心层（adb/apk/ftp）已全部落地；Tk 界面启动时
会先探核心，缺任何模块即弹框说明并退出，不静默降级。
"""
from __future__ import annotations

import sys


def _run_tk() -> int:
    """Tk 降级版。返回 1 表示失败；打印到 stderr，不弹 messagebox
    （Tk 本身失败时可能根本没有可用的 root 窗口）。"""
    try:
        from .tk_app.main_window import run_tk
    except ImportError as exc:
        print(f"Tk 界面也无法启动（{exc}）。", file=sys.stderr)
        return 1
    return run_tk()


def main(argv=None) -> int:
    # --- 阶段 (a)：PySide6 是否存在 --------------------------------------
    try:
        from PySide6.QtWidgets import QApplication  # noqa: F401
        from .qt_app.main_window import MainWindow  # noqa: F401
    except ImportError as exc:
        print("未安装 PySide6，正在用 Tk 模式运行，界面较简单"
              "（pip install PySide6 可获得完整版）。", flush=True)
        print(f"（原因：{exc}）", flush=True)
        return _run_tk()

    # --- 阶段 (b)：Qt 界面能否构造 -----------------------------------------
    try:
        app = QApplication(sys.argv if argv is None else argv)
        window = MainWindow()
        window.show()
    except Exception as exc:  # noqa: BLE001 - Qt 失败即降级 Tk
        print(f"Qt 界面启动失败（{exc}），正在用 Tk 模式运行，界面较简单"
              "（pip install PySide6 可获得完整版）。", flush=True)
        return _run_tk()

    try:
        return app.exec()
    except Exception as exc:  # noqa: BLE001
        print(f"Qt 主循环异常退出（{exc}），正在用 Tk 模式运行。", flush=True)
        return _run_tk()


if __name__ == "__main__":
    raise SystemExit(main())
