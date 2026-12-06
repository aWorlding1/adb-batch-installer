"""M10：系统深浅主题检测（核心层，纯标准库，不 import Qt/Tk）。

- Windows：读注册表 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\
  Themes\\Personalize 下的 AppsUseLightTheme（1=浅色，0=深色）。
- Linux：读 gsettings（GNOME 深色偏好）/ freedesktop 外观门户（dbus）
  / 环境变量（GTK_THEME 等含 "dark"/"light" 的值），尽力而为。
- macOS：读 `defaults read -g AppleInterfaceStyle`（Dark=深色，无该键=浅色）。
- 任何一路读不到/读错都返回 None，不抛错；调用方回落 light。

Qt 调色板那一路在 qt_app/theme.py 里（有 QApplication 时才可读），
这里只做与 UI 无关的系统侧检测。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

LIGHT = "light"
DARK = "dark"
FOLLOW_SYSTEM = "follow_system"

VALID_MODES = (FOLLOW_SYSTEM, LIGHT, DARK)


def _from_windows_registry() -> str | None:
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        return None
    except Exception:  # noqa: BLE001 - 注册表读不到就当未知
        return None
    try:
        return LIGHT if int(value) == 1 else DARK
    except (TypeError, ValueError):
        return None


def _from_gsettings() -> str | None:
    """Linux：gsettings 读 GNOME 深色偏好（多数 Linux 桌面真正有效的路）。

    先读 org.gnome.desktop.interface color-scheme（'prefer-dark' 即深色），
    再读 gtk-theme（含 dark 即深色）；gsettings 不存在/读失败返回 None。
    """
    if shutil.which("gsettings") is None:
        return None
    for args in (["gsettings", "get", "org.gnome.desktop.interface",
                  "color-scheme"],
                 ["gsettings", "get", "org.gnome.desktop.interface",
                  "gtk-theme"]):
        try:
            res = subprocess.run(args, capture_output=True, text=True, timeout=5)
        except Exception:  # noqa: BLE001
            return None
        if res.returncode != 0:
            continue
        value = (res.stdout or "").strip().lower()
        if "dark" in value:
            return DARK
        if "light" in value:
            return LIGHT
    return None


def _from_dbus() -> str | None:
    """Linux：freedesktop 外观门户（xdg-desktop-portal）兜底。

    dbus-send 调 org.freedesktop.portal.Desktop 的 Read
    org.freedesktop.appearance color-scheme（0=无偏好/浅色，1=深色，
    2=浅色）。portal 不在/超时返回 None，绝不抛错。
    """
    if shutil.which("dbus-send") is None:
        return None
    try:
        res = subprocess.run(
            ["dbus-send", "--session", "--print-reply",
             "--dest=org.freedesktop.portal.Desktop",
             "/org/freedesktop/portal/desktop",
             "org.freedesktop.portal.Settings.Read",
             "string:org.freedesktop.appearance", "string:color-scheme"],
            capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001
        return None
    if res.returncode != 0:
        return None
    m = re.search(r"uint32\s+(\d+)", res.stdout or "")
    if not m:
        return None
    return DARK if m.group(1) == "1" else LIGHT


def _from_env() -> str | None:
    """Linux：GTK_THEME / QT_* 等环境变量里带 dark/light 字样的值。"""
    for name in ("GTK_THEME", "QT_QPA_PLATFORMTHEME", "XDG_CURRENT_DESKTOP"):
        value = (os.environ.get(name) or "").lower()
        if "dark" in value:
            return DARK
        if "light" in value:
            return LIGHT
    return None


def _from_macos_defaults() -> str | None:
    if shutil.which("defaults") is None:
        return None
    try:
        res = subprocess.run(
            ["defaults", "read", "-g", "AppleInterfaceStyle"],
            capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001 - 读不到就当未知
        return None
    if res.returncode != 0:
        # 无 AppleInterfaceStyle 键 = 浅色模式（macOS 的默认行为）
        return LIGHT
    return DARK if "dark" in res.stdout.lower() else LIGHT


def detect_system_theme() -> str | None:
    """返回 "light" / "dark"，读不到返回 None（调用方回落 light）。绝不抛错。"""
    try:
        if os.name == "nt":
            return _from_windows_registry()
        if os.name == "posix" and os.uname().sysname == "Darwin":
            return _from_macos_defaults()
        # v5 P2-20：Linux 先走 gsettings/dbus（多数桌面真正有效的路），
        # 再回落环境变量；三路都读不到才返回 None。
        for getter in (_from_gsettings, _from_dbus, _from_env):
            got = getter()
            if got is not None:
                return got
        return None
    except Exception:  # noqa: BLE001 - 检测本身绝不能炸掉调用方
        return None


def effective_theme(theme_mode: str, system: str | None = None) -> str:
    """按设置项算出实际生效的主题。

    - "follow_system"：读系统主题，读不到（None）回落 "light"；
      调用方可传 system 显式注入检测结果（测试用）。
    - "light"/"dark"：手动模式直接返回。
    - 非法值：回落 "light"（与 Settings.clamp 口径一致）。
    """
    mode = (theme_mode or "").strip().lower()
    if mode == FOLLOW_SYSTEM:
        detected = system if system is not None else detect_system_theme()
        return detected if detected in (LIGHT, DARK) else LIGHT
    if mode in (LIGHT, DARK):
        return mode
    return LIGHT
