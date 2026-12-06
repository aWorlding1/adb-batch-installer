; ADB 批量安装工具 — Inno Setup 安装脚本（v6.1）
;
; 用法（Windows 打包机上，先编出 Nuitka 单文件 exe）：
;   scripts\build-nuitka.bat        :: 编出 dist-nuitka\adb-installer.exe
;   iscc setup.iss                  :: 编出 dist-setup\adb-installer-setup-6.1.0.exe
; GitHub Actions 见 .github/workflows/build-windows.yml（由 Thomas 在网页上加）。
;
; 版本号：默认取下面 #define MyAppVersion 的值；编译时可用
;   iscc /DMyAppVersion=6.2.0 setup.iss
; 覆盖（build-nuitka.bat / 工作流就是这么做的，版本号以
; adbinstall/__init__.py 的 __version__ 为准，改版时同步改这里的默认值）。
#ifndef MyAppVersion
  #define MyAppVersion "6.1.0"
#endif
#define MyAppName "ADB 批量安装工具"
#define MyAppExeName "adb-installer.exe"
#define MyAppPublisher "Thomas"
#define MyAppURL "https://github.com/aWorlding1/adb-batch-installer"

[Setup]
; AppId 唯一标识：卸载、升级覆盖都靠它，改版不要改这个 GUID。
AppId={{1CFC01FB-EF9A-4D00-A1EC-B47FCBDC3E9B}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={autopf}\AdbBatchInstaller
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; 安装到 Program Files 需要管理员权限；便携版（解压即用）不需要，
; 见 README“打包”一节。
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64
OutputDir=dist-setup
OutputBaseFilename=adb-installer-setup-{#MyAppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}
; 卸载时不删用户数据（%APPDATA%\AdbBatchInstaller 下的设置、历史、日志），
; 重装后设置还在；想彻底清掉请手动删那个目录。

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加选项："

[Files]
Source: "dist-nuitka\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
; platform-tools 是空目录占位：装好后把 adb.exe 放这里即可
; （不捆绑 adb：许可与更新节奏独立）。[Dirs] 里建目录。
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Dirs]
Name: "{app}\platform-tools"

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "运行 {#MyAppName}"; Flags: nowait postinstall skipifsilent
