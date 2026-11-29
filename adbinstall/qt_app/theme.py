"""深浅主题：两套 QSS，一次 setStyleSheet 切换（架构 §10.3 / UX M14）。

- 不递归改控件颜色（审计 §5 的反模式）。
- 切换不重建表格、不丢勾选、不重置滚动位置：setStyleSheet 只换样式。
- FTP 模式用琥珀色：主窗口设动态属性 ftpMode="true"，QSS 用
  QMainWindow[ftpMode="true"] 选择器覆盖主按钮/进度条 accent。
"""
from __future__ import annotations

import os
from PySide6.QtWidgets import QApplication, QWidget

LIGHT = "light"
DARK = "dark"


def _qss_path(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "styles", f"{name}.qss")


def load_qss(name: str) -> str:
    try:
        with open(_qss_path(name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def apply_theme(app: QApplication, name: str, main_window: QWidget | None = None) -> str:
    """一次 setStyleSheet 切换；返回实际生效的主题名。"""
    qss = load_qss(name)
    app.setStyleSheet(qss)
    if main_window is not None:
        # 触发动态属性选择器重算（不重建任何控件）
        main_window.style().unpolish(main_window)
        main_window.style().polish(main_window)
        main_window.update()
    return name


def set_ftp_mode(main_window: QWidget, ftp: bool) -> None:
    """切换 FTP 琥珀色：只改一个动态属性 + repolish。"""
    main_window.setProperty("ftpMode", "true" if ftp else "false")
    main_window.style().unpolish(main_window)
    main_window.style().polish(main_window)
    main_window.update()
