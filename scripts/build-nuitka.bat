@echo off
REM ADB 批量安装工具 — Nuitka 打包脚本（Windows，v6.1 主路线）。
REM 在仓库根目录双击或从命令行运行：scripts\build-nuitka.bat
REM 产物：dist-nuitka\adb-installer.exe（单文件，含 Qt 运行库与全部模块）。
REM 再打安装程序：iscc setup.iss  →  dist-setup\adb-installer-setup-*.exe
REM
REM 前置：Python 3.12 + pip install -r requirements.txt + pip install nuitka
REM 编译器：Nuitka 在 Windows 上需要 MSVC（Visual Studio 生成工具，
REM 含 C++ 桌面开发工作负载）；没装时会报“需要 C 编译器”并给安装提示。
REM GitHub Actions 上同一命令由 .github/workflows/build-windows.yml 跑
REM （ilammy/msvc-dev-cmd 提供 MSVC 环境）。
setlocal EnableDelayedExpansion
cd /d "%~dp0.."

where python >nul 2>nul || (echo 错误：找不到 python，请先装 Python 3.12 并加进 PATH。 & exit /b 1)
python -c "import PySide6" 2>nul || (echo 错误：没装 PySide6，请先跑 pip install -r requirements.txt。 & exit /b 1)
python -c "import nuitka" 2>nul || (echo 错误：没装 Nuitka，请先跑 pip install nuitka。 & exit /b 1)

REM 版本号唯一来源：adbinstall/__init__.py 的 __version__（与 version_info.txt /
REM adb_installer.spec 头注释一致，见 scripts/bump_version.py --check）。
for /f "delims=" %%v in ('python -c "import re; print(re.search(r\"__version__\s*=\s*\"([^\"]+)\"", open(r"adbinstall\__init__.py", encoding="utf-8").read()).group(1))"') do set VER=%%v
echo 版本：%VER%
python scripts\bump_version.py --check || (echo 错误：版本号三处不一致，先跑 python scripts\bump_version.py %VER%。 & exit /b 1)

REM Nuitka 参数说明（完整说明见 打包说明.md）：
REM   --onefile                  单文件 exe（首次启动解包到临时目录，约慢 1-2 秒）
REM   --enable-plugin=pyside6    带上 Qt 插件（platforms / imageformats 等）
REM   --include-package          整个 adbinstall 包都编进去（核心层有 importlib
REM                              动态加载，静态分析扫不到，必须显式收）
REM   --include-package-data     包内数据文件（qt_app/styles/*.qss 样式）
REM   --windows-console-mode=attach
REM                              双击启动不弹黑窗；从 cmd / PowerShell 启动时
REM                              挂到当前控制台，--help / --headless 的输出能看到
REM   --windows-icon-from-ico    exe 图标
REM   --assume-yes-for-downloads 构建中需要下载东西时不问，直接下
REM   --remove-output            清掉上一次的构建输出再编
python -m nuitka --onefile ^
  --enable-plugin=pyside6 ^
  --include-package=adbinstall ^
  --include-package-data=adbinstall ^
  --windows-console-mode=attach ^
  --windows-icon-from-ico=assets\app.ico ^
  --output-dir=dist-nuitka ^
  --output-filename=adb-installer.exe ^
  --assume-yes-for-downloads ^
  --remove-output ^
  --show-progress ^
  run.py
if errorlevel 1 (echo 错误：Nuitka 编译失败。 & exit /b 1)

echo.
echo 编译完成：dist-nuitka\adb-installer.exe
dist-nuitka\adb-installer.exe --help
if errorlevel 1 (echo 错误：产物 --help 退出码非 0。 & exit /b 1)
echo 冒烟通过（--help 退出码 0）。再打安装程序：iscc setup.iss
endlocal
