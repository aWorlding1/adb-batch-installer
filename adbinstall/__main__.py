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
        description="ADB 批量安装工具 v6：无参数打开图形界面；"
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
                   help="列出全部预设名（每行一个，含 FTP 设备的预设会标注）并退出，"
                        "不运行、不开界面。")
    p.add_argument("--export-presets", metavar="FILE",
                   help="把预设与历史导出成一个 json 文件（不含密码）并退出，"
                        "换电脑时用 --import-presets 导回。")
    p.add_argument("--import-presets", metavar="FILE",
                   help="从 --export-presets 导出的 json 文件导入预设与历史"
                        "（损坏文件会明确报错并退出码 2）。")
    p.add_argument("--dry-run", action="store_true",
                   help="v6 M9 预演：配合 --preset，只解析、匹配与预检"
                        "（空间/版本/签名），打印“可安装/跳过/失败”三类清单后"
                        "退出，0 安装 0 传输。退出码与 --headless 同口径："
                        "0 全可装、1 有跳过或失败、2 预设缺失。")
    p.add_argument("--check-preset", metavar="NAME",
                   help="v6 M9：只校验预设能不能跑（预设文件格式 + APK 解析），"
                        "不装不传；坏预设退出码 2 且报错说清哪一项坏。"
                        "无真机时只校验 APK 解析与预设文件格式。")
    p.add_argument("--report", metavar="FILE",
                   help="v6 S9：与 --headless 一起用，跑完写一份与 GUI 一致的"
                        " HTML 汇总报告到该路径（复用 export_html）。")
    p.add_argument("--selftest-scan", metavar="N", type=int,
                   help=argparse.SUPPRESS)  # v6 M10 隐藏自测：跑 N 次扫描后打印 OK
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


def _default_device_source(settings=None):
    """默认设备来源：核心 DeviceManager.refresh()（adb devices + 属性）
    + 设置里的 FTP 端点（按端点表直连，不走扫描）。

    v5 M7：静默模式的设备发现除 ADB 外再接 FTP 端点；v5 P1-2：
    返回前调 apply_groups_to_devices() 回填分组（refresh() 出来的
    DeviceInfo.groups 默认全是 []，不回填则分组预设一个都匹配不到）。
    adb 刷新失败时不直接抛错——先返回 FTP 端点设备（adb 缺失由引擎
    工厂报人话，见 P2-11），一个来源都拿不到时返回空列表。
    """
    from .config import SettingsStore
    from .core.device_manager import DeviceManager
    from .core.groups import apply_groups_to_devices
    from .ftp.endpoints import load_endpoints
    from .models import ConnectionType, DeviceInfo, DeviceStatus

    if settings is None:
        try:
            settings = SettingsStore().load()
        except Exception:  # noqa: BLE001 - 设置读不到用默认设置
            settings = None
    devices: list[DeviceInfo] = []
    try:
        devices = list(DeviceManager().refresh())
    except Exception as exc:  # noqa: BLE001 - adb 不可用时只走 FTP 端点
        print(f"ADB 设备刷新失败（{exc}），只用 FTP 端点继续。", flush=True)
    if settings is not None:
        apply_groups_to_devices(settings, devices)
        endpoints = load_endpoints(settings.ftp_endpoints or {})
        have = {d.id for d in devices}
        for key, ep in endpoints.items():
            if key in have:
                continue
            devices.append(DeviceInfo(
                id=key, connection_type=ConnectionType.FTP_ONLY,
                model=ep.remark or ep.host,
                status=DeviceStatus.ONLINE, is_online=True,
                ftp_endpoint_key=key, remark=ep.remark or "",
                wifi_ip=ep.host))
    return devices


def _default_apk_parser(path: str):
    """默认 APK 解析：核心 parse_apk。"""
    from .apk.parser import parse_apk
    return parse_apk(path)


def _default_installed_version_fn(device_id: str, package: str):
    """默认已装版本查询：AdbClient.get_installed_version。查不到返回 (None, None)。

    v5 P2-13：多个任务共用一个 AdbClient（函数属性上缓存），不再每任务
    新建一个客户端（N 个任务即 N 次建客户端，纯性能浪费）。
    """
    from .adb.client import AdbClient
    client = getattr(_default_installed_version_fn, "_client", None)
    if client is None:
        client = AdbClient()
        _default_installed_version_fn._client = client  # noqa: SLF001 - 刻意复用
    try:
        return client.get_installed_version(device_id, package)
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
        history_store=None,
        # v5 M4/M6：FTP 重传开关与扫描端口列表取设置（默认开 / [2121, 21]）。
        auto_retry_failed=bool(getattr(settings, "auto_retry_failed", True)),
        ftp_scan_ports=list(getattr(settings, "ftp_scan_ports", None) or [2121, 21]))
    # 历史只记一条合并记录（与 Qt 适配器 make_batch_engine 同口径）：
    # 子引擎 history_store 置空，BatchEngine 统一记。
    return BatchEngine(adb_engine, ftp_engine, history_store=history_store)


def _install_options_from_preset(preset_options: dict, settings=None):
    """预设选项 -> 核心 InstallOptions。键名与 Qt _run_options 一致
    （replace/grant/downgrade/test/launch + 并发）。

    安全红线：downgrade 在静默模式下强制 False——即使预设里开了，
    引擎也不会执行降级安装；真正需要降级的任务由调用方事先跳过。

    v5 M4/M5：auto_retry_failed / timeout_multiplier 取设置
    （预设里没有这两个键时用设置值，默认开 / 1×）。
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
        auto_retry_failed=bool(opts.get(
            "auto_retry_failed",
            getattr(settings, "auto_retry_failed", True)
            if settings is not None else True)),
        timeout_multiplier=float(opts.get(
            "timeout_multiplier",
            getattr(settings, "timeout_multiplier", 1.0)
            if settings is not None else 1.0)),
        # v6 M8：并发模式（auto/manual）取设置，默认手动；预设里也可覆盖。
        concurrency_mode=str(opts.get(
            "concurrency_mode",
            getattr(settings, "concurrency_mode", "manual")
            if settings is not None else "manual") or "manual"),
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
                 history_store=None, report_path: Path | str | None = None
                 ) -> int:
    """静默跑一个预设。返回退出码 0/1/2。

    可注入依赖（测试用 fake 引擎/monkeypatch，不依赖真机真 adb）：
    preset_store（默认核心 PresetStore，与 GUI 同一份 presets.json）、
    device_source（默认 DeviceManager.refresh）、apk_parser（默认 parse_apk）、
    engine_factory(options, preset_mode, history_store) -> BatchEngine、
    installed_version_fn(device_id, package) -> (version_name, version_code)、
    history_store（默认核心 HistoryStore）。

    v6 S9：report_path 非空时跑完写一份与 GUI 一致的 HTML 汇总
    （复用 export_html），写失败只记日志，不改退出码。

    v5 P2-12：历史只记一条合并记录——工厂拿到 history_store=None（子引擎
    不记），本函数跑完后把可跑任务终态 + 静默跳过的降级任务一起重算汇总
    再记一次；全跳过的情形也记一条（全跳过、0 执行）。
    """
    from .config import SettingsStore
    from .core.batch_engine import summarize_by_mode, summarize_tasks
    from .core.groups import apply_groups_to_devices
    from .core.history import HistoryStore, build_run_record
    from .core.install_engine import build_tasks
    from .core.presets import PresetStore
    from .models import DeviceStatus, InstallMode, InstallStatus, RunSummary

    # v5 P2-11：日志路径不可写时给人话 + 干净退出码 2，不抛 traceback。
    log = None
    try:
        log = _HeadlessLog(Path(log_path) if log_path else _default_log_path())
    except OSError as exc:
        print(f"错误：日志文件写不进去（{exc}）。"
              "请换个 --log 路径或检查目录权限。", file=sys.stderr)
        return EXIT_MISSING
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
        try:
            settings = SettingsStore().load()
        except Exception:  # noqa: BLE001 - 设置读不到用默认设置继续
            settings = None
        store_hist = (history_store if history_store is not None
                      else HistoryStore())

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
        # v5 P1-2：resolve 前回填分组（注入的 device_source 出来的设备
        # groups 也是空的，不回填则分组预设一个都匹配不到）。
        if settings is not None:
            try:
                apply_groups_to_devices(settings, devices or [])
            except Exception as exc:  # noqa: BLE001 - 回填失败不拦本次运行
                log.write(f"警告：分组回填失败（{exc}），分组预设可能匹配不到。")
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

        # v5 S1：装前同包签名不一致只警告、不硬拦（文案写进静默日志）。
        try:
            from .apk.signature import check_signature_conflicts
            for warn in check_signature_conflicts(apks):
                log.write(f"警告（签名不一致）：{warn}")
        except Exception:  # noqa: BLE001 - 签名检查失败不拦本次运行
            pass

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
            # v5 P2-12：全跳过也记一条合并历史（total 含跳过任务，数字自洽）。
            try:
                mode = _mode_arg(preset.mode) or InstallMode.ADB
                skipped_summary = RunSummary(
                    mode=mode, total=len(tasks),
                    skipped=len(dangerous_skips),
                    started_at=time.time(), ended_at=time.time())
                store_hist.record_run(build_run_record(
                    skipped_summary, tasks, preset_name=preset_name))
            except Exception:  # noqa: BLE001 - 历史写失败不改退出码
                log.write("警告：历史记录写入失败（不影响本次结果）。")
            # v5 P2-10：有缺失项时返回 2（不是 1），与“部分缺失”口径一致。
            if (result["missing_devices"] or result["missing_apks"]
                    or missing_apk_paths):
                log.write(f"汇总：成功 0，失败 0，跳过 {len(dangerous_skips)}"
                          "（另有设备/APK 缺失）")
                return EXIT_MISSING
            if dangerous_skips:
                log.write(f"汇总：成功 0，失败 0，跳过 {len(dangerous_skips)}"
                          "（全部因需降级而跳过，0 执行）")
                return EXIT_FAILED
            log.write("汇总：成功 0，失败 0，跳过 0（无任务可跑）")
            return EXIT_MISSING

        # -- 跑同一套核心引擎 ----------------------------------------------
        options = _install_options_from_preset(preset.options, settings)
        factory = engine_factory if engine_factory is not None \
            else _default_engine_factory
        try:
            # v5 P2-12：工厂拿 history_store=None——历史由本函数跑完后
            # 统一记一条合并记录，子引擎/批次引擎不再各自记。
            engine = factory(options, preset.mode, None)
        except FileNotFoundError as exc:
            # v5 P2-11：缺 adb 时给人话 + 干净退出码 2，不抛 traceback。
            log.write(f"错误：{exc}")
            log.write("汇总：成功 0，失败 0，跳过 0（adb 缺失）")
            return EXIT_MISSING
        log.write(f"开始安装：{len(runnable)} 个任务（预设模式 {preset.mode}）…")
        try:
            # BatchEngine.run 接受 preset_name，历史记录归属到预设；
            # 注入的旧版假引擎不接受该参数时回落为不带参调用。
            summary = engine.run(runnable, preset_name=preset_name)
        except TypeError:
            summary = engine.run(runnable)
        except FileNotFoundError as exc:
            # v5 P2-11：跑起来才发现缺 adb 同样给人话 + 退出码 2。
            log.write(f"错误：{exc}")
            log.write("汇总：成功 0，失败 0，跳过 0（adb 缺失）")
            return EXIT_MISSING
        all_tasks = list(getattr(engine, "tasks", runnable))
        # v5 P2-12：合并汇总——可跑任务终态 + 静默跳过的降级任务一起重算，
        # 历史只记这一条合并记录（total = 成功+已推送+失败+跳过+未校验）。
        _seen_ids = {id(t) for t in all_tasks}
        merged_tasks = all_tasks + [t for t in tasks
                                    if id(t) not in _seen_ids]
        # v6 S9：危险跳过进 BatchEngine.tasks，从而进历史记录与 --report
        # 报告（之前 engine.tasks 只有可跑任务，降级跳过只在日志里）。
        try:
            engine.tasks = merged_tasks
        except Exception:  # noqa: BLE001 - 假引擎没 tasks 属性时跳过
            pass
        counts = summarize_tasks(merged_tasks)
        summary.total = counts["total"]
        summary.success = counts["success"]
        summary.pushed = counts["pushed"]
        summary.failed = counts["failed"]
        summary.skipped = counts["skipped"]
        summary.unverified = counts["unverified"]
        summary.verified = counts["verified"]
        summary.mismatch = counts["mismatch"]
        summary.by_mode = summarize_by_mode(merged_tasks)
        try:
            store_hist.record_run(build_run_record(
                summary, merged_tasks, preset_name=preset_name))
        except Exception:  # noqa: BLE001 - 历史写失败不改退出码
            log.write("警告：历史记录写入失败（不影响本次结果）。")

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
                  # v6 新 P2-18：直接用重算后的 summary.skipped——降级跳过
                  # 已在 merged_tasks 里重算进去了，再加 len(dangerous_skips)
                  # 会把同一批任务数两遍。
                  f"跳过 {summary.skipped}"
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
        # v6 S9：--report 指定的 HTML 汇总（与 GUI 一致，复用 export_html）。
        if report_path:
            try:
                from .core.export import export_html
                out = export_html(merged_tasks, report_path, summary=summary)
                log.write(f"已写 HTML 汇总报告：{out}")
            except Exception as exc:  # noqa: BLE001 - 报告写失败不改退出码
                log.write(f"警告：HTML 报告写失败（{exc}），不影响本次结果。")

        # v5 P2-10：部分缺失返回 2（不是 1），与设计表一致——哪怕有的任务
        # 跑成功了，只要有设备/APK 缺失就返回 2。
        if (result["missing_devices"] or result["missing_apks"]
                or missing_apk_paths):
            return EXIT_MISSING
        if summary.failed > 0 or summary.skipped > 0 or dangerous_skips:
            return EXIT_FAILED
        return EXIT_OK
    finally:
        if log is not None:
            log.close()


def _dry_run(preset_name: str, *, preset_store=None, device_source=None,
             apk_parser=None, settings=None) -> int:
    """v6 M9 预演：只解析、匹配与预检（空间/版本/签名），不装不传。

    打印“可安装/跳过/失败”三类清单后退出。退出码与 --headless 同口径：
    2 预设缺失、1 有跳过或失败、0 全可装。
    可注入依赖（测试用，不依赖真机真 adb）。
    """
    from .config import SettingsStore
    from .core.dryrun import plan_run
    from .core.presets import PresetStore
    from .models import DeviceStatus

    if settings is None:
        try:
            settings = SettingsStore().load()
        except Exception:  # noqa: BLE001 - 设置读不到用默认设置
            settings = None
    store = preset_store if preset_store is not None else PresetStore()
    preset = store.get(preset_name)
    if preset is None:
        print(f"错误：预设不存在：{preset_name!r}。"
              f"现有预设：{', '.join(store.list_names()) or '（无）'}",
              file=sys.stderr)
        return EXIT_MISSING
    try:
        devices = (device_source() if device_source is not None
                   else _default_device_source(settings))
    except Exception as exc:  # noqa: BLE001 - adb 不可用即设备缺失
        print(f"错误：无法获取设备列表（adb 不可用？）：{exc}", file=sys.stderr)
        return EXIT_MISSING
    online = [d for d in (devices or [])
              if d.is_online or d.status == DeviceStatus.ONLINE]
    parser = apk_parser if apk_parser is not None else _default_apk_parser
    apks = []
    for want in preset.apks:
        if want.path and Path(want.path).is_file():
            apks.append(parser(want.path))
    plan = plan_run(preset, online, apks, settings)
    for label, key in (("可安装", "install"), ("跳过", "skip"),
                       ("失败", "fail")):
        items = plan.get(key) or []
        print(f"【{label}】{len(items)} 个")
        for item in items:
            print(f"  {item.get('device')} / {item.get('apk')}："
                  f"{item.get('reason')}")
    print(f"预演完成：可安装 {len(plan.get('install') or [])}，"
          f"跳过 {len(plan.get('skip') or [])}，"
          f"失败 {len(plan.get('fail') or [])}（0 安装 0 传输）。")
    if plan.get("fail") or plan.get("skip"):
        return EXIT_FAILED
    return EXIT_OK


def _check_preset(preset_name: str, *, preset_store=None, apk_parser=None,
                  settings=None) -> int:
    """v6 M9：只校验预设能不能跑（预设文件格式 + APK 解析），不装不传。

    坏预设退出码 2 且报错说清哪一项坏；无真机时只校验 APK 解析与预设文件
    格式（不要求设备在线）。可注入依赖（测试用）。
    """
    from .core.presets import PresetStore

    store = preset_store if preset_store is not None else PresetStore()
    preset = store.get(preset_name)
    if preset is None:
        print(f"错误：预设不存在：{preset_name!r}。"
              f"现有预设：{', '.join(store.list_names()) or '（无）'}",
              file=sys.stderr)
        return EXIT_MISSING
    problems: list[str] = []
    if not (preset.devices or []):
        problems.append("预设没有设备（devices 为空）")
    if not (preset.apks or []):
        problems.append("预设没有 APK（apks 为空）")
    mode = str(getattr(preset.mode, "value", preset.mode) or "").strip().upper()
    if mode not in ("ADB", "FTP", "MIXED"):
        problems.append(f"预设模式无效：{preset.mode!r}（应为 ADB/FTP/mixed）")
    for want in (preset.apks or []):
        if not want.path:
            problems.append(
                f"APK 缺路径：包 {want.package_name or '?'}"
                f"（版本码 {want.version_code}）没有记录文件路径")
            continue
        if not Path(want.path).is_file():
            problems.append(f"APK 文件不存在：{want.path}")
            continue
        parser = apk_parser if apk_parser is not None else _default_apk_parser
        try:
            apk = parser(want.path)
        except Exception as exc:  # noqa: BLE001 - 解析抛错也算坏项
            problems.append(f"APK 解析失败：{want.path}（{exc}）")
            continue
        from .models import ParseStatus
        if apk.parse_status == ParseStatus.FAILED:
            problems.append(
                f"APK 解析失败：{want.path}"
                f"（{apk.parse_error or '无法解析'}）")
    for want in (preset.devices or []):
        if not (want.device_id or want.remark):
            problems.append("设备缺标识：既无 device_id 也无备注，无法匹配")
    if problems:
        print(f"预设 {preset_name!r} 校验失败，共 {len(problems)} 项：")
        for p in problems:
            print(f"  - {p}")
        return EXIT_MISSING
    print(f"预设 {preset_name!r} 可用：{len(preset.devices or [])} 台设备目标、"
          f"{len(preset.apks or [])} 个 APK（只校验了格式与 APK 解析，未装机）。")
    return EXIT_OK


def _selftest_scan(n: int) -> int:
    """v6 M10 隐藏自测：对 127.0.0.1/32 做 N 次 scan_subnet +
    N 次 scan_with_cache，跑完打印 OK 退出 0。

    段错误时进程直接死，测试按退出码判定（不用断言也能发现）。
    127.0.0.1/32 只有一个地址，探针几乎立即失败，N=50 也很快。
    """
    import tempfile
    import time

    from .ftp.scanner import ScanCache, scan_subnet, scan_with_cache

    if n is None or n <= 0:
        n = 50
    start = time.monotonic()
    for _ in range(n):
        scan_subnet("127.0.0.1/32")
    with tempfile.TemporaryDirectory(prefix="adbinstall-scan-selftest-") as td:
        cache = ScanCache(cache_file=Path(td) / "scan.json")
        for _ in range(n):
            scan_with_cache("127.0.0.1/32", cache)
    elapsed = time.monotonic() - start
    print(f"OK：{n} 次 scan_subnet + {n} 次 scan_with_cache，"
          f"耗时 {elapsed:.2f} 秒")
    return EXIT_OK


def _list_presets(preset_store=None) -> int:
    from .core.presets import PresetStore
    store = preset_store if preset_store is not None else PresetStore()
    names = store.list_names()
    if not names:
        print("没有预设。")
    else:
        # v5 M7：标出哪些预设含 FTP 设备（模式 FTP，或设备在端点表里）。
        try:
            from .config import SettingsStore
            from .ftp.endpoints import load_endpoints
            endpoints = load_endpoints(
                SettingsStore().load().ftp_endpoints or {})
        except Exception:  # noqa: BLE001 - 端点表读不到就不标注
            endpoints = {}
        for name in names:
            mark = ""
            try:
                preset = store.get(name)
            except Exception:  # noqa: BLE001
                preset = None
            if preset is not None:
                mode = getattr(preset.mode, "value", preset.mode)
                dev_ids = [getattr(w, "device_id", "") or ""
                           for w in (preset.devices or [])]
                if (str(mode).upper() == "FTP"
                        or any(d in endpoints for d in dev_ids)):
                    mark = "（含 FTP 设备）"
            print(f"{name}{mark}")
    return EXIT_OK


def _export_presets(path: str) -> int:
    """v5 S5：预设 + 历史导出成一个 json 文件（不含密码）。"""
    from .config import SettingsStore
    from .core.bundle import export_bundle
    from .core.history import HistoryStore
    from .core.presets import PresetStore
    store, hist = PresetStore(), HistoryStore()
    try:
        settings = SettingsStore().load()
    except Exception:  # noqa: BLE001 - 设置读不到就不带设置快照
        settings = None
    try:
        out = export_bundle(path, presets=store,
                            history_runs=hist.list_runs(),
                            settings=settings)
    except OSError as exc:
        print(f"错误：导出文件写不进去（{exc}）。"
              "请换个路径或检查目录权限。", file=sys.stderr)
        return EXIT_MISSING
    print(f"已导出：预设 {len(store.list_names())} 个、"
          f"历史 {len(hist.list_runs())} 条 → {out}")
    return EXIT_OK


def _import_presets(path: str) -> int:
    """v5 S5：从导出的 json 文件导入预设 + 历史。损坏文件明确报错、退出码 2。"""
    from .core.bundle import import_bundle
    from .core.history import HistoryStore
    from .core.presets import PresetStore
    try:
        result = import_bundle(path, preset_store=PresetStore(),
                               history_store=HistoryStore())
    except FileNotFoundError:
        print(f"错误：导入文件不存在：{path}", file=sys.stderr)
        return EXIT_MISSING
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return EXIT_MISSING
    print(f"已导入：预设 {result['presets_imported']} 个"
          f"（跳过 {result['presets_skipped']} 个内容相同的重复预设）、"
          f"历史 {result['history_imported']} 条。")
    # v6 新 P2-11：同名不同内容被覆盖的预设名要打印出来（供 UI 确认框与
    # 用户核对“覆盖了谁”）；全坏文件（errors 非空且 0 导入）退出码 2。
    for name in result.get("overwritten") or []:
        print(f"已覆盖同名预设：{name}")
    for err in result["errors"]:
        print(f"注意：{err}")
    if result["errors"] and result["presets_imported"] == 0 \
            and result["history_imported"] == 0:
        return EXIT_MISSING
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

    # v5 S5：导出/导入预设与历史（不进 headless、不开界面）。
    if args.export_presets:
        return _export_presets(args.export_presets)
    if args.import_presets:
        return _import_presets(args.import_presets)

    # v6 M10：隐藏自测（不进 headless、不开界面）。
    if args.selftest_scan is not None:
        return _selftest_scan(args.selftest_scan)

    # v6 M9：预演 / 校验预设（不进 headless、不开界面、不装不传）。
    if args.dry_run:
        if not args.preset:
            print("错误：--dry-run 必须指定 --preset <预设名>。", file=sys.stderr)
            parser.print_usage(sys.stderr)
            return EXIT_MISSING
        return _dry_run(args.preset)
    if args.check_preset:
        return _check_preset(args.check_preset)

    if args.headless or args.preset is not None or args.log is not None:
        if not args.headless:
            print("错误：--preset/--log 必须与 --headless 一起用。", file=sys.stderr)
            parser.print_usage(sys.stderr)
            return EXIT_MISSING
        if not args.preset:
            print("错误：--headless 必须指定 --preset <预设名>。", file=sys.stderr)
            parser.print_usage(sys.stderr)
            return EXIT_MISSING
        return run_headless(args.preset, log_path=args.log,
                            report_path=args.report)

    return _run_gui(argv)


if __name__ == "__main__":
    raise SystemExit(main())
