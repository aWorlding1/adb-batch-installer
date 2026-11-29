# -*- coding: utf-8 -*-
"""PyInstaller 打包配置（v3；打包尚未实际跑过，见下）。

架构 §10.4 约定：
- --onedir（文件夹版）优先：启动快、不解压、杀毒误报少、出问题能看 logs/。
  --onefile 不做默认（每次启动解压 100MB+ 的 Qt 运行库，启动慢且易被误报）。
- 不捆绑 adb：ZIP 里只留 platform-tools/ 空目录占位 + README 说明
  “把 adb.exe 放这里即可”；locator.py 第 2 顺位就是它。
  如需“一键即用”变体，打包时再出 _with-adb 版。
- 打包机用 Python 3.11 或 3.12（与开发机一致）；不要用 3.13 打包
  （PySide6 6.6 在新版 Python 上的兼容性未经验证）。

用法（Windows 打包机上，验收时由总协调执行）：
    pip install pyinstaller PySide6
    pyinstaller adb_installer.spec
产物在 dist/adb-installer/；根目录再放启动说明，不要让用户自己进
_internal 找 exe。首次运行被 Windows Defender 拦截时点
“更多信息 → 仍要运行”（无代码签名时）。

注意：本 spec 在 v3 仍未实际跑过打包（本机无 PyInstaller、无 Windows
打包机），只做了语法检查；上 Windows 打包机跑通之前不要当成已验证。
"""
import os
from pathlib import Path

block_cipher = None

_HERE = Path(SPECPATH)  # noqa: F821 - PyInstaller 注入
_APP_NAME = "adb-installer"

# 只收本包代码；PySide6 由 Analysis 的 hiddenimports / 钩子自动带入。
# 注意：tk_app 也要打进去——PySide6 缺失时 run.py 的降级逻辑在打包版里
# 虽然用不上（打包版自带 Qt），但保留它不增加体积风险，且源码运行
# 与打包版共用同一入口。
a = Analysis(
    [str(_HERE / "run.py")],
    pathex=[str(_HERE)],
    binaries=[],
    datas=[
        # README 跟着产物走，用户解压后第一眼就能看到。
        (str(_HERE / "README.md"), "."),
        # platform-tools 空目录占位：PyInstaller 不收空目录，这里用
        # README 占位说明；打包后在 dist 里手动建空目录即可。
        # 绝不在此捆绑 adb.exe（许可与更新节奏独立，见 §10.4）。
    ],
    hiddenimports=[
        # 确保 Tk 降级路径与核心子包都被收进 onedir（Analysis 有时
        # 扫不到懒加载的 importlib 模块）。
        "adbinstall.tk_app",
        "adbinstall.tk_app.main_window",
        "adbinstall.tk_app.core_bridge",
        "adbinstall.adb.locator",
        "adbinstall.adb.parser",
        "adbinstall.adb.process",
        "adbinstall.adb.client",
        "adbinstall.adb.installer",
        "adbinstall.adb.mdns",
        "adbinstall.apk.parser",
        "adbinstall.core.device_manager",
        "adbinstall.core.install_engine",
        "adbinstall.core.ftp_engine",
        "adbinstall.core.events",
        "adbinstall.core.export",
        "adbinstall.ftp.scanner",
        "adbinstall.ftp.client",
        "adbinstall.ftp.endpoints",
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
    # 有条件时加 --icon 与 --version-file（代码签名可显著降低误报率）。
    # icon=str(_HERE / "assets" / "app.ico"),  # 待补图标文件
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
