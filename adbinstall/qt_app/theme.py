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
from ..paths import resource_path

LIGHT = "light"
DARK = "dark"


def _qss_path(name: str) -> str:
    # v6.1：打包后 __file__ 不一定指向真实文件（PyInstaller 的 PYZ、
    # Nuitka 编译后的模块），走 paths.resource_path 按
    # _MEIPASS → __file__ 相对 → exe 目录的顺序找 .qss；
    # 找不到时 load_qss 返回 ""（无样式，不崩），见下。
    return str(resource_path("adbinstall", "qt_app", "styles", f"{name}.qss"))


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
#
# P1-5 两路优先级（写死在这里，主窗口的 1 秒轮询定时器按这个顺序查）：
#   ① 核心系统检测（Windows 注册表 / macOS defaults / Linux 环境变量）
#      ——直接读操作系统，是“系统主题”的权威来源；
#   ② Qt 调色板——仅当核心检测读不到（返回 None）时才用。
# 调色板排后面是有原因的：QApplication 存在时调色板总能读到一个值
# （常为浅色），排前面会永远盖住注册表一路，运行中切系统主题应用就
# 跟不上（v4 的 bug）。反过来，核心检测在多数 Linux 桌面下读不到，
# 那时调色板是唯一可用的回落。
# ---------------------------------------------------------------------------
def detect_system_theme(app: QApplication | None = None) -> str | None:
    """系统主题检测：先试核心检测（注册表/defaults/环境变量），读不到
    再试 Qt 调色板。任何一路读不到都返回 None，不抛错；调用方回落 light。
    """
    try:
        detected = _core_detect()
    except Exception:  # noqa: BLE001 - 核心检测读不到就走调色板
        detected = None
    if detected in (LIGHT, DARK):
        return detected
    if app is not None:
        try:
            from PySide6.QtGui import QPalette
            window_color = app.palette().color(QPalette.Window)
            return DARK if window_color.lightness() < 128 else LIGHT
        except Exception:  # noqa: BLE001 - 调色板读不到就返回 None
            pass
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
