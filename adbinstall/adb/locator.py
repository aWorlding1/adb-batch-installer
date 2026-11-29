"""adb 定位：设置指定 > ZIP 自带 platform-tools > PATH > 常见 SDK 路径。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..errors import AdbNotFound

_COMMON_PATHS = [
    r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe",
    r"%ProgramFiles%\Android\platform-tools\adb.exe",
    r"%ProgramFiles(x86)%\Android\platform-tools\adb.exe",
    r"C:\Program Files\Android\platform-tools\adb.exe",
    r"C:\Program Files (x86)\Android\platform-tools\adb.exe",
]


def _exe_name() -> str:
    return "adb.exe" if os.name == "nt" else "adb"


def find_adb(settings_path: str | None = None,
             app_root: Path | None = None) -> str:
    """按优先级找 adb。settings_path 指定但不存在时报错，不静默回落。"""
    if settings_path:
        p = Path(os.path.expandvars(settings_path))
        if p.is_file():
            return str(p)
        raise AdbNotFound(f"设置里指定的 adb 不存在：{settings_path}")
    root = Path(app_root) if app_root else Path.cwd()
    bundled = root / "platform-tools" / _exe_name()
    if bundled.is_file():
        return str(bundled)
    which = shutil.which("adb")
    if which:
        return which
    for cand in _COMMON_PATHS:
        p = Path(os.path.expandvars(cand))
        if p.is_file():
            return str(p)
    # Linux/macOS 常见位置
    for cand in ("/usr/local/bin/adb", "/opt/android-sdk/platform-tools/adb",
                 str(Path.home() / "Android" / "Sdk" / "platform-tools" / "adb")):
        if Path(cand).is_file():
            return cand
    raise AdbNotFound(
        "未找到 adb.exe。请安装 Android platform-tools，或在设置里指定 adb 路径")
