"""深浅主题：两套 QSS，一次 setStyleSheet 切换（架构 §10.3 / UX M14）。

- 不递归改控件颜色（审计 §5 的反模式）。
- 切换不重建表格、不丢勾选、不重置滚动位置：setStyleSheet 只换样式。
- FTP 模式用琥珀色：主窗口设动态属性 ftpMode="true"，QSS 用
  QMainWindow[ftpMode="true"] 选择器覆盖主按钮/进度条 accent。
"""
from __future__ import annotations

import os
from PySide6.QtWidgets import QApplication, QWidget

from ..core.system_theme import (
    DARK, FOLLOW_SYSTEM, LIGHT, detect_system_theme as _core_detect,
    effective_theme as _core_effective,
)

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


# ---------------------------------------------------------------------------
# M10：跟随系统主题（核心检测在 core/system_theme.py，这里只补 Qt 调色板一路）
# ---------------------------------------------------------------------------
def detect_system_theme(app: QApplication | None = None) -> str | None:
    """系统主题检测：先试 Qt 调色板（有 QApplication 时），再试核心检测
    （Windows 注册表 / 环境变量 / macOS defaults）。

    任何一路读不到都返回 None，不抛错；调用方（effective_theme）回落 light。
    """
    if app is not None:
        try:
            from PySide6.QtGui import QPalette
            window_color = app.palette().color(QPalette.Window)
            return DARK if window_color.lightness() < 128 else LIGHT
        except Exception:  # noqa: BLE001 - 调色板读不到就走核心检测
            pass
    try:
        return _core_detect()
    except Exception:  # noqa: BLE001 - 检测绝不炸掉调用方
        return None


def effective_theme(theme_mode: str, app: QApplication | None = None) -> str:
    """按设置项算出实际生效的主题（M10）。

    - "follow_system"：Qt 调色板/系统检测读不到时回落 "light"；
    - "light"/"dark"：手动模式直接返回；非法值回落 "light"。
    """
    mode = (theme_mode or "").strip().lower()
    if mode == FOLLOW_SYSTEM:
        detected = detect_system_theme(app)
        return detected if detected in (LIGHT, DARK) else LIGHT
    if mode in (LIGHT, DARK):
        return mode
    return LIGHT
