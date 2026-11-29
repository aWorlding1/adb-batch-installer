# -*- coding: utf-8 -*-
"""启动分发：``python -m adbinstall`` / ``python run.py``。

两阶段（照搬 winftpx-v2 的做法）：
- (a) import PySide6：失败 = “PySide6 未安装”，打印提示后自动降级 Tk。
- (b) PySide6 能 import 但 Qt 界面本身起不来（Qt 界面未就绪、显示问题等），
  也是运行时失败，同样降级 Tk；两种都失败才给可读报错并退出码 1。

注意：本文件只做分发。核心层（adb/apk/ftp）已全部落地；Tk 界面启动时
会先探核心，缺任何模块即弹框说明并退出，不静默降级。

v4 M5 命令行/静默模式（本文件后半部分）：
- ``python run.py --preset <名> --headless [--log <文件>]``：不打开任何界面，
  直接跑预设，跑完退出并返回退出码；
- ``python run.py --list-presets``：列出现有预设并退出；
- 无任何参数时行为与 v3 完全一致（打开 GUI），不要破坏双击启动。
- 退出码：0 全成功、1 有失败/有跳过、2 预设或设备缺失。
- 安全红线（v4-features.md §4）：静默模式下任何二次确认（卸载、降级、
  卸载重装）一律跳过该任务并记日志，0 执行；缺失的设备/APK 记日志并
  跳过，不静默装错。本模块绝不调用 uninstall / uninstall_and_reinstall，
  且强制 InstallOptions.downgrade=False。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# 退出码（M5 定死）
EXIT_OK = 0        # 全成功
EXIT_FAILED = 1    # 有失败，或有任务被跳过（危险操作/缺失项导致的不完整）
EXIT_MISSING = 2   # 预设不存在，或没有可用的设备/APK（无任务可跑）


def _run_tk() -> int:
    """Tk 降级版。返回 1 表示失败；打印到 stderr，不弹 messagebox
    （Tk 本身失败时可能根本没有可用的 root 窗口）。"""
    try:
        from .tk_app.main_window import run_tk
    except ImportError as exc:
        print(f"Tk 界面也无法启动（{exc}）。", file=sys.stderr)
        return 1
    return run_tk()


def _run_gui(argv) -> int:
    """原 GUI 分发流程（v3 行为，不改）：PySide6 -> Qt，失败降级 Tk。"""
    # --- 阶段 (a)：PySide6 是否存在 --------------------------------------
    try:
        from PySide6.QtWidgets import QApplication  # noqa: F401
        from .qt_app.main_window import MainWindow  # noqa: F401
    except ImportError as exc:
        print("未安装 PySide6，正在用 Tk 模式运行，界面较简单"
              "（pip install PySide6 可获得完整版）。", flush=True)
        print(f"（原因：{exc}）", flush=True)
        return _run_tk()

    # --- 阶段 (b)：Qt 界面能否构造 -----------------------------------------
    try:
        app = QApplication(sys.argv if argv is None else argv)
        window = MainWindow()
        window.show()
    except Exception as exc:  # noqa: BLE001 - Qt 失败即降级 Tk
        print(f"Qt 界面启动失败（{exc}），正在用 Tk 模式运行，界面较简单"
              "（pip install PySide6 可获得完整版）。", flush=True)
        return _run_tk()

    try:
        return app.exec()
    except Exception as exc:  # noqa: BLE001
        print(f"Qt 主循环异常退出（{exc}），正在用 Tk 模式运行。", flush=True)
        return _run_tk()


# ---------------------------------------------------------------------------
# M5：命令行 / 静默模式
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """CLI 参数表（--help 显示的全部参数）。"""
    p = argparse.ArgumentParser(
        prog="run.py",
        description="ADB 批量安装工具 v4：无参数打开图形界面；"
                    "--preset + --headless 静默跑预设，不打开任何界面。",
        epilog="退出码：0 全成功；1 有失败或有任务被跳过；2 预设或设备缺失。"
               "静默模式下卸载、降级、卸载重装一律跳过该任务并记日志，绝不执行。"
               "例：python run.py --preset 门店标配 --headless "
               "--log logs/headless.log")
    p.add_argument("--preset", metavar="NAME",
                   help="要运行的预设名（与图形界面共用同一份 presets.json）。"
                        "必须与 --headless 一起用。")
    p.add_argument("--headless", action="store_true",
                   help="静默模式：不打开任何界面，直接跑 --preset 指定的预设，"
                        "跑完退出。必须与 --preset 一起用。")
    p.add_argument("--log", metavar="FILE", dest="log",
                   help="静默运行日志写到该文件。缺省时写 logs/ 下按时间命名的文件"
                        "（logs/headless-YYYYMMDD_HHMMSS.log）。"
                        "日志含人可读汇总：成功/失败/跳过数与失败原因。")
    p.add_argument("--list-presets", action="store_true",
                   help="列出全部预设名（每行一个）并退出，不运行、不开界面。")
    return p


def _default_log_path() -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logs = Path(__file__).resolve().parents[1] / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / f"headless-{stamp}.log"


class _HeadlessLog:
    """静默日志：同时写文件与 stdout（批处理里直接看得到），行行可读。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("w", encoding="utf-8")
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {text}"
        self.lines.append(line)
        print(line, flush=True)
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:  # noqa: BLE001
            pass


def _default_device_source():
    """默认设备来源：核心 DeviceManager.refresh()（adb devices + 属性）。"""
    from .core.device_manager import DeviceManager
    return DeviceManager().refresh()


def _default_apk_parser(path: str):
    """默认 APK 解析：核心 parse_apk。"""
    from .apk.parser import parse_apk
    return parse_apk(path)


def _default_installed_version_fn(device_id: str, package: str):
    """默认已装版本查询：AdbClient.get_installed_version。查不到返回 (None, None)。"""
    from .adb.client import AdbClient
    try:
        return AdbClient().get_installed_version(device_id, package)
    except Exception:  # noqa: BLE001 - 查不到按“未知”处理，不拦安装
        return None, None


def _default_engine_factory(options, preset_mode: str, history_store):
    """默认引擎：与 GUI 同一套核心引擎（InstallEngine + FtpPushEngine
    之上的 BatchEngine），不另写引擎。history_store 由调用方传入。"""
    from .adb.locator import find_adb
    from .config import SettingsStore
    from .core.batch_engine import BatchEngine
    from .core.ftp_engine import FtpPushEngine
    from .core.install_engine import InstallEngine
    from .ftp.endpoints import load_endpoints

    adb_path = find_adb()
    if not adb_path:
        raise FileNotFoundError("未找到 adb（请安装 platform-tools 或在设置里指定 adb 路径）")
    settings = SettingsStore().load()
    endpoints = load_endpoints(settings.ftp_endpoints or {})
    adb_engine = InstallEngine(adb_path, options, history_store=None)
    ftp_engine = FtpPushEngine(
        endpoints=endpoints,
        ftp_parallel=int(getattr(settings, "ftp_concurrency", 3) or 3),
        speed_limit_mbps=float(getattr(settings, "ftp_speed_limit_mbps", 0.0) or 0.0),
        history_store=None)
    # 历史只记一条合并记录（与 Qt 适配器 make_batch_engine 同口径）：
    # 子引擎 history_store 置空，BatchEngine 统一记。
    return BatchEngine(adb_engine, ftp_engine, history_store=history_store)


def _install_options_from_preset(preset_options: dict):
    """预设选项 -> 核心 InstallOptions。键名与 Qt _run_options 一致
    （replace/grant/downgrade/test/launch + 并发）。

    安全红线：downgrade 在静默模式下强制 False——即使预设里开了，
    引擎也不会执行降级安装；真正需要降级的任务由调用方事先跳过。
    """
    from .core.install_engine import InstallOptions
    opts = dict(preset_options or {})
    return InstallOptions(
        replace=bool(opts.get("replace", True)),
        grant=bool(opts.get("grant", True)),
        downgrade=False,  # 静默模式强制关闭，见模块 docstring
        test_only=bool(opts.get("test", opts.get("test_only", False))),
        launch_after=bool(opts.get("launch", opts.get("launch_after", False))),
        usb_concurrency=int(opts.get("usb_concurrency", 4) or 4),
        wifi_concurrency=int(opts.get("wifi_concurrency", 2) or 2),
        global_concurrency=int(opts.get("global_concurrency", 8) or 8),
    )


def _mode_arg(preset_mode: str):
    """预设 mode 字符串 -> build_tasks 的 mode 参数。

    build_tasks 只认 InstallMode 枚举（传字符串会被当成 mixed 按设备分流），
    所以 "ADB"/"FTP" 在这里转枚举，"mixed" 转 None；Qt 适配器同款转换。
    """
    from .models import InstallMode
    m = str(preset_mode or "mixed").strip().upper()
    if m in ("ADB", "FTP"):
        return InstallMode(m)
    return None


def run_headless(preset_name: str, log_path: Path | str | None = None, *,
                 preset_store=None, device_source=None, apk_parser=None,
                 engine_factory=None, installed_version_fn=None,
                 history_store=None) -> int:
    """静默跑一个预设。返回退出码 0/1/2。

    可注入依赖（测试用 fake 引擎/monkeypatch，不依赖真机真 adb）：
    preset_store（默认核心 PresetStore，与 GUI 同一份 presets.json）、
    device_source（默认 DeviceManager.refresh）、apk_parser（默认 parse_apk）、
    engine_factory(options, preset_mode, history_store) -> BatchEngine、
    installed_version_fn(device_id, package) -> (version_name, version_code)、
    history_store（默认核心 HistoryStore，None 则不记历史——测试用）。
    """
    from .core.history import HistoryStore
    from .core.install_engine import build_tasks
    from .core.presets import PresetStore
    from .models import DeviceStatus, InstallStatus

    log = _HeadlessLog(Path(log_path) if log_path else _default_log_path())
    try:
        log.write(f"静默模式开始：预设={preset_name!r}，日志={log.path}")
        log.write("安全红线：静默模式不执行卸载、降级、卸载重装；"
                  "缺失的设备/APK 只记日志并跳过，绝不静默装错。")
        store = preset_store if preset_store is not None else PresetStore()
        preset = store.get(preset_name)
        if preset is None:
            log.write(f"错误：预设不存在：{preset_name!r}。"
                      f"现有预设：{', '.join(store.list_names()) or '（无）'}")
            log.write("汇总：成功 0，失败 0，跳过 0（预设缺失）")
            return EXIT_MISSING

        downgrade_requested = bool((preset.options or {}).get("downgrade", False))
        if downgrade_requested:
            log.write("注意：预设要求降级安装（downgrade=True），"
                      "静默模式下不执行降级；需要降级的任务将被跳过。")

        # -- 设备发现 ------------------------------------------------------
        try:
            devices = (device_source() if device_source is not None
                       else _default_device_source())
        except Exception as exc:  # noqa: BLE001 - adb 不可用即设备缺失
            log.write(f"错误：无法获取设备列表（adb 不可用？）：{exc}")
            log.write("汇总：成功 0，失败 0，跳过 0（设备缺失）")
            return EXIT_MISSING
        online = [d for d in (devices or [])
                  if d.is_online or d.status == DeviceStatus.ONLINE]
        if not online:
            log.write(f"错误：没有在线设备（共发现 {len(devices or [])} 台，"
                      "在线 0 台）。请接好设备并确认已授权。")
            log.write("汇总：成功 0，失败 0，跳过 0（设备缺失）")
            return EXIT_MISSING
        log.write(f"发现在线设备 {len(online)} 台："
                  + "、".join(f"{d.display_name}（{d.id}）" for d in online))

        # -- APK 解析（只解析预设路径上真实存在的文件） ----------------------
        parser = apk_parser if apk_parser is not None else _default_apk_parser
        apks, missing_apk_paths = [], []
        for want in preset.apks:
            if want.path and Path(want.path).is_file():
                apks.append(parser(want.path))
            else:
                missing_apk_paths.append(want)
        for want in missing_apk_paths:
            log.write(f"缺失 APK：包 {want.package_name or '?'}"
                      f"（版本码 {want.version_code}），"
                      f"文件不存在：{want.path or '（无路径）'}，已跳过。")

        # -- 预设解析（统一核心 resolve，与 GUI 同一套匹配规则） ------------
        result = store.resolve(preset, online, apks)
        for want in result["missing_devices"]:
            tag = "（备注歧义，未匹配）" if getattr(want, "ambiguous", False) else ""
            log.write(f"缺失设备：{want.device_id or want.remark or '?'}{tag}，已跳过。")
        for want in result["missing_apks"]:
            log.write(f"缺失 APK：包 {want.package_name or '?'}"
                      f"（版本码 {want.version_code}），未在预设路径找到，已跳过。")
        devices_ok = result["devices"]
        apks_ok = result["apks"]
        if not devices_ok or not apks_ok:
            log.write(f"错误：可跑的设备 {len(devices_ok)} 台、APK {len(apks_ok)} 个，"
                      "无任务可跑（预设或设备缺失）。")
            log.write("汇总：成功 0，失败 0，跳过 "
                      f"{len(result['missing_devices']) + len(result['missing_apks'])}"
                      "（缺失项）")
            return EXIT_MISSING
        for d in devices_ok:
            d.is_selected = True
        for a in apks_ok:
            a.is_selected = True

        # -- 危险操作预检：需要降级的任务跳过（0 执行） ----------------------
        check_fn = (installed_version_fn if installed_version_fn is not None
                    else _default_installed_version_fn)
        dangerous_skips: list[str] = []
        tasks = build_tasks(devices_ok, apks_ok, _mode_arg(preset.mode))
        runnable = []
        for t in tasks:
            if (downgrade_requested and t.apk is not None
                    and t.apk.package_name and t.apk.version_code is not None):
                try:
                    _vn, vc = check_fn(t.device.id, t.apk.package_name)
                except Exception:  # noqa: BLE001 - 查不到按未知处理
                    vc = None
                if vc is not None and vc > t.apk.version_code:
                    t.status = InstallStatus.SKIPPED
                    t.message = (f"需要降级安装（设备上版本码 {vc} > "
                                 f"要装的 {t.apk.version_code}），静默模式跳过")
                    dangerous_skips.append(
                        f"{t.device.display_name} / "
                        f"{t.apk.package_name}：{t.message}")
                    log.write(f"跳过（降级）：{t.device.display_name}（{t.device.id}）"
                              f" / {t.apk.package_name}：{t.message}")
                    continue
            runnable.append(t)
        if not runnable:
            if dangerous_skips:
                log.write(f"汇总：成功 0，失败 0，跳过 {len(dangerous_skips)}"
                          "（全部因需降级而跳过，0 执行）")
                return EXIT_FAILED
            log.write("汇总：成功 0，失败 0，跳过 0（无任务可跑）")
            return EXIT_MISSING

        # -- 跑同一套核心引擎 ----------------------------------------------
        options = _install_options_from_preset(preset.options)
        store_hist = (history_store if history_store is not None
                      else HistoryStore())
        factory = engine_factory if engine_factory is not None \
            else _default_engine_factory
        engine = factory(options, preset.mode, store_hist)
        log.write(f"开始安装：{len(runnable)} 个任务（预设模式 {preset.mode}）…")
        try:
            # BatchEngine.run 接受 preset_name，历史记录归属到预设；
            # 注入的旧版假引擎不接受该参数时回落为不带参调用。
            summary = engine.run(runnable, preset_name=preset_name)
        except TypeError:
            summary = engine.run(runnable)
        all_tasks = list(getattr(engine, "tasks", runnable))

        # -- 人可读汇总 ------------------------------------------------------
        failed_reasons = []
        for t in all_tasks:
            dev = t.device.display_name if t.device else "?"
            pkg = t.apk.package_name if t.apk else "?"
            if t.status == InstallStatus.FAILED:
                failed_reasons.append(f"{dev} / {pkg}：{t.message or '失败（无原因）'}")
            elif t.status == InstallStatus.SKIPPED:
                failed_reasons.append(f"{dev} / {pkg}：跳过（{t.message or '无原因'}）")
        log.write(f"汇总：共 {summary.total} 个任务，成功 {summary.success}，"
                  f"已推送 {summary.pushed}，失败 {summary.failed}，"
                  f"跳过 {summary.skipped + len(dangerous_skips)}"
                  f"（含静默跳过降级 {len(dangerous_skips)} 个），"
                  f"核对一致 {summary.verified}，核对不符 {summary.mismatch}，"
                  f"未校验 {summary.unverified}，耗时 {summary.duration:.1f} 秒。")
        for line in failed_reasons:
            log.write(f"失败/跳过：{line}")
        for line in dangerous_skips:
            log.write(f"危险跳过（0 执行）：{line}")
        if result["missing_devices"] or result["missing_apks"]:
            log.write(f"缺失项：设备 {len(result['missing_devices'])} 个、"
                      f"APK {len(result['missing_apks']) + len(missing_apk_paths)} 个，"
                      "已记日志并跳过。")
        log.write(f"静默模式结束：预设={preset_name!r}。")

        if (summary.failed > 0 or summary.skipped > 0 or dangerous_skips
                or result["missing_devices"] or result["missing_apks"]
                or missing_apk_paths):
            return EXIT_FAILED
        return EXIT_OK
    finally:
        log.close()


def _list_presets(preset_store=None) -> int:
    from .core.presets import PresetStore
    store = preset_store if preset_store is not None else PresetStore()
    names = store.list_names()
    if not names:
        print("没有预设。")
    else:
        for name in names:
            print(name)
    return EXIT_OK


def main(argv=None) -> int:
    cli_argv = sys.argv[1:] if argv is None else list(argv)
    if not cli_argv:
        # 无任何参数：行为与 v3 完全一致（打开 GUI），不破坏双击启动。
        return _run_gui(argv)

    parser = build_parser()
    args = parser.parse_args(cli_argv)

    if args.list_presets:
        return _list_presets()

    if args.headless or args.preset is not None or args.log is not None:
        if not args.headless:
            print("错误：--preset/--log 必须与 --headless 一起用。", file=sys.stderr)
            parser.print_usage(sys.stderr)
            return EXIT_MISSING
        if not args.preset:
            print("错误：--headless 必须指定 --preset <预设名>。", file=sys.stderr)
            parser.print_usage(sys.stderr)
            return EXIT_MISSING
        return run_headless(args.preset, log_path=args.log)

    return _run_gui(argv)


if __name__ == "__main__":
    raise SystemExit(main())
