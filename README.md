<p align="center">
  <img src="assets/banner.png" alt="ADB 批量安装工具" width="100%">
</p>

<h1 align="center">ADB 批量安装工具</h1>

<p align="center">把一批 APK 装到一批手机上。ADB 安装装完即用，FTP 推包不用开 USB 调试。</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-6.1.0-blue" alt="版本 6.1.0">
  <img src="https://img.shields.io/github/license/aWorlding1/adb-batch-installer" alt="MIT 协议">
  <img src="https://img.shields.io/badge/platform-Windows-0078D6" alt="Windows">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB" alt="Python 3.11+">
</p>

---

## 能做什么

- **三步流程**：连设备 → 选 APK → 安装与结果，顶部步骤条常驻。
- **ADB 安装**：USB 刷新（并行取属性）、WiFi 连接 / 断开、无线配对（读到提示再写码）、mDNS 局域网发现。
- **FTP 推包**：真实字节进度、`.part` 临时文件 + `REST` 断点续传 + `SIZE` 校验；局域网 FTP 扫描（自动本机网段、64 并发，先扫 2121 再扫 21）。
- **APK 解析**：自研 AXML 解析包名 / 应用名 / 版本 / 版本码 / 最低 SDK / 目标 SDK / 图标，aapt 兜底，解析缓存；签名 SHA-256 与权限详情可查。
- **断网续跑**：整批中途关机或崩溃，下次启动提示续跑没跑完的任务，已完成的 0 重跑；快照里不存密码。
- **APK 组**：常用的一批 APK 存成一组（如“门店标配 6 件套”），添加时一键加一组，按包名匹配。
- **统计仪表盘**：累计安装次数、成功率、常用 APK / 设备排行、近 30 天成功率曲线。
- **预设与历史**：预设（设备 + APK + 选项）与 90 天安装历史，Qt 与 Tk 共用同一份存储；历史可一键重跑。
- **静默模式**：`--headless` 不开界面直接跑预设，`--dry-run` 先预演，`--report` 输出 HTML 汇总；退出码 0 / 1 / 2。
- **分包安装**：`.apks` / `.xapk` / `.apkm` 自动识别，本机有 `bundletool` 就调它，没有就明说缺什么。
- **失败处理**：人话错误原因 + 下一步、仅重试失败项、单行重试、失败行“一键改用 FTP 传包”、导出 CSV / 日志、失败日志一键打包。

## 下载

### 方式一：源码运行（立即可用）

```bat
pip install -r requirements.txt
python run.py
```

- 装了 PySide6 → 打开完整版界面（Qt）。
- 没装 PySide6 → 自动进 Tk 模式，界面较简单，也能用；想用完整版就装一下：`pip install PySide6`。
- 也可以直接 `python -m adbinstall`。

Python 需要 3.11 以上。Tk 模式零第三方依赖。

### 方式二：Windows 安装包（待工作流加入仓库）

v6.1 的打包路线是 **Nuitka 单文件 EXE（主）+ Inno Setup 安装器**，产物由 GitHub Actions 在 `windows-latest` 上编出来：

1. 仓库主人把 `build-windows.yml` 加到 `.github/workflows/`（GitHub 网页操作）；
2. Actions 页跑 `build-windows`，下载产物 `adb-installer-windows-nuitka`（`adb-installer.exe` + `adb-installer-setup-6.1.0.exe`）；
3. 打 `v6.1.0` tag 时 release job 会把同一批产物挂到 Release 上。

安装器装到 `Program Files\AdbBatchInstaller`，带开始菜单快捷方式、可选桌面快捷方式、可卸载。首次运行会被 Windows Defender / SmartScreen 拦截（无代码签名），点“更多信息 → 仍要运行”即可。

> **adb 不捆绑**：安装包里没有 adb。用户需自备 platform-tools，或在界面里指定 adb 路径（见下）。

## 快速上手

1. **连设备**：USB 线连上手机，在手机上点“允许 USB 调试”，再点“刷新设备”。也可以点“+ WiFi”连无线调试：输 `IP:端口` 点连接；第一次用无线调试需要先配对（配对地址 + 手机上显示的 6 位码）。
2. **选 APK**：点“添加文件”或“添加目录”，列表显示应用名、版本、大小、包名，点整行勾选 / 取消勾选。
3. **开始安装**：主按钮会显示 `开始安装 · 3 台 × 4 个包 = 12 次安装`，点一下就开始。进行中可以点“暂停”或“取消”；跑完有失败的，点“仅重试失败项”只重跑失败的。
4. **复跑**：常用的一批点“保存为预设”，下次直接应用；跑过的每一批都在“安装历史…”里，点“重跑这批”即可。

默认选项：覆盖安装开、授予权限开、允许降级关、测试包关、安装后启动关；USB 并发 4、WiFi 并发 2。都在“设置”里改。

## adb 怎么获取

ADB 安装模式需要 `adb`，二选一：

1. 安装 Android platform-tools（Google 官方下载），把里面的 `adb` 放到系统 PATH 里；或者
2. 把 `platform-tools` 文件夹整个放到本工具目录下的 `platform-tools/` 文件夹里（程序会优先用自带的）。

程序启动时会自动找 adb：设置里指定的路径 → 自带 `platform-tools/` → PATH → 常见 SDK 安装路径。找不到时顶栏显示 `ADB: ✗ 未找到`，点“设置 → ADB 路径”手动选一个 `adb.exe` 即可。

## FTP 推包模式

适合 ADB 连不上、装不上的设备。不需要开 USB 调试，但传完要在手机上手动点安装。

1. 在手机上打开 MT 管理器，找到“FTP 服务”/“远程管理”并开启，记下地址、端口、账号密码（一般是 `ftp://192.168.x.x:2121`）。
2. 把顶部安装方式切到 **FTP 推包**（首次切换会弹一次明文警告）。
3. 点“扫描局域网 FTP 设备”，找到手机，选 APK，点“开始传包”即可。

> **“已送达 ≠ 已安装”**：FTP 模式的成功状态写的是“已送达，待手动安装”（琥珀色）。文件已经传到手机上了，但装没装上电脑不知道，请在手机上打开 MT 管理器，找到传过去的 APK 手动点安装。
>
> 手机和电脑必须连同一个 WiFi；FTP 是明文传输，只在家庭 / 公司局域网用，不要在公共 WiFi 上用，不要把 FTP 端口映射到外网。

ADB 设备和 FTP 设备可以同时选中，点一次开始：两组并行跑，汇总条把成功数和已送达数分开写。

## 命令行 / 静默模式

```bat
python run.py --preset 门店标配 --headless
python run.py --preset 门店标配 --headless --log logs/headless.log
python run.py --list-presets
python run.py --preset 门店标配 --headless --dry-run
python run.py --check-preset 门店标配
python run.py --preset 门店标配 --headless --report reports/20261206.html
python run.py --help
```

- `--preset <名> --headless`：不开界面直接跑预设，跑完退出。退出码：0 全成功；1 有失败或有任务被跳过；2 预设或设备缺失。
- `--dry-run`：只做预设解析 + 设备匹配 + 预检，不装、不传，打印“会装什么、会跳过什么、会失败什么”后退出。
- `--check-preset <名>`：只校验预设能不能跑，不跑安装。
- `--report <路径>`：静默跑完再写一份与 GUI 一致的 HTML 汇总。
- **安全红线**：静默模式下卸载、降级、卸载重装一律跳过该任务并记日志，绝不执行。

定时跑批：本工具不做内置定时器；静默模式 + Windows 计划任务即可（每晚 2 点跑预设、写 HTML 汇总备查），用法见 [打包说明.md](打包说明.md) 与源码注释。

## 界面截图

> 截图待补——本机是 Linux、无 Windows，未伪造界面截图。真实界面图待在 Windows 上截取后补进 `assets/`。

## 目录结构

```
adb-batch-installer/
├── run.py                  # 启动入口（python run.py）
├── adbinstall/
│   ├── adb/                # adb 客户端、安装器、设备定位、mDNS、配对
│   ├── apk/                # AXML 解析、签名、分包、缓存
│   ├── core/               # 批量引擎、预设、历史、断网续跑、仪表盘、FTP 引擎
│   ├── qt_app/             # PySide6 完整版界面（含 styles/dark.qss、light.qss）
│   └── tk_app/             # Tk 备选界面（零第三方依赖）
├── tests/                  # 479 通过 / 6 跳过（v6.1 基线）
├── scripts/                # build-nuitka.bat、bump_version.py、ci-local.py
├── assets/                 # banner.png、version_info.txt（app.ico 由仓库主人补传）
├── setup.iss               # Inno Setup 安装器脚本
├── adb_installer.spec      # PyInstaller 备选方案
├── VERIFY.md               # 真机验证清单（17 类 87 项）
├── 打包说明.md             # 本地编 / Actions 编 / 用户安装步骤
└── CHANGELOG.md            # 更新日志
```

## 文档

- [VERIFY.md](VERIFY.md) —— 真机验证清单：安装、配对、FTP 扫描、推送、分包、断网续跑、APK 组、仪表盘、预演命令、Release 流程共 17 类 87 项，每项写清预期结果和通过标准。
- [打包说明.md](打包说明.md) —— Nuitka 打包、Inno Setup 安装器、GitHub Actions 编译、用户安装步骤、已知限制。
- [CHANGELOG.md](CHANGELOG.md) —— 各版本改了什么。

## 持续集成与发版

`.github/workflows/` 下的工作流文件（`ci.yml`、`build-windows.yml`）需由仓库主人通过 GitHub 网页加入仓库（Muse 的推送接口没有 workflows 权限，推不进去）。加入后：

- **CI**：每次 push / PR 在 `windows-latest` 与 `ubuntu-latest` 上跑测试全套 → 版本号三处一致校验 → 打包 → 产物冒烟；手动触发用 Actions 页的 `Run workflow`。
- **发版**：打 `v*` tag（如 `v6.1.0`）自动跑 release job，Windows / Linux 各一份便携版 ZIP 挂到 Release 上。**首次打 tag 验证待进行**——Release 上出现两个 ZIP 之前，不要宣称已完成。

## 已知限制

- **未在真机实测**：安装、配对、FTP 扫描、推送全流程，以及 MT 管理器端口 / 菜单、`SIZE` / `REST` 支持情况，均未在真机上实测过。真机验证走 [VERIFY.md](VERIFY.md) 清单，CI 验不了真机行为。
- **无代码签名**：首次运行会被 Windows Defender / SmartScreen 拦截，需点“更多信息 → 仍要运行”。
- **Nuitka 单文件首次启动有 1–2 秒解包延迟**；安装版里 CI 自检有一项显示 ✗ 是预期现象（仓库里的 workflow 文件不在安装包里）。
- **adb 不捆绑**：用户需自备 platform-tools 或在界面里指定 adb 路径。
- **Tk 版限制**：不支持拖拽 APK 进窗口、不显示 APK 图标、不显示行内进度条、深色模式为简化版；想用完整版请装 PySide6。
- **FTP 推包后设备端到底装没装上，电脑端无法知道**（这是 FTP 模式本身的限制，不是 bug）。

## 常见问题

| 问题 | 怎么办 |
|---|---|
| 顶栏 `ADB: ✗ 未找到` | 装 platform-tools，或把 `platform-tools` 文件夹放到工具目录下，或在设置里指定 `adb.exe` |
| 设备显示“未授权” | 在手机弹窗上点“允许 USB 调试”，再点“刷新设备” |
| 安装失败：签名冲突 | 要装的包与设备上已装包签名不一致，可用失败行的“卸载旧版再装”（会丢失应用数据，需二次确认） |
| 安装失败：存储空间不足 | 到设备上清理空间后重试 |
| FTP 连不上 | 确认 MT 管理器里 FTP 服务开了、手机电脑同一 WiFi、端口是 2121；再用“测试连接”看具体原因 |
| FTP 传一半断了 | 点“仅重试失败项”，支持断点续传（取决于服务端）；检查 WiFi 信号 |
| 电脑上有多个 adb 在打架 | 关掉其他手机助手，或在设置里指定 adb 路径 |
| 启动时弹“核心模块缺失” | 安装包不完整；请重新解压完整安装包，不要只拷单个文件 |

## 贡献方式

欢迎提 Issue 和 Pull Request：

1. Fork 本仓库，基于 `main` 新建分支。
2. 改动集中在最小范围：核心层（`adbinstall/adb/`、`adbinstall/apk/`、`adbinstall/core/`、`adbinstall/ftp/`）与界面层（`qt_app/`、`tk_app/`）分开改，不要跨层顺手重构。
3. 核心改动请补测试（`tests/`），跑通 `pytest tests/` 再提交；界面改动请附 Qt offscreen / Tk 冒烟结果。
4. 不要提交个人信息、密钥、真实设备序列号、真实 APK 文件；不要提交 `__pycache__/`、`logs/`、`.pytest_cache/`（已有 `.gitignore`）。
5. 提交信息写清改了什么、为什么、怎么验证的；涉及真机行为的请写明在什么设备 / 系统版本上测过，没测过就写“未在真机实测”。

## 协议

MIT 协议，见 [LICENSE](LICENSE)。版权所有 (c) 2026 Thomas。
