# -*- coding: utf-8 -*-
"""PyInstaller 打包配置（v4）。

架构 §10.4 约定：
- --onedir（文件夹版）优先：启动快、不解压、杀毒误报少、出问题能看 logs/。
  --onefile 不做默认（每次启动解压 100MB+ 的 Qt 运行库，启动慢且易被误报）。
- 不捆绑 adb：ZIP 里只留 platform-tools/ 空目录占位 + README 说明
  “把 adb.exe 放这里即可”；locator.py 第 2 顺位就是它。
  如需“一键即用”变体，打包时再出 _with-adb 版。
- 打包机用 Python 3.11 或 3.12（与开发机一致）；不要用 3.13 打包
  （PySide6 6.6 在新版 Python 上的兼容性未经验证）。

版本状态（2026-11-29）：
- Linux 打包已在本机实际跑通（PyInstaller + PySide6 6.12，见 README
  “打包”一节），产物 dist/adb-installer/ 可用 offscreen 启动验证。
- Windows 打包尚未在 Windows 打包机 / 干净 Windows 上实测过：
  本 spec 里的 icon / version-file 只在 Windows 下生效，Linux 打包时
  PyInstaller 会忽略它们（本 spec 已做条件判断，不报错）；在 Windows
  打包机上跑通并在干净 Windows 上双击验证之前，不要当成已验证。

用法（Windows 打包机上）：
    pip install pyinstaller PySide6
    pyinstaller adb_installer.spec
    mkdir dist\\adb-installer\\platform-tools   :: 空目录占位，PyInstaller 不收空目录
产物在 dist/adb-installer/；根目录再放启动说明，不要让用户自己进
_internal 找 exe。首次运行被 Windows Defender 拦截时点
“更多信息 → 仍要运行”（无代码签名时）。

Linux 打包（本机已验证）：
    ~/workspace/.venv-v4/bin/pyinstaller adb_installer.spec
    mkdir -p dist/adb-installer/platform-tools
    cp README.md dist/adb-installer/README.md
（README 要手工拷到产物根目录：PyInstaller 6 的 onedir 会把 datas 收进
_internal/，用户解压后第一眼看不到；platform-tools 空目录同理手工建。）"""
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

_HERE = Path(SPECPATH)  # noqa: F821 - PyInstaller 注入
_APP_NAME = "adb-installer"
_IS_WINDOWS = sys.platform == "win32"

# spec 执行时 pyinstaller 进程的 sys.path 不含本目录，collect_submodules
# 在隔离子进程里 import adbinstall 会失败并静默返回 []（2026-11-29 实测：
# 不加这一行时 hiddenimports 为空，产物缺 core.device_manager 等模块，
# 启动时才报“核心模块缺失”）。先把本目录插进 sys.path 再收集。
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# --- 图标与版本信息（只在 Windows 下生效）-------------------------------
# icon：EXE 图标只在 Windows（.exe）上用；Linux 产物是 ELF 可执行文件，
# PyInstaller 会忽略 icon 参数，这里显式置 None，避免误以为 Linux 产物
# 也有图标。version-file 同理：Linux 下 PyInstaller 忽略 version 参数。
_ICON_FILE = _HERE / "assets" / "app.ico"
_ICON = str(_ICON_FILE) if (_IS_WINDOWS and _ICON_FILE.exists()) else None
_VERSION_FILE = _HERE / "assets" / "version_info.txt"
_VERSION = str(_VERSION_FILE) if (_IS_WINDOWS and _VERSION_FILE.exists()) else None

# 显式 hiddenimports 全量清单（2026-11-29 按 adbinstall 树核对，共 49 个
# 模块；v4 与 v3 的 .py 文件列表无差异）。collect_submodules 失效时的兜底；
# v4 新增模块时同步补这里。test_smoke 是冒烟测试（只被 pytest 跑，运行时
# 不 import），列在这里仅为“树是全的”不断言缺失；它 import 的 pytest 已
# 在 excludes 里，分析时只会出一条缺失警告，不影响产物。
_EXPLICIT_HIDDENIMPORTS = [
    "adbinstall",
    "adbinstall.__main__",
    "adbinstall.adb",
    "adbinstall.adb.client",
    "adbinstall.adb.installer",
    "adbinstall.adb.locator",
    "adbinstall.adb.mdns",
    "adbinstall.adb.parser",
    "adbinstall.adb.process",
    "adbinstall.apk",
    "adbinstall.apk.axml",
    "adbinstall.apk.cache",
    "adbinstall.apk.parser",
    "adbinstall.apk.resources",
    "adbinstall.config",
    "adbinstall.core",
    "adbinstall.core.batch_engine",
    "adbinstall.core.cancel",
    "adbinstall.core.device_manager",
    "adbinstall.core.events",
    "adbinstall.core.export",
    "adbinstall.core.ftp_engine",
    "adbinstall.core.history",
    "adbinstall.core.install_engine",
    "adbinstall.core.pairing",
    "adbinstall.core.presets",
    "adbinstall.errors",
    "adbinstall.ftp",
    "adbinstall.ftp.client",
    "adbinstall.ftp.diagnose",
    "adbinstall.ftp.endpoints",
    "adbinstall.ftp.scanner",
    "adbinstall.logging_setup",
    "adbinstall.models",
    "adbinstall.qt_app",
    "adbinstall.qt_app.apk_list_view",
    "adbinstall.qt_app.core_adapter",
    "adbinstall.qt_app.device_view",
    "adbinstall.qt_app.dialogs",
    "adbinstall.qt_app.error_translation",
    "adbinstall.qt_app.main_window",
    "adbinstall.qt_app.results_view",
    "adbinstall.qt_app.test_smoke",
    "adbinstall.qt_app.theme",
    "adbinstall.qt_app.workers",
    "adbinstall.tk_app",
    "adbinstall.tk_app.core_bridge",
    "adbinstall.tk_app.main_window",
    "adbinstall.utils",
]

a = Analysis(
    [str(_HERE / "run.py")],
    pathex=[str(_HERE)],
    binaries=[],
    datas=[
        # README 跟着产物走，用户解压后第一眼就能看到。
        (str(_HERE / "README.md"), "."),
        # platform-tools 空目录占位：PyInstaller 不收空目录，打包后在
        # dist 里手动建空目录即可（见本文件头部的用法说明）。
        # 绝不在此捆绑 adb.exe（许可与更新节奏独立，见 §10.4）。
    ],
    hiddenimports=[
        # 收进整个 adbinstall 包：核心层有大量 importlib / __import__
        # 动态加载（tk_app/core_bridge.py 的 _OPTIONAL 探测表、
        # qt_app/core_adapter.py 的 _try_import），静态分析扫不到。
        # 两层保障，取并集：
        # (1) collect_submodules 动态收集——v4 各 Must 落地新增模块时
        #     自动带上（需上面 sys.path.insert，否则静默返回 []）；
        # (2) _EXPLICIT_HIDDENIMPORTS 显式全量清单——2026-11-29 按
        #     adbinstall 树核对（v4 与 v3 的 .py 文件列表无差异，共 49
        #     个模块），collect 失效时兜底；新增模块时同步补这里。
        *sorted(set(collect_submodules("adbinstall")) | set(_EXPLICIT_HIDDENIMPORTS)),
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 不进包的开发依赖
        "pytest",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=_APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,  # GUI 程序不弹黑窗；日志看 logs/adbinstall.log
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_ICON,          # Windows 下生效；Linux 下为 None（见上）
    version=_VERSION,    # Windows 下生效；Linux 下为 None（见上）
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=_APP_NAME,
)
