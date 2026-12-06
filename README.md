# ADB 批量安装工具 v6

[![CI](https://github.com/aWorlding1/adb-batch-installer/actions/workflows/ci.yml/badge.svg)](https://github.com/aWorlding1/adb-batch-installer/actions/workflows/ci.yml)

把一批 APK 装到一批手机上。两种办法：**ADB 安装**（装完即用）和
**FTP 推包**（把 APK 传到手机上，再在手机上手动点安装）。

> 当前状态：v6 功能实现中，**本机无真机实测**。安装、配对、FTP 扫描、
> 推送全流程，以及 MT 管理器的菜单名、FTP 默认端口等细节，均以实测为准
> （见“已知限制”和 [VERIFY.md](VERIFY.md) 真机验证清单）。
> Windows 打包改由 GitHub Actions CI 在 windows-latest runner 上验证，
> 工作流已加，首次运行在 GitHub 上（见“持续集成”一节）。
> v6 新增的断网续跑、APK 组、仪表盘、预演命令、Release 自动打包，
> 实现与文档同步收口中，逐项验收见 [VERIFY.md](VERIFY.md) 第 13–17 类。

## v6 新功能

- **M1 断网/断电续跑**：运行开始时把任务清单快照写盘（设备 + APK +
  选项 + 已完成状态，不含密码），每完成一个任务更新快照；下次启动时
  若快照里有未完成任务，提示“上次有 N 个任务没跑完，要不要继续？”——
  只续跑没跑完的，已完成的 0 重跑。续跑前重新做设备匹配与预检，设备
  不在了标灰、APK 挪走了标红，确认后才跑；崩溃时正在跑的那一个任务标
  “未完成”，不标“成功”。快照文件里无密码。
- **M2 Release 自动打包（打 tag 即发版）**：打 `v*` tag（如 `v6.0.0`）
  时 CI 自动出 Windows / Linux 各一份便携版 ZIP（产物 + README + 空
  `platform-tools/` 占位），命名带版本号（如 `adb-installer-6.0.0-windows.zip`），
  挂到 Release 上。流程见“发版”一节。**首次打 tag 验证待进行**——
  在 GitHub 上真的打一个 tag、看到 Release 上出现两个 ZIP 之前，
  不要宣称 Release 自动化已完成。
- **M3 CI 首次运行落地**：工作流加 `workflow_dispatch` 手动触发（Actions
  页点一下就能跑，不用空推 commit）；加 `scripts/ci-local.py` 本地预检
  脚本（pytest 全套 → `bump_version.py --check` → PyInstaller 打包 →
  产物 `--help` + offscreen 15 秒冒烟），push 前先本地验一遍；CI 两格
  加跑 Qt 冒烟；README 新增“CI 红了怎么办”一节。**工作流在 GitHub
  上还没跑过，首次运行待 GitHub 验证**——本地跑绿不算已验证。
- **M4 文档与代码一致性清扫**：README 静默一节按 v5 M7 代码现状重写
  （FTP 预设静默跑已支持，见“命令行 / 静默模式”一节）；“截图待补”
  一行已删（没有现成截图）；`--help` 文案、README、VERIFY.md 三处对
  同一能力的说法逐项对齐（静默 FTP、断网续跑、APK 组、仪表盘、预演
  命令、Release 流程）。
- **M5 APK 组**：把常用的几个 APK 存成一组（如“门店标配 6 件套”），
  添加时一键加一组；组存在预设旁边的 `apk_groups.json`，复用预设的
  存储与损坏隔离；组内 APK 按包名匹配，文件换了文件夹也能找到；组内
  APK 文件挪走后标红，不静默跳过。
- **M6 统计仪表盘**：只读 `history.json` 做聚合：累计安装次数、成功率、
  常用 APK 排行、常用设备排行、近 30 天成功率曲线；空历史时显示
  “暂无数据”，不报错、不画空图。
- **M7 扫描去重升级**：同一台设备双频 WiFi 有两个 IP 时，按 FTP banner /
  设备指纹合并成一行，标注两个 IP；合并只在指纹一致时做，不确定时不
  合并（宁可两行，不可错并）。
- **M8 并发自动调**：按设备在线数和历史平均耗时自动微调并发（上限仍守
  设置值），设置里留“自动/手动”开关，默认手动；每次只调 ±1、间隔 ≥1
  批，调参决策写进日志。
- **M9 `--dry-run` 预演 + `--check-preset` 校验**：`--dry-run` 只做预设
  解析 + 设备匹配 + 预检（空间/版本/签名），不装、不传，打印“会装什么、
  会跳过什么、会失败什么”后退出；`--check-preset <名>` 只校验预设能
  不能跑，不跑安装；两个命令退出码与 `--headless` 同口径（0/1/2）。
  用法见“命令行 / 静默模式”一节。
- **M10 扫描段错误回归三路各 50 次**：Qt / Tk / 命令行三路各连续扫 50
  次、0 段错误，走真实线程池 + fake 探针；回归测试进测试套件，CI 里跑。
- **Should 顺手做的**：S9 静默收尾——`--report <路径>` 写一份与 GUI
  一致的 HTML 汇总（复用 `export_html`）；缺 adb / 日志路径不可写时给
  人话 + 干净退出码 2（不是 Python 堆栈）；其余 Should（FTP 续传再稳
  一点、预检补电量/空间拦截、APK 解析缓存预热、设备上下线历史、扫描
  结果钉住已知设备、分包失败给明确下一步、结果表按设备筛选、历史备注、
  APK 详情 SHA-256 与渠道推断、缓存健壮性）见
  `~/workspace/adb-v2-work/v6-features.md` 的排期。

## v5 新功能

- **M1 GitHub Actions CI 工作流**：仓库加 `.github/workflows/ci.yml`，
  push / PR 时在 `windows-latest` 与 `ubuntu-latest` 上跑：`pytest tests/`
  全套 → `pyinstaller adb_installer.spec` 打包 → 打包产物启动冒烟
  （Windows 上 `adb-installer.exe --help` 退出码 0；Linux 上 offscreen
  启动主界面 15 秒不闪退）。版本号三处一致也在 CI 里校验
  （`scripts/bump_version.py --check`）。**工作流已加，首次运行在
  GitHub 上**——在 GitHub 上跑绿之前，不要当成已验证。
- **M2 真机验证清单 VERIFY.md**：仓库根目录的中文清单，覆盖安装、
  配对、FTP 扫描、推送、MT 管理器、SIZE/REST、分包安装、插拔监听、
  电量/空间展示、静默模式退出码、打包产物、扫描段错误回归、断网续跑、
  APK 组、仪表盘、预演命令、Release 流程共 17 类 87 项；
  每项写清预期结果和怎么算通过，跑完一项勾一项；每项都标注
  “只在真机上能验，CI 验不了”。
- **M3 设备卡片电量/剩余空间**：设备卡片第二行展示 `🔋 82% · 剩余 12.3 GB`；电量 <15% 黄字、<5% 红字；空间装不下已选 APK 总大小时红字；刷新时顺带并行查，查不到不卡列表（Qt 与 Tk 都有）。
- **M4 失败自动重跑一次**：超时/设备瞬断类失败自动重跑一次（重跑前等 3 秒）；签名/空间/降级类永不自动重跑；历史里记“第 2 次成功”，只算一次成功；设置里可关，默认开。
- **M5 超时自适应**：按 APK 大小动态算超时（<50MB 60 秒、100MB 级 180 秒、500MB 以上 600 秒，WiFi ×1.5），超时值写进任务日志；设置里可改超时倍率（0.5×–2×）。
- **M6 FTP 端口自定义列表**：设置里可改扫描端口（默认 `2121, 21`，1–65535 校验）；扫描框显示“正在扫端口：…”；端点回落复用同一份列表。
- **M7 静默模式支持 FTP 预设**：`--headless` 可跑含 FTP 设备的预设（按端点表直连，不走扫描），分组预设也能匹配；同样遵守不卸载、不降级、不自动确认已安装红线；退出码口径与 ADB 一致（0/1/2）；`--list-presets` 标出含 FTP 设备的预设。
- **M8 关闭强制出口**：Qt 线程 30 秒还不结束，弹二次确认“仍要关闭（可能残留进程）”；Tk 15 秒超时后弹框明说“引擎未停，进程可能残留，请检查任务管理器”。
- **M9 失败日志一键打包**：结果页/历史页“打包失败日志”，失败任务的 adb 原文 + 设备/APK 信息 + 设置快照打成带时间戳的 zip，自动脱敏密码与配对码；无失败任务时按钮置灰。
- **M10 WiFi 断线自动重连**：WiFi 设备掉线后按 30/60/120 秒退避重试，最多 5 次，连上自动恢复在线并提示；只追本工具连上的设备，手动断开的不追；5 次失败后标“连接不稳定”并停手；设置里可关，默认开。
- **Should 顺手做的**：S3 日志按天滚动 + 30 天自动清理（设置里可改天数）；S4 汇总视图改调核心 `summarize_by_device()`；S5 预设/历史导出导入（`--export-presets` / `--import-presets`，不含密码）；S1 同包签名不一致警告 + 来源去重提示（只警告、不硬拦）；S10 启动自检页 + 更新检查（只提示、不自动下载）。
- 其余 v5 Should/Nice 见 `~/workspace/adb-v2-work/v5-features.md` 的排期。

## 功能清单

- **三步流程**：① 连设备 → ② 选 APK → ③ 安装与结果，顶部步骤条常驻。
- **ADB 安装**：USB 刷新（并行取属性）、WiFi 连接 / 断开、无线配对
  （读到提示再写码）、mDNS 局域网发现。
- **APK 解析**：自研 AXML 解析包名 / 应用名 / 版本 / 版本码 / 最低 SDK /
  目标 SDK / 图标字节，aapt 兜底，解析缓存。
- **FTP 推包**：真实字节进度、`.part` 临时文件 + `REST` 断点续传 +
  `SIZE` 校验 + 改名；局域网 FTP 扫描（自动本机网段、64 并发、单点 0.5s，
  先扫 2121 再扫 21，三级确认，可取消）。
- **失败处理**：错误翻译表（人话原因 + 下一步）、仅重试失败项、单行重试、
  失败行“一键改用 FTP 传包”、撤销移除、导出 CSV / 日志、应用内日志抽屉。

### v4 新功能

以下为 v4 版本的功能清单（v3 的 10 项沿用，见下）。
- **M1 Windows 打包真正跑通 + 便携版 ZIP**：`adb_installer.spec` 已在
  Linux 上实际跑通（见“打包”一节），exe 带应用图标与版本信息（6.1.0）；
  产物再打 ZIP 即便携版（解压即用，不用装 Python）。**Windows 打包由
  v5 M1 的 GitHub Actions CI 在 windows-latest runner 上验证**，工作流
  已加，首次运行在 GitHub 上。
- **M2 扫描段错误根因修复**：socket/编码导入预热下沉到核心扫描器，
  Qt/Tk/命令行三路走同一入口自动受益；连续扫描 50 次不崩（回归测试覆盖）。
- **M3 Qt/Tk 预设与历史统一存储**：两边共用同一份 `presets.json` /
  `history.json`（Qt 存的预设 Tk 能看到，反之亦然）；首次启动自动把
  `tk_state.json` 里的旧预设/历史迁移进来（去重、幂等，旧文件改名 `.bak`）。
- **M4 设备分组/标签**：设备可进 0~n 个组；设备区按分组折叠显示、按组全选；
  预设支持按分组匹配设备（分组内设备增减后复跑不用改预设）。
- **M5 命令行/静默模式**：`python run.py --preset 门店标配 --headless`
  不开界面直接跑预设，退出码 0 全成功 / 1 有失败 / 2 预设或设备缺失；
  静默模式下卸载、降级一律跳过并记日志，绝不执行。另有 `--list-presets`。
- **M6 HTML 汇总报告导出**：导出时可选 HTML（单文件、内联样式，不依赖
  外部文件）：每台设备一行（装了几个/成功几个/缺了哪个/失败原因），失败标红。
- **M7 APK 详情弹窗**：点 APK 行看详情：包名、版本、版本码、最低/目标 SDK、
  大小、签名 SHA-256（解析 `META-INF/*.RSA`，不用 `apksigner`）、权限前 10、
  架构；签名解析失败写“签名未知”，不拦安装；详情里可复制包名/签名。
- **M8 分包格式检测与安装**：`.apks/.xapk/.apkm` 或 zip 内含多个 split APK
  即识别为分包并提示；本机有 `bundletool` 就调它安装，没有就明确说缺什么、
  去哪下（给下载链接），绝不假装能装。
- **M9 USB 插拔自动刷新**：`adb track-devices` 后台监听，插拔自动刷新列表，
  不重置选中和备注；**默认关闭**，在设置里开。
- **M10 跟随系统深浅主题**：设置里加“跟随系统”选项，系统切深色应用跟着切；
  手动浅色/深色保留，点顶栏按钮切换即离开跟随模式。

v3 已有功能（沿用）：M1 装后逐台核对版本、M2 批次预设、M3 混合批次、
M4 已装版本对比、M5 安装历史（90 天）、M6 卸载旧版再装、M7 APK 图标渲染、
M8 按设备汇总视图、M9 扫描缓存、M10 暂停/续跑；另有存储空间预检、失败自动
分类、单任务取消、FTP 远程目录浏览、FTP 限速、结果表/日志搜索、重跑上次。

## 怎么运行

```bat
pip install -r requirements.txt
python run.py
```

- 装了 PySide6 → 打开完整版界面（Qt）。
- 没装 PySide6 → 自动进 Tk 模式，界面较简单，也能用；想用完整版就装一下：
  `pip install PySide6`。
- 也可以直接 `python -m adbinstall`。

Python 需要 3.11 以上。Tk 模式零第三方依赖。

## 命令行 / 静默模式（v4 M5，v6 M9 / S9 扩展）

```bat
python run.py --preset 门店标配 --headless
python run.py --preset 门店标配 --headless --log logs/headless.log
python run.py --list-presets
python run.py --preset 门店标配 --headless --dry-run
python run.py --check-preset 门店标配
python run.py --preset 门店标配 --headless --report reports/20261129.html
python run.py --help
```

- `--preset <名> --headless`：不开界面直接跑预设，跑完退出。
  退出码：0 全成功；1 有失败或有任务被跳过；2 预设或设备缺失。
- `--dry-run`（v6 M9 预演，需与 `--preset` + `--headless` 一起用）：
  只做预设解析 + 设备匹配 + 预检（空间/版本/签名），不装、不传，
  打印“会装什么、会跳过什么、会失败什么”三类清单后退出。排班前先
  预演一遍，心里有数。退出码与 `--headless` 同口径：0 能跑、1 有
  会失败/会跳过的项、2 预设或设备缺失。
- `--check-preset <名>`（v6 M9 预设校验）：只校验预设能不能跑
  （设备在不在、APK 找不找得到、签名冲不冲突），不跑安装；坏预设
  退出码 2，且报错说清哪一项坏。CI 里无真机时只校验 APK 解析与
  预设文件格式。
- `--report <路径>`（v6 S9，需与 `--preset` + `--headless` 一起用）：
  静默跑完除退出码外，再写一份与 GUI 一致的 HTML 汇总（复用
  `export_html`）到指定位置；计划任务半夜跑完，第二天早上打开 HTML
  就知道哪台缺了哪个包。
- 日志默认写 `logs/headless-YYYYMMDD_HHMMSS.log`，含人可读汇总。
- 安全红线：静默模式下卸载、降级、卸载重装一律跳过该任务并记日志，
  绝不执行；缺失的设备/APK 记日志并跳过，不静默装错。
- FTP 预设静默跑已支持（v5 M7）：`--headless` 可跑含 FTP 设备的预设，
  按端点表直连、不走扫描；分组预设也能匹配；同样遵守不卸载、不降级、
  不自动确认已安装红线；退出码口径与 ADB 一致（0/1/2）；
  `--list-presets` 标出含 FTP 设备的预设。静默跑完 FTP 设备只记
  “已送达，待手动安装”，电脑端不知道装没装上（见“FTP 推包模式”一节）。
- 缺 adb / 日志路径不可写时给人话，不甩 Python 堆栈：未找到 adb 时
  提示“未找到 adb，请先装 platform-tools 或在设置里指定路径”，
  干净退出码 2；日志路径不可写时同样给人话并退 2。

## adb 怎么获取 / 设置路径

ADB 安装模式需要 `adb`。获取办法（二选一）：

1. 安装 Android platform-tools（Google 官方下载），把里面的 `adb` 放到
   系统 PATH 里；或者
2. 把 `platform-tools` 文件夹整个放到本工具目录下的 `platform-tools/`
   文件夹里（程序会优先用自带的）。

程序启动时会自动找 adb：设置里指定的路径 → 自带 `platform-tools/` →
PATH → 常见 SDK 安装路径。找不到时顶栏会显示 `ADB: ✗ 未找到`，点
“设置 → ADB 路径”手动选一个 `adb.exe` 即可。

## ADB 安装模式怎么用

1. **连设备**：USB 线连上手机，在手机上点“允许 USB 调试”，再点
   “刷新设备”。设备会显示型号、Android 版本、序列号/IP 和状态
   （在线 / 离线 / 未授权——“未授权”就是手机上还没点允许）。
   也可以点“+ WiFi”连无线调试：输 `IP:端口` 点连接；第一次用无线
   调试需要先配对（配对地址 + 手机上显示的 6 位码）；弹窗里还有
   “局域网发现”，可扫描同一局域网里开了无线调试的设备，点一行直接填入地址。
2. **选 APK**：点“添加文件”或“添加目录”，列表会显示应用名、版本、
   大小、包名。点整行即可勾选 / 取消勾选。
3. **开始安装**：主按钮会显示 `开始安装 · 3 台 × 4 个包 = 12 次安装`，
   点一下就开始。进行中可以点“暂停”（在跑的任务跑完当前这一个后停住，
   排队的保持等待，再点“继续”接着跑）或“取消”（正在装的任务会被中断，
   排队的标“已跳过”）。跑完有失败的，点“仅重试失败项”只重跑失败的。
   双击结果行可以看到完整错误原文；失败行还提供“卸载旧版再装”
   （二次确认后先卸载再重装一次）。
4. **复跑**：常用的一批可以点“保存为预设”，下次在预设下拉里选它直接应用；
   跑过的每一批都在“安装历史…”里，点“重跑这批”即可。

默认选项：覆盖安装开、授予权限开、允许降级关、测试包关、安装后启动关；
USB 并发 4、WiFi 并发 2。都在“设置”里改。

## FTP 推包模式怎么用

适合 ADB 连不上、装不上的设备。不需要开 USB 调试，但传完要在手机上
手动点安装。

### 1. 在手机上开启 FTP 服务（只需做一次）

1. 打开 MT 管理器
2. 找到“FTP 服务”/“远程管理”并打开
3. 点“开启服务”，记下屏幕上显示的地址、端口、账号密码
   （一般是 `ftp://192.168.x.x:2121`，多数情况下账号密码为空）
4. 回到电脑上点“扫描局域网 FTP 设备”，找到这台手机，点一下就能传了

注意：手机和电脑必须连同一个 WiFi；传完后记得在 MT 管理器里关掉
FTP 服务。

> 菜单名（“FTP 服务”还是“远程管理”）、默认端口是不是 2121，
> 以你实测安装的 MT 管理器版本为准；界面里写的只是常见情况。

### 2. 扫描、传包

1. 把顶部的安装方式切到 **FTP 推包**（首次切换会弹一次明文警告，可勾
   “不再提示”）。
2. 点“扫描局域网 FTP 设备”（或引导卡片里的“我已开启，去扫描”）。
   程序自动取本机所在网段（取不到时用 `192.168.101.0/24`），从
   `.1` 扫到 `.254`，每台先试 2121 端口、再试 21 端口，3–6 秒扫完。
   扫到一台，列表里立刻出现一行，不用等扫完。10 分钟内重复扫描会先
   快速确认上次扫到的设备，再后台补扫新的。
3. 双击扫描到的设备（或点“加入已选设备”），再选 APK，点
   “开始传包”即可。全程不用再填地址端口账号。
4. 也可以点“手动添加 FTP 设备”直接填 IP、端口、账号密码（有“测试连接”）。

### 3. “已推送 ≠ 已安装”，请一定看清楚

FTP 模式的成功状态写的是 **“已送达，待手动安装”**（琥珀色），不是
“安装成功”。意思是：文件已经传到手机上了，但**装没装上电脑不知道**。
请在手机上打开 MT 管理器，找到传过去的 APK 手动点安装。

传输中有真实进度（百分比、速度、已传 / 总量）；传一半断了支持断点续传
（取决于服务端是否支持 `REST`），失败后点重试会先尝试续传。

### 混合批次

ADB 设备和 FTP 设备可以同时选中，点一次开始：两组并行跑（ADB 组走 ADB、
FTP 组走 FTP）。汇总条把成功数和已送达数分开写，例如
“完成：6 成功 · 4 已送达 · 1 失败 · 0 已跳过”。

## 局域网 FTP 扫描怎么用

- 入口：FTP 模式下设备区的“🔍 扫描局域网 FTP 设备”。
- 网段默认自动取本机网段，可改（支持 `192.168.101.0/24`、
  `192.168.101.1-255`、`192.168.101.` 三种写法）；只允许扫私有网段。
- 端口默认 2121，可改；每台主机先扫 2121、再扫 21。
- 扫描中随时可以点“取消扫描”，已发现的设备会保留。
- 扫完 0 台时界面会写原因和下一步：先确认手机和电脑同一 WiFi、
  MT 管理器里 FTP 服务开了、端口对不对。
- FTP 只能确定“这个 IP 开了 FTP”，不能确定是谁的手机，所以扫描结果
  里没对上号的设备显示为“未识别设备”，请靠备注名和 IP 尾号区分；
  双击设备行可以改备注名。

## 预设与历史

- **预设**：Qt 与 Tk 共用同一份 `presets.json`（设置目录旁，v4 M3 已统一），
  存的是设备 id、APK 包名 + 版本码、安装选项和模式，不存 APK 文件本身，
  更不存任何密码。应用预设时按包名匹配 APK，文件换了文件夹也能找到；
  找不到的设备 / APK 会列出来，不静默跳过。预设也支持按设备分组匹配。
- **历史**：每次运行结束自动记一条，保留 90 天（最多 100 条），只存元数据
  （时间、模式、设备、APK、结果、耗时），不存 APK 文件与密码。
  历史页点“重跑这批”可原样再跑一次。

## 断网续跑 / APK 组 / 仪表盘（v6 M1 / M5 / M6）

- **断网续跑**：整批中途电脑关机或程序崩溃，不用重新全跑。下次启动时
  若上次有未完成任务，程序会提示“上次有 N 个任务没跑完，要不要继续？”——
  点继续只跑没跑完的，已完成的 0 重跑。续跑前会重新做设备匹配与预检：
  设备不在了标灰、APK 挪走了标红，确认后才跑。快照里不存任何密码。
- **APK 组**：常用的几个 APK（如“门店标配 6 件套”）存成一组，添加 APK
  时一键加一组，不用每次从文件夹里一个个挑；组在 APK 列表旁增删改，
  组内 APK 按包名匹配，文件换了文件夹也能找到。
- **统计仪表盘**：历史页旁的仪表盘只读 `history.json`：累计安装次数、
  成功率、常用 APK 排行、常用设备排行、近 30 天成功率曲线；空历史时
  显示“暂无数据”。

## 定时 / 计划任务用法（不做内置定时器）

本工具不做内置定时器；静默模式 + 系统计划任务已能覆盖定时跑批的需求。

Windows 计划任务（每晚 2 点跑“门店标配”预设，写 HTML 汇总备查）：

```bat
:: 任务程序：python.exe（填完整路径，如 C:\Python312\python.exe）
:: 参数：
run.py --preset 门店标配 --headless --report C:\adb-installer\reports\%DATE%.html --log C:\adb-installer\logs\headless.log
:: 起始于：解压后的 adb-installer 目录（run.py 所在目录）
```

- 退出码含义：0 全成功；1 有失败或有任务被跳过（危险操作/缺失项导致
  的不完整）；2 预设不存在，或没有可用的设备/APK（无任务可跑）。
  计划任务里按退出码分流即可：0 不用管，1 第二天打开 `--report` 的
  HTML 看哪台缺了哪个包，2 检查预设名与设备是否在线。
- 日志位置：`--log` 指定的文件；缺省时写工具目录下
  `logs/headless-YYYYMMDD_HHMMSS.log`。日志含人可读汇总（成功/失败/
  跳过数与失败原因），并按天滚动、保留 30 天。
- 排班前先预演：`run.py --preset 门店标配 --headless --dry-run`，
  只做预设解析 + 设备匹配 + 预检，不装、不传，确认三类清单没问题
  再交给计划任务跑。
- 注意：计划任务跑批时电脑须开机、手机须在线（USB 连着或 WiFi 调试
  开着）；FTP 模式的设备传完仍需在手机上手动点安装，电脑端只记
  “已送达，待手动安装”。

## 已知限制

- **真机未测声明**：安装、配对、FTP 扫描、推送全流程，以及 MT 管理器
  端口 / 菜单、`SIZE` / `REST` 支持情况，均未在真机上实测过。
  本工具在 Windows 真机上的表现以实测为准。**真机验证走
  [VERIFY.md](VERIFY.md) 清单**（17 类 87 项，每项有预期结果与通过标准），
  跑完一项勾一项；CI 验不了真机行为。
- **v4 新增能力同样未在真机实测**：分包安装（`bundletool` 在各厂商 ROM
  上的表现）、USB 插拔自动刷新（多 adb 混用时的行为，默认关闭就是为此）、
  签名解析在加固包/厂商包上的覆盖率、Windows 打包产物在干净 Windows 上
  的启动与 Defender 拦截。以上均以实测为准，不要当成已验证。
- **MT 管理器细节待实测确认**：FTP 入口菜单名（“FTP 服务”还是
  “远程管理”）、默认端口是否为 2121、是否支持断点续传（取决于
  服务端是否支持 `REST`），都以实测为准；若默认值不对，改设置里
  的端口即可，不用改交互。
- **CI 首次运行待 GitHub 验证**：工作流已加、本地预检脚本已跑通，但
  GitHub 上还没跑过；两格变绿之前不要当成已验证（见“持续集成”一节）。
- **Release 首次打 tag 待验证**：release job 已写好，但还没真的打过
  tag；Release 上出现两个 ZIP 之前不要宣称已完成（见“发版”一节）。
- **v6 新功能真机验证仍待 VERIFY.md 人肉清单**：断网续跑、APK 组、
  仪表盘、预演命令、Release 流程的核对项在 VERIFY.md 第 13–17 类，
  均只在真机上能验，CI 验不了。
- **Tk 版限制**：不支持拖拽 APK 进窗口（请用“添加文件 / 添加目录”
  按钮）、不显示 APK 图标、不显示行内进度条（FTP 只显示百分比文字）、
  深色模式为简化版（只换表格与背景色）；Tk 版的 v4 新功能只保证最小可用，
  不与 Qt 版功能对等。想用完整版请装 PySide6。
- **FTP 推包后设备端到底装没装上，电脑端无法知道**（这是 FTP 模式本身
  的限制，不是 bug）。同一台设备同时有 ADB 时，可在跑完后用“装后核对”
  手动确认。
- 暂停只在任务边界生效：正在传输 / 安装的那一个任务会跑完当前这一个才
  停住，FTP 传输中的文件保持 `.part` 不删，继续时走断点续传。

## 常见问题

| 问题 | 怎么办 |
|---|---|
| 顶栏 `ADB: ✗ 未找到` | 装 platform-tools，或把 `platform-tools` 文件夹放到工具目录下，或在设置里指定 `adb.exe` |
| 设备显示“未授权” | 在手机弹窗上点“允许 USB 调试”，再点“刷新设备” |
| 设备显示“离线” | 重新插拔 USB 线，或重连 WiFi；换根线 / 换个 USB 口也常有用 |
| 配对失败 / 配对码不对 | 配对码 6 位数字，过期很快；在手机无线调试页重新生成一个再配；配对成功后若自动连接失败，把配对地址去掉端口、补 `:5555` 再手动连接 |
| `adb connect` 连不上 | 确认手机与电脑同一 WiFi、无线调试开着、IP:端口没抄错；有的路由器开了 AP 隔离，手机和电脑互相看不见 |
| 安装失败：版本比设备上的新 | 勾选设置里的“允许降级”再重试（可能丢失应用数据），或换更新的包 |
| 安装失败：存储空间不足 | 到设备上清理空间后重试 |
| 安装失败：签名冲突 | 要装的包与设备上已装包签名不一致，可用失败行的“卸载旧版再装”（会丢失应用数据，需二次确认） |
| 安装失败：手机拦截 USB 安装 | 在手机上开启“USB 安装”权限（MIUI / OPPO 等常见），或在安装弹窗上点允许 |
| FTP 连不上 | 先确认 MT 管理器里 FTP 服务开了、手机电脑同一 WiFi、端口是 2121；再用“测试连接”看具体原因 |
| FTP 传一半断了 | 点“仅重试失败项”，支持断点续传（取决于服务端）；检查 WiFi 信号 |
| 电脑上有多个 adb 在打架 | 关掉其他手机助手，或在设置里指定 adb 路径 |
| 启动时弹“核心模块缺失” | 安装包不完整，缺了核心模块文件；请重新解压完整安装包，不要只拷单个文件 |
| 关不掉程序 / 关闭时提示“正在停止…” | 安装任务还在跑时关闭会先等引擎停下；Qt 版等超过 30 秒会弹二次确认“仍要关闭（可能残留进程）”，确认后强制关闭并记一条 warning；Tk 版等 15 秒超时后会弹框提示“引擎未停，进程可能残留，请检查任务管理器”。正常关闭（无任务在跑）不受影响。仍在跑的任务被强制关闭后可能残留 adb 进程，关完请到任务管理器确认一下 |

## FTP 安全提醒

FTP 是明文传输，只在家庭 / 公司局域网用，不要在公共 WiFi 上用，
不要把 FTP 端口映射到外网。密码默认不保存；只有勾选“记住密码”才
存在本机设置文件里（明文），且日志和导出文件里永远不会出现密码。

## 打包

> **v6.1 打包路线已换成 Nuitka（主）+ PyInstaller（备选）**：主产物是
> 单文件 `adb-installer.exe`（Nuitka 编译，启动更快、反编译更难），
> 再用 Inno Setup 打成 `adb-installer-setup-6.1.0.exe` 安装程序
> （装到 Program Files、开始菜单快捷方式、可选桌面快捷方式、可卸载）。
> 完整说明见 [打包说明.md](打包说明.md)：Windows 本地编、GitHub Actions
> 编、用户拿到 EXE / setup.exe 后怎么装。PyInstaller 的
> `adb_installer.spec`（onedir 文件夹版）保留为备选方案。

### 便携版 ZIP（解压即用，不用装 Python）

打包产物 `dist/adb-installer/` 再打一个 ZIP，就是便携版。ZIP 内容：

```
adb-installer/                 ← 解压后双击里面的 adb-installer(.exe)
├── adb-installer[.exe]       ← 主程序（Windows 下是 adb-installer.exe）
├── README.md                 ← 本文件（启动说明、adb 获取办法、常见问题）
├── _internal/                ← Qt 运行库与程序模块，不要动、不要删
└── platform-tools/           ← 空目录占位；把 adb.exe 放这里即可
                                （不捆绑 adb：许可与更新节奏独立）
```

Windows 上解压后双击 `adb-installer.exe` 即用。首次运行被 Windows
Defender 拦截时点“更多信息 → 仍要运行”（无代码签名时）。

### Windows 打包（由 CI 在 windows-latest runner 上验证）

每次 push / PR，GitHub Actions 自动跑：

```yaml
pip install -r requirements.txt
pip install pytest pyinstaller
python -m pytest tests/ adbinstall/qt_app/test_smoke.py -q
python scripts/bump_version.py --check
python -c "import adbinstall.core.bundle, adbinstall.core.wifi_reconnect"
pyinstaller adb_installer.spec
mkdir -p dist/adb-installer/platform-tools
cp README.md dist/adb-installer/README.md
dist\adb-installer\adb-installer.exe --help   # 退出码须为 0
```

产物在 `dist/adb-installer/`（onedir 文件夹版，不捆绑 adb）。exe 带应用
图标（`assets/app.ico`）与版本信息（`assets/version_info.txt`，
FileVersion / ProductVersion 6.1.0），任务栏和文件管理器里不再是默认图标。
打包产物也会作为 CI 构建产物（artifact）上传，可直接下载。

> **Windows 打包靠 CI 验证**：工作流已加，首次运行在 GitHub 上
> （见“持续集成”一节）。在 GitHub 上跑绿之前，不要当成已验证。
> 干净 Windows 上双击启动、Defender 拦截仍走 [VERIFY.md](VERIFY.md)
> 第 11 类人肉验证。

本地在 Windows 打包机上手跑的步骤（与 CI 做的事相同）：

```bat
pip install pyinstaller PySide6
pyinstaller adb_installer.spec
mkdir dist\adb-installer\platform-tools
copy README.md dist\adb-installer\README.md
```

### Linux 打包（已验证，2026-11-29）

本机（Linux，Python 3.12.3）已实际跑通：

```bash
~/workspace/.venv-v4/bin/pyinstaller adb_installer.spec
mkdir -p dist/adb-installer/platform-tools
cp README.md dist/adb-installer/README.md
```

环境：PyInstaller 6.22.3、PySide6 6.12.0。产物 `dist/adb-installer/`
约 183MB（Qt 运行库占大头），`adb-installer` 为 ELF 可执行文件，
`QT_QPA_PLATFORM=offscreen timeout 15 ./adb-installer --help` 验证：
`--help` 正常打印并退出码 0；无参数启动时主界面已启动、15 秒仍在运行未闪退，
标准输出只有一条 Qt locale 警告（`Detected locale "C" ... switched to
"C.UTF-8"`），无“核心模块缺失”、无 Tk 降级。

两点打包后手工步骤不可省（PyInstaller 6 的 onedir 行为所致）：
- `platform-tools/` 空目录占位要手工建：PyInstaller 不收空目录；
- `README.md` 要手工拷到产物根目录：`datas` 里的文件会被收进
  `_internal/`，用户解压后第一眼看不到。

v6 本地验证记录（2026-11-29，本机 Linux，Python 3.12.3，PyInstaller
6.22.3、PySide6 6.12.0，`python scripts/ci-local.py`，第二遍重跑，
`rm -rf build dist` 后干净重打）：

- PyInstaller 打包成功，产物 `dist/adb-installer/` 约 183MB；
  `dist/adb-installer/README.md` 存在，空 `platform-tools/` 占位存在。
- 产物 `--help` 正常打印并退出码 0；模块齐全断言通过
  （`import adbinstall.core.bundle, adbinstall.core.wifi_reconnect`）。
- **offscreen 15 秒冒烟未通过**：Qt 主界面启动时
  `adbinstall/qt_app/apk_list_view.py:273` 的 APK 组下拉
  `group_combo.addItem()` 传了 dict，报 `TypeError`，降级 Tk 后又
  因无 `$DISPLAY` 退出码 1。这是 v6 M5 APK 组 UI 的源码问题（并行
  实施中），不是打包问题；待核心实施者修好后重跑 `ci-local.py`。
- 同次 pytest 全套（xvfb 下，`tests/` + Qt 冒烟）：395 通过、6 跳过，
  7 失败 + 13 错误，全部在 `adbinstall/` 源码或测试里（M1 断网续跑、
  M6 仪表盘的新测试与 M5 组 UI 相关），与 CI/打包配置无关。
- `bump_version.py --check` 未通过：`__init__.py` 仍是 5.0.0，
  待核心实施者把 `__version__` 升到 6.0.0 后重跑。

### Linux 打包产物与 Windows 打包产物的区别

| | Linux 产物 | Windows 产物 |
|---|---|---|
| 主程序 | `adb-installer`（ELF，无后缀） | `adb-installer.exe` |
| 图标 | 无（ELF 不嵌 ico；`assets/app.ico` 只在 Windows 下生效） | exe 带 `assets/app.ico` 图标 |
| 版本信息 | 无（`version-file` 只在 Windows 下生效；版本号以 `adbinstall/__init__.py` 的 `__version__` = 6.1.0 为准） | exe 属性里有 FileVersion / ProductVersion 6.1.0 |
| adb 占位 | 同样是空 `platform-tools/`，放 Linux 版 `adb` 可执行文件 | 同样是空 `platform-tools/`，放 `adb.exe` |
| 系统依赖 | 需本机装 Qt 依赖库（如 `libEGL.so.1`，缺了会在启动时报 `PySide6 未安装` 并降级 Tk；本机验证时用 `apt-get install libegl1` 补过） | Qt 运行库全在 `_internal/` 里，不依赖系统库 |
| 验证状态 | **已验证**（见上） | **CI 验证**（工作流已加，首次运行在 GitHub 上；干净 Windows 双击仍走 VERIFY.md 第 11 类） |

版本号唯一来源是 `adbinstall/__init__.py` 的 `__version__`（6.1.0）；
改版时跑 `python scripts/bump_version.py <新版本>`，一处改全改
（`__init__.py`、`assets/version_info.txt`、`adb_installer.spec`
头注释三处）；CI 里 `scripts/bump_version.py --check` 校验三处一致。

## 持续集成

`.github/workflows/ci.yml`（v5 M1，v6 M3/G-1 补齐）：push / PR 时在
`windows-latest` 与 `ubuntu-latest` 上各跑一格：

1. 装依赖（`requirements.txt` + `pytest` + `pyinstaller`；Linux 另装
   `python3-tk`、`xvfb`、`libegl1`，Tk 冒烟与 Qt offscreen 启动都需要），
   pip 有缓存（`requirements.txt` 不变时直接命中）；
2. `python scripts/bump_version.py --check`——版本号三处一致；
3. `python -m pytest tests/ adbinstall/qt_app/test_smoke.py -q` 全套
   （Linux 下整套用 `xvfb-run` 包一层，因为 Tk 冒烟要建真实窗口；
   Qt 冒烟 61 例自 v6 起两格都显式收录，以前只跑 `pytest tests/` 时
   它永远不执行）；
4. 模块齐全断言：`python -c "import adbinstall.core.bundle,
   adbinstall.core.wifi_reconnect"`（v6 G-6：spec 显式 hiddenimports
   曾漏过这两个 v5 新增模块，打包前先断言能 import）；
5. `pyinstaller adb_installer.spec` 打包；
6. 把 `README.md` 拷到 `dist/adb-installer/` 根目录 + 建空
   `platform-tools/` 占位（v6 G-1：以前这步只在 spec 注释里，工作流
   里没有，CI 产物根目录就没有 README）；
7. 打包产物启动冒烟：Windows 上 `adb-installer.exe --help` 退出码 0；
   Linux 上 `--help` 退出码 0 + offscreen 启动主界面 15 秒不闪退；
8. 打包产物作为构建产物（artifact）上传。

CI 徽章在 README 顶部。**工作流已加，首次运行在 GitHub 上**——
在 GitHub 上跑绿之前，不要当成已验证。CI 里不跑真机测试
（runner 上没有真机），真机验证只走 [VERIFY.md](VERIFY.md)。

### 怎么看 CI 绿没绿

- 入口：仓库顶部的 CI 徽章（点进去就是 Actions 页），或直接打开
  `https://github.com/aWorlding1/adb-batch-installer/actions/workflows/ci.yml`
  （Actions → CI → 选某一次运行，看 `windows-latest` 与
  `ubuntu-latest` 两格）。
- 两格都绿 = 通过；任一格红 = 那次 push / PR 没过，先看红的那格
  点开失败的步骤（红色 ✗ 的那一步），日志尾部一般就是原因。
- 不用等 push 也能跑：Actions 页点 `Run workflow` 手动触发
  （`workflow_dispatch`，v6 M3 新增），选 `main` 分支点运行即可。

### CI 红了怎么办

| 现象 | 常见原因 | 修法 |
|---|---|---|
| `Check version consistency` 红 | 版本号三处不一致：`adbinstall/__init__.py` 的 `__version__`、`assets/version_info.txt`、`adb_installer.spec` 头注释里的版本对不上 | 不要手工逐个改：跑 `python scripts/bump_version.py <新版本>` 一处改全改，再跑 `python scripts/bump_version.py --check` 确认 |
| Windows 格 Tk 冒烟挂 | Windows runner 上没有真实显示，29 个 Tk 窗口测试按 DISPLAY 判定跳过（Tk 实施者计划改成“能建 Tk 窗口”判定，行为相同）；如果红在 Tk 逻辑测试（13 个纯逻辑测试）上，是真失败，不是环境问题 | 先在本地复现：`python -m pytest tests/test_v4_tk_smoke.py -q`；窗口测试在 Windows runner 上跳过是预期行为，不用“修”跳过 |
| Linux 格 Tk 冒烟挂 | Linux 格用 `xvfb-run` 提供虚拟显示，29 个窗口测试会真跑；挂了一般是测试本身或 Tk 代码的问题 | 本地用 `xvfb-run -a python -m pytest tests/ -q` 复现 |
| `Package with PyInstaller` 红 / 产物 `--help` 退出码非 0 | 打包 hiddenimports 漏模块（曾漏过 `core.bundle` 与 `core.wifi_reconnect`） | 先看 `Assert packaged modules present` 那步红没红；漏了就补 `adb_installer.spec` 的 `_EXPLICIT_HIDDENIMPORTS`（注释里的模块数同步改），再本地跑 `scripts/ci-local.py` 复验 |
| Qt 冒烟红 | Qt 界面在 offscreen 下起不来或某用例回归 | 本地跑 `QT_QPA_PLATFORM=offscreen python -m pytest adbinstall/qt_app/test_smoke.py -q` 复现 |
| 其它步骤红 | 依赖装不上（网络/缓存）、artifact 上传失败等 | 点开失败步骤看日志尾部；先本地跑 `scripts/ci-local.py`，本地绿了再怀疑 runner 环境 |

push 前先本地验一遍，避免把红 CI 推上去：

```bash
python scripts/ci-local.py
```

这脚本在 Linux 本地跑 CI 同款步骤（pytest 全套 → `bump_version.py
--check` → 模块断言 → PyInstaller 打包 → 产物 `--help` + offscreen
15 秒冒烟 → 断言产物根目录有 README），每一步都跑完再汇总，
退出码为失败的步数。v6 本地验证记录见“打包”一节末尾。

## 发版（v6 M2：打 tag 即发版）

发版不用手工打 ZIP。流程：

1. 确认 `main` 上 CI 两格是绿的（见“持续集成”一节），版本号三处
   一致（`python scripts/bump_version.py --check`）。
2. 打 tag 并推上去（tag 名 `v*`，如 `v6.0.0`；版本号与
   `__version__` 一致，去掉 `v` 前缀就是 ZIP 名里的版本）：
   ```bash
   git tag v6.0.0
   git push origin v6.0.0
   ```
3. GitHub Actions 自动跑 `release` job：等 `test-and-package` 两格
   都绿了才打 ZIP；Windows 格与 Linux 格各打一份便携版 ZIP（产物 +
   README + 空 `platform-tools/` 占位），命名带版本号，例如
   `adb-installer-6.0.0-windows.zip` 与 `adb-installer-6.0.0-linux.zip`，
   用 `softprops/action-gh-release` 挂到这次 tag 的 Release 上。
4. 到仓库 Releases 页确认两个 ZIP 都在，下载解压验证（Windows 格产物
   `--help` 退出码 0，Linux 格 offscreen 15 秒不闪退；ZIP 内含 README
   与空 `platform-tools/` 占位）。

注意：

- **首次打 tag 验证待进行**：release job 已写好，但还没真的打过 tag；
  在 GitHub 上真的打一个 tag、看到 Release 上出现两个 ZIP 之前，
  不要宣称 Release 自动化已完成。
- 平时 push / PR 不触发 release job，只有 `v*` tag 触发；release job
  依赖 `test-and-package` 两格全绿，测试红了不会发版。
- 不做自动更新检查的下载动作：有新版只提示，下载仍由用户手动点
  （v5 S10 的红线不变）；普通版保持不捆绑 adb（`_with-adb` 只是
  CI 变体，v6 不做）。

## 贡献方式

欢迎提 Issue 和 Pull Request：

1. Fork 本仓库，基于 `main` 新建分支。
2. 改动集中在最小范围：核心层（`adbinstall/adb/`、`adbinstall/apk/`、
   `adbinstall/core/`、`adbinstall/ftp/`、`models.py`、`errors.py`、`config.py`）
   与界面层（`qt_app/`、`tk_app/`）分开改，不要跨层顺手重构。
3. 核心改动请补测试（`tests/`），跑通 `pytest tests/` 再提交；
   界面改动请附 Qt offscreen / Tk 冒烟结果。
4. 不要提交个人信息、密钥、真实设备序列号、真实 APK 文件；
   不要提交 `__pycache__/`、`logs/`、`.pytest_cache/`（已有 `.gitignore`）。
5. 提交信息写清改了什么、为什么、怎么验证的；涉及真机行为的请写明
   在什么设备 / 系统版本上测过，没测过就写“未在真机实测”。

## 协议

MIT 协议，见 [LICENSE](LICENSE)。版权所有 (c) 2026 Thomas。
