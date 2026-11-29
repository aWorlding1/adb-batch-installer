# -*- coding: utf-8 -*-
"""Tk 降级版主窗口 — 最小可用版（架构 §11.1 清单）。

与 Qt 版共用同一套核心：设备刷新走 adb 进程层、APK 解析走 apk.parser、
安装/推送走 InstallEngine / FtpPushEngine、FTP 扫描走 ftp/scanner、
局域网发现复用 adb/mdns.discover_mdns。核心只发回调 → 本窗口用
queue.Queue + after() 轮询，绝不在引擎线程里直接操作控件。

核心已全部落地：启动时若核心模块缺失，run_tk() 会弹框说明缺哪个模块
并退出，不静默降级。

Tk 明确不支持（界面上写清楚，不假装支持）：
- 拖拽 APK 进窗口（请用“添加文件 / 添加目录”按钮）
- APK 图标（只显示应用名 / 版本 / 大小 / 包名）
- 行内进度条（每任务只显示文字状态；FTP 显示百分比文字）
- 深色模式为简化版（只换表格与背景色）

Tk 最小可用版另有（v3）：预设下拉 + 保存、历史列表 + 重跑、混合批次
（SUCCESS 与 PUSHED 分开计）、暂停/继续、按设备汇总视图、卸载旧版再装
（二次确认）、装后验证标记、已装版本对比；暂停只在任务边界生效，
在跑的任务跑完当前这一个才停住。
"""
from __future__ import annotations

import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from ..apk.details import format_apk_details
from ..core import groups as group_core
from ..errors import translate_install_failure
from ..logging_setup import get_logger
from ..models import (
    ApkInfo,
    ConnectionType,
    DeviceInfo,
    DeviceStatus,
    FtpEndpoint,
    FtpScanResult,
    InstallMode,
    InstallStatus,
    ParseStatus,
)
from ..utils import format_duration, format_size, parse_ip_port
from . import core_bridge as bridge

log = get_logger(__name__)

STATUS_TEXT = {
    DeviceStatus.ONLINE: "在线",
    DeviceStatus.OFFLINE: "离线",
    DeviceStatus.UNAUTHORIZED: "未授权",
    DeviceStatus.CONNECTING: "连接中",
    DeviceStatus.PAIRING: "配对中",
    DeviceStatus.UNKNOWN: "未知",
}
RESULT_TEXT = {
    InstallStatus.PENDING: "等待中",
    InstallStatus.RUNNING: "安装中",
    InstallStatus.SUCCESS: "✓ 已安装",
    InstallStatus.FAILED: "✗ 失败",
    InstallStatus.SKIPPED: "已跳过",
    InstallStatus.PUSHED: "✓ 已送达，待手动安装",
    InstallStatus.UNVERIFIED: "⚠ 未校验",
}
# FTP 模式下“安装中”应显示为“传输中”
FTP_RUNNING_TEXT = "传输中"


def result_matches_search(row: dict, query: str) -> bool:
    """S7：结果行搜索（设备/APK/包名/状态/原因，大小写不敏感）。
    query 为空时全部命中。row 是 results 里的 dict（device/apk/mode/
    status/message/raw_output）。纯函数，可直接单元测试，不依赖 Tk。"""
    q = (query or "").strip().lower()
    if not q:
        return True
    hay = " ".join(str(row.get(k, "") or "") for k in
                   ("device", "apk", "mode", "message", "raw_output"))
    hay += " " + RESULT_TEXT.get(row.get("status"), str(row.get("status", "")))
    return q in hay.lower()


def log_line_matches(line: str, query: str) -> bool:
    """S7：日志行搜索（设备/APK/关键词，大小写不敏感）。query 为空时全命中。"""
    q = (query or "").strip().lower()
    if not q:
        return True
    return q in (line or "").lower()


def failure_action_for(row: dict) -> tuple[str, str]:
    """P2-13：按核心 errors.translate_install_failure 给失败行的一键动作。
    返回 (action, action_label)；无推荐动作时 action 为 "none"，label 为 ""。
    只对 ADB 失败行有意义（FTP 行调本函数前由调用方过滤）。"""
    raw = (row.get("raw_output") or "") or (row.get("message") or "")
    try:
        exc = translate_install_failure(raw)
    except Exception:  # noqa: BLE001 - 翻译失败时不给动作按钮
        return "none", ""
    return exc.action or "none", exc.action_label or ""

MT_GUIDE = (
    "在手机上开启 FTP 服务（只需做一次）：\n"
    "  1. 打开 MT 管理器\n"
    "  2. 找到“FTP 服务”/“远程管理”并打开\n"
    "  3. 点“开启服务”，记下屏幕上显示的地址、端口、账号密码\n"
    "     （一般是 ftp://192.168.x.x:2121，多数情况下账号密码为空）\n"
    "  4. 回到电脑上点“扫描局域网 FTP 设备”，找到这台手机，点一下就能传了\n"
    "\n"
    "注意：手机和电脑必须连同一个 WiFi；传完后记得在 MT 管理器里关掉 FTP 服务。\n"
    "（菜单名、默认端口以实测安装的 MT 管理器版本为准，如有出入以实测为准。）"
)
MT_GUIDE_COPY = (
    "在手机上开启 FTP 服务：打开 MT 管理器 → 找到“FTP 服务”/“远程管理”并打开 → "
    "点“开启服务”，记下地址、端口、账号密码（一般是 ftp://192.168.x.x:2121，"
    "多数情况下账号密码为空）→ 回到电脑上点“扫描局域网 FTP 设备”，找到这台手机就能传了。"
    "注意手机和电脑连同一个 WiFi；传完后记得关掉 FTP 服务。"
)

FTP_PLAINTEXT_WARNING = (
    "FTP 是明文传输，仅限家庭 / 公司局域网使用；不要在公共 WiFi 上用，"
    "不要把 FTP 端口映射到外网；账号密码以明文传输。\n\n"
    "另外请注意：FTP 只能把 APK“送达”设备，电脑永远不知道设备端到底装没装上——"
    "传完后请在手机 MT 管理器里手动点安装。"
)

DEVICE_EMPTY = ("还没有设备。\n"
                "① 用 USB 线连上手机，在手机上点“允许 USB 调试”；\n"
                "② 或点“+ WiFi”连接无线调试；\n"
                "③ 然后点“刷新设备”。")
APK_EMPTY = "把 APK 加进来：点“添加文件”选一个或多个 APK，或点“添加目录”递归找一个文件夹里的 APK。\n（Tk 模式不支持拖拽，请用按钮添加；不显示 APK 图标。）"
RESULT_EMPTY = "选好设备和 APK 后，点下面的“开始安装”（FTP 模式为“开始传包”），结果会出现在这里。"

LIGHT = {"bg": "#f5f5f5", "card": "#ffffff", "text": "#222222",
         "muted": "#666666", "row_even": "#ffffff", "row_odd": "#f2f2f2",
         "selected": "#dbeafe", "accent": "#2563eb", "accent_fg": "#ffffff",
         "warn": "#b45309", "ok": "#15803d", "bad": "#b91c1c"}
DARK = {"bg": "#202020", "card": "#2b2b2b", "text": "#e5e5e5",
        "muted": "#a3a3a3", "row_even": "#2b2b2b", "row_odd": "#333333",
        "selected": "#3b4a63", "accent": "#3b82f6", "accent_fg": "#ffffff",
        "warn": "#f59e0b", "ok": "#4ade80", "bad": "#f87171"}


def _history_display_names(record: dict) -> tuple[list[str], list[str]]:
    """历史记录的展示用设备/APK 名：优先从核心 tasks 明细取，其次回落到
    旧格式记录里保留的 devices/apks 展示名（迁移进来的旧记录）。"""
    tasks = record.get("tasks") or []
    if tasks:
        devs = sorted({(t.get("device_name") or t.get("device_id") or "")
                       for t in tasks if isinstance(t, dict)} - {""})
        apks = sorted({(t.get("package")
                        or Path(t.get("apk_path") or "").name or "")
                       for t in tasks if isinstance(t, dict)} - {""})
        return devs, apks
    return (list(record.get("devices") or []),
            list(record.get("apks") or []))


def _history_record_to_preset(record: dict) -> dict:
    """历史记录 → 可 resolve 的核心预设形状 dict（设备 id + APK 包名/版本码/
    路径）。核心 tasks 明细优先；旧格式记录回落到保留的 device_ids/apk_keys。"""
    devices: list[dict] = []
    apks: list[dict] = []
    tasks = record.get("tasks") or []
    if tasks:
        for t in tasks:
            if not isinstance(t, dict):
                continue
            devices.append({"device_id": t.get("device_id") or ""})
            apks.append({"package_name": t.get("package") or "",
                         "version_code": t.get("version_code"),
                         "path": t.get("apk_path") or ""})
    else:
        for did in (record.get("device_ids") or []):
            devices.append({"device_id": did})
        for key in (record.get("apk_keys") or []):
            parts = str(key).split("|")
            code = None
            if len(parts) >= 2 and parts[1] != "":
                try:
                    code = int(parts[1])
                except ValueError:
                    code = None
            apks.append({"package_name": parts[0] if parts else "",
                         "version_code": code,
                         "path": parts[2] if len(parts) >= 3 else ""})
    seen_dev: set[str] = set()
    uniq_devices = []
    for d in devices:
        if d["device_id"] and d["device_id"] not in seen_dev:
            seen_dev.add(d["device_id"])
            uniq_devices.append(d)
    seen_apk: set[tuple] = set()
    uniq_apks = []
    for a in apks:
        key = (a["package_name"], a["version_code"], a["path"])
        if key not in seen_apk:
            seen_apk.add(key)
            uniq_apks.append(a)
    return {"name": "", "devices": uniq_devices, "apks": uniq_apks,
            "options": {}, "mode": "mixed"}


class TkApp:
    def __init__(self, root: tk.Tk, settings_store, app_root: Path):
        self.root = root
        self.store = settings_store
        self.settings = settings_store.load()
        # v4 M10：跟随系统主题——启动时按 theme_mode 解析一次实际深浅
        # （读不到回落 Light）；手动模式沿用 settings.theme。
        if str(getattr(self.settings, "theme_mode", "light") or "light").strip().lower() == "follow_system":
            try:
                from ..core.system_theme import detect_system_theme
                self.settings.theme = "Dark" if detect_system_theme() == "dark" else "Light"
            except Exception:
                pass
        self._device_watcher = None  # v4 M9：adb track-devices 监听（默认关闭）
        self.app_root = Path(app_root)
        # P1-7：核心缺失即大声失败——启动时检查，缺任何模块/名字就抛错，
        # run_tk() 会弹框说明缺哪个模块并退出，绝不静默降级。
        missing = bridge.core_missing_summary(bridge.probe_core())
        if missing:
            raise RuntimeError("核心模块缺失，无法启动：\n" + "\n".join(missing))
        # v4 M3：首次启动把 tk_state.json 里的旧预设/历史迁进核心文件
        # （与 Qt 共用 presets.json/history.json）；迁移失败只记日志，不拦启动。
        try:
            bridge.migrate_legacy_tk_state(self.store.path)
        except Exception as exc:  # noqa: BLE001
            log.warning("迁移 Tk 旧预设/历史失败：%s", exc)
        # Tk 自有状态只剩 Tk 专属项（如“不再提示”）；预设/历史走核心存储。
        self._tk_state = bridge.load_tk_state(self.store.path)
        self.event_q: queue.Queue[dict] = queue.Queue()
        self.runner = bridge.EngineRunner(self.event_q)
        self._core_status = bridge.probe_core()

        self.mode = (InstallMode.FTP if self.settings.install_mode == "FTP"
                     else InstallMode.ADB)
        self.devices: list[DeviceInfo] = []          # ADB 模式设备
        self.ftp_devices: list[DeviceInfo] = []      # FTP 模式设备（FTP_ONLY）
        self.ftp_endpoints: dict[str, FtpEndpoint] = {}
        try:
            self.ftp_endpoints = bridge.load_ftp_endpoints(
                self.settings.ftp_endpoints)
        except Exception:  # noqa: BLE001
            self.ftp_endpoints = {}
        self.apks: list[ApkInfo] = []
        self.results: dict[str, dict] = {}
        self.result_order: list[str] = []
        self.scan_found: dict[str, FtpScanResult] = {}
        self.running = False
        self.scanning = False
        self._scan_cancel = threading.Event()
        self._refresh_cancel = threading.Event()
        self._run_started_at = 0.0
        self._task_started: dict[str, float] = {}
        self._last_click: dict[str, tuple] = {}
        self._closing = False
        self._after_ids: set[str] = set()
        self._ftp_warned = bool(self._tk_state.get("dont_show_ftp_warning"))
        self._adb_path: str | None = None
        # v3 最小可用版状态
        self._summary_mode = False          # 按设备汇总视图开关
        self._run_phases: list[dict] = []   # 混合批次：待跑的阶段列表
        self._run_phase_idx = 0
        self._mixed_run = False
        self._verify_pending = 0
        self._verify_counts = {"verified": 0, "mismatch": 0, "unverified": 0}
        self._pending_uninstall_task: str | None = None
        self._mdns_devices: list = []
        self._history_win: tk.Toplevel | None = None
        self._installed_win: tk.Toplevel | None = None
        self._installed_tree = None
        # S7：日志全文（供搜索过滤重渲染）；S6/P1-5：待跑上下文与存储预检结果。
        self._log_lines: list[str] = []
        self._pending_run: dict | None = None
        self._storage_warnings: dict[str, str] = {}
        self._ftp_browse_win: tk.Toplevel | None = None
        self._ftp_browse_listbox = None
        self._ftp_browse_msg_var = None
        self._ftp_browse_dir_var = None
        self._ftp_browse_fields = None
        # DeviceManager 是有状态的（保留勾选与备注）：长期持有同一个实例，
        # adb 路径变了才重建。
        self.device_manager = None
        self._device_manager_adb: str | None = None
        self._settings_win: tk.Toplevel | None = None
        self._wifi_win: tk.Toplevel | None = None
        self._ftp_add_win: tk.Toplevel | None = None

        root.title("ADB 批量安装工具  (Tk 兼容模式 — 未安装 PySide6)")
        root.geometry(f"{self.settings.window_width}x{self.settings.window_height}")
        root.minsize(1100, 700)
        self._setup_style()
        self._build_ui()
        self._apply_mode_ui()
        self._update_counts()
        self._update_rerun_last_state()
        self._update_empty_states()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._schedule_after(150, self._pump_queue)
        self._schedule_after(300, self._check_adb_status)
        self._sync_device_watcher()  # v4 M9：设置里开了才监听，默认关闭
        self._log("Tk 模式启动。未安装 PySide6 时自动使用本界面；"
                  "安装 PySide6（pip install PySide6）可获得完整版。")
        if getattr(self.store, "corrupt_file", None):
            self._log(f"设置文件损坏，已恢复默认，旧文件在 {self.store.corrupt_file}")

    # -- 调度 / 样式 ---------------------------------------------------------
    def _schedule_after(self, delay_ms, callback, *args):
        after_id = None

        def wrapped():
            self._after_ids.discard(after_id)
            if not self._closing:
                callback(*args)

        after_id = self.root.after(delay_ms, wrapped)
        self._after_ids.add(after_id)
        return after_id

    def _palette(self):
        return DARK if self.settings.theme == "Dark" else LIGHT

    def _setup_style(self):
        p = self._palette()
        self.p = p
        style = ttk.Style(self.root)
        self.style = style
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        font = ("Microsoft YaHei", 10) if self.root.tk.call(
            "tk", "windowingsystem") == "win32" else ("", 10)
        style.configure(".", font=font, background=p["bg"], foreground=p["text"])
        style.configure("TFrame", background=p["bg"])
        style.configure("Card.TFrame", background=p["card"], relief="solid",
                        borderwidth=1)
        style.configure("TLabel", background=p["bg"], foreground=p["text"])
        style.configure("Card.TLabel", background=p["card"], foreground=p["text"])
        style.configure("Muted.TLabel", background=p["bg"], foreground=p["muted"],
                        font=("", 9))
        style.configure("CardMuted.TLabel", background=p["card"],
                        foreground=p["muted"], font=("", 9))
        style.configure("Title.TLabel", background=p["bg"], foreground=p["text"],
                        font=("", 16, "bold"))
        style.configure("Step.TLabel", background=p["bg"], foreground=p["muted"],
                        font=("", 10, "bold"))
        style.configure("StepNow.TLabel", background=p["bg"], foreground=p["accent"],
                        font=("", 10, "bold"))
        style.configure("Accent.TButton", background=p["accent"],
                        foreground=p["accent_fg"], font=("", 10, "bold"),
                        padding=(14, 8))
        style.map("Accent.TButton", background=[("active", p["accent"])])
        style.configure("Treeview", background=p["row_even"],
                        fieldbackground=p["row_even"], foreground=p["text"],
                        rowheight=26)
        style.configure("Treeview.Heading", background=p["card"],
                        foreground=p["text"], font=("", 9, "bold"))
        style.map("Treeview", background=[("selected", p["selected"])],
                  foreground=[("selected", p["text"])])
        style.configure("Horizontal.TProgressbar", background=p["accent"],
                        troughcolor=p["row_odd"])
        self.root.configure(bg=p["bg"])
        for tree in (getattr(self, "device_tree", None),
                     getattr(self, "apk_tree", None),
                     getattr(self, "scan_tree", None),
                     getattr(self, "result_tree", None)):
            if tree is not None:
                self._tag_tree(tree)

    def _tag_tree(self, tree: ttk.Treeview):
        p = self.p
        tree.tag_configure("odd", background=p["row_odd"])
        tree.tag_configure("even", background=p["row_even"])
        tree.tag_configure("failed", background=p["row_odd"],
                           foreground=p["bad"])
        tree.tag_configure("pushed", background=p["row_odd"],
                           foreground=p["warn"])
        tree.tag_configure("ok", background=p["row_odd"],
                           foreground=p["ok"])

    def toggle_theme(self):
        self.settings.theme = "Dark" if self.settings.theme != "Dark" else "Light"
        # 手动切换即离开“跟随系统”模式，改回显式浅色/深色。
        self.settings.theme_mode = "dark" if self.settings.theme == "Dark" else "light"
        self._setup_style()
        self._build_note()
        self.theme_btn.configure(
            text="☀ 浅色" if self.settings.theme == "Dark" else "🌙 深色")
        self._save_settings()
        self._log("已切换为" + ("深色模式（简化版）" if self.settings.theme == "Dark"
                                 else "浅色模式"))

    def _save_settings(self):
        try:
            self.settings.window_width = self.root.winfo_width()
            self.settings.window_height = self.root.winfo_height()
            self.settings.install_mode = self.mode.value
            self.store.save(self.settings)
        except Exception as exc:  # noqa: BLE001 - 设置保存失败只记日志
            log.warning("设置保存失败：%s", exc)

    def _apply_saved_theme(self) -> None:
        """v4 M10：按 theme_mode 解析实际深浅并重应用样式。"""
        mode = str(getattr(self.settings, "theme_mode", "light") or "light").strip().lower()
        if mode == "follow_system":
            try:
                from ..core.system_theme import detect_system_theme
                self.settings.theme = "Dark" if detect_system_theme() == "dark" else "Light"
            except Exception:
                self.settings.theme = "Light"
        elif mode == "dark":
            self.settings.theme = "Dark"
        else:
            self.settings.theme = "Light"
        self._setup_style()
        try:
            self.theme_btn.configure(
                text="☀ 浅色" if self.settings.theme == "Dark" else "🌙 深色")
        except tk.TclError:
            pass

    def _sync_device_watcher(self) -> None:
        """v4 M9：按设置启停 adb track-devices 监听（默认关闭）。

        监听只往事件队列里放“设备集合变了”，刷新走主线程的
        _refresh_devices（不重置选中和备注）。
        """
        enabled = bool(getattr(self.settings, "track_devices_enabled", False))
        if enabled and self._device_watcher is None:
            try:
                from ..adb.locator import find_adb
                from ..core.device_watcher import DeviceWatcher
                adb_path = find_adb() or self._adb_path
                if not adb_path:
                    return
                self._device_watcher = DeviceWatcher(
                    adb_path,
                    on_change=lambda _snap: self.event_q.put(
                        {"kind": "devices_changed"}),
                    on_error=lambda msg: self.event_q.put(
                        {"kind": "log", "text": f"设备监听：{msg}"}))
                self._device_watcher.start()
            except Exception as exc:  # noqa: BLE001 - 监听起不来不拦启动
                self._log(f"设备监听启动失败：{exc}")
                self._device_watcher = None
        elif not enabled and self._device_watcher is not None:
            try:
                self._device_watcher.stop()
            except Exception:
                pass
            self._device_watcher = None

    def _save_tk_state(self):
        bridge.save_tk_state(self._tk_state, self.store.path)

    # -- 日志 -----------------------------------------------------------------
    def _log(self, text: str):
        self.event_q.put({"kind": "log", "text": text})

    def _append_log(self, text: str):
        if not hasattr(self, "log_text"):
            return
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self._log_lines.append(line)
        # S7：日志搜索过滤——不匹配当前搜索词的行只进全文列表，不进显示区。
        if not log_line_matches(line, getattr(self, "log_search_var", None)
                                and self.log_search_var.get() or ""):
            log.info("%s", text)
            return
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)
        log.info("%s", text)

    def _rebuild_log_view(self):
        """S7：按当前日志搜索词重渲染日志区（全文在 _log_lines 里）。"""
        if not hasattr(self, "log_text"):
            return
        query = self.log_search_var.get() if hasattr(self, "log_search_var") else ""
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        for line in self._log_lines:
            if log_line_matches(line, query):
                self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    # -- 界面搭建 -------------------------------------------------------------
    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=(10, 8))
        outer.pack(fill=tk.BOTH, expand=True)

        # 顶栏
        top = ttk.Frame(outer)
        top.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(top, text="ADB 批量安装工具", style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(top, text="  Tk 兼容模式", style="Muted.TLabel").pack(side=tk.LEFT,
                                                                      pady=(6, 0))
        self.adb_status_var = tk.StringVar(value="ADB: 检测中…")
        ttk.Label(top, textvariable=self.adb_status_var,
                  style="Muted.TLabel").pack(side=tk.LEFT, padx=(14, 0), pady=(6, 0))
        self.theme_btn = ttk.Button(
            top, text="🌙 深色" if self.settings.theme != "Dark" else "☀ 浅色",
            command=self.toggle_theme)
        self.theme_btn.pack(side=tk.RIGHT)
        ttk.Button(top, text="ADB 路径…", command=self._settings_dialog).pack(
            side=tk.RIGHT, padx=5)
        ttk.Button(top, text="设置", command=self._settings_dialog).pack(side=tk.RIGHT)

        # 步骤条（常驻，不翻页）
        steps = ttk.Frame(outer)
        steps.pack(fill=tk.X, pady=(0, 6))
        self.step_vars = []
        for i, name in enumerate(("① 连接设备", "② 选择 APK", "③ 安装与结果")):
            var = tk.StringVar(value=name)
            lbl = ttk.Label(steps, textvariable=var, style="Step.TLabel")
            lbl.pack(side=tk.LEFT, padx=(0, 18))
            self.step_vars.append((var, lbl, name))
        ttk.Label(steps, text="Tk 版不支持拖拽 / APK 图标 / 行内进度条",
                  style="Muted.TLabel").pack(side=tk.RIGHT)

        # 三区
        main = ttk.PanedWindow(outer, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=True)
        self._build_device_pane(main)
        self._build_apk_pane(main)
        self._build_mode_pane(main)

        # 执行条
        execbar = ttk.Frame(outer, style="Card.TFrame", padding=8)
        execbar.pack(fill=tk.X, pady=(8, 0))
        self.main_btn = ttk.Button(execbar, text="开始安装", style="Accent.TButton",
                                   command=self._start_run)
        self.main_btn.pack(side=tk.LEFT)
        self.cancel_btn = ttk.Button(execbar, text="取消", command=self._cancel_run,
                                     state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.LEFT, padx=6)
        self.pause_btn = ttk.Button(execbar, text="暂停", command=self._toggle_pause,
                                    state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT)
        self.reason_var = tk.StringVar(value="")
        ttk.Label(execbar, textvariable=self.reason_var,
                  style="CardMuted.TLabel").pack(side=tk.LEFT, padx=6)
        self.summary_var = tk.StringVar(value="就绪")
        ttk.Label(execbar, textvariable=self.summary_var,
                  style="Card.TLabel").pack(side=tk.RIGHT)
        self.progress = ttk.Progressbar(outer, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X, pady=(4, 0))

        # 预设栏（M2 最小可用版）+ 历史入口（M5）
        presetbar = ttk.Frame(outer)
        presetbar.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(presetbar, text="预设").pack(side=tk.LEFT)
        self.preset_var = tk.StringVar(value="")
        self.preset_cb = ttk.Combobox(presetbar, textvariable=self.preset_var,
                                      values=self._preset_names(), width=24)
        self.preset_cb.pack(side=tk.LEFT, padx=4)
        ttk.Button(presetbar, text="应用预设", command=self._apply_preset).pack(side=tk.LEFT)
        ttk.Button(presetbar, text="保存为预设",
                   command=self._save_preset_dialog).pack(side=tk.LEFT, padx=4)
        ttk.Button(presetbar, text="删除预设",
                   command=self._delete_preset).pack(side=tk.LEFT)
        # S6：首页“重跑上次”——无历史记录时标灰（见 _update_rerun_last_state）。
        self.rerun_last_btn = ttk.Button(presetbar, text="重跑上次",
                                         command=self._rerun_last)
        self.rerun_last_btn.pack(side=tk.LEFT, padx=4)
        ttk.Button(presetbar, text="安装历史…",
                   command=self._history_dialog).pack(side=tk.RIGHT)
        ttk.Button(presetbar, text="查已装版本",
                   command=self._installed_versions_dialog).pack(side=tk.RIGHT, padx=4)

        # 结果区
        res = ttk.Frame(outer)
        res.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        rhead = ttk.Frame(res)
        rhead.pack(fill=tk.X)
        ttk.Label(rhead, text="安装结果", style="Step.TLabel").pack(side=tk.LEFT)
        self.filter_var = tk.StringVar(value="全部")
        # P1-6 对照：筛选加“仅看未校验”，“仅看失败”包含 FAILED + UNVERIFIED。
        ttk.Combobox(rhead, textvariable=self.filter_var, values=("全部", "仅看失败",
                      "仅看未校验", "仅看成功 / 已送达"), state="readonly",
                     width=16).pack(side=tk.LEFT, padx=8)
        self.filter_var.trace_add("write", lambda *a: self._rebuild_results())
        # S7：结果表搜索框（设备/APK/包名/状态）。
        self.result_search_var = tk.StringVar(value="")
        search_entry = ttk.Entry(rhead, textvariable=self.result_search_var,
                                 width=22)
        search_entry.pack(side=tk.LEFT, padx=4)
        search_entry.insert(0, "")
        self.result_search_var.trace_add("write", lambda *a: self._rebuild_results())
        self.summary_toggle_btn = ttk.Button(rhead, text="按设备汇总",
                                             command=self._toggle_summary_view)
        self.summary_toggle_btn.pack(side=tk.LEFT)
        # P1-4：结果行“跳过这一项”（另见右键菜单 _on_result_right_click）。
        ttk.Button(rhead, text="跳过选中项",
                   command=self._skip_selected_results).pack(side=tk.RIGHT)
        ttk.Button(rhead, text="仅重试失败项", command=self._retry_failed).pack(side=tk.RIGHT)
        ttk.Button(rhead, text="导出 CSV", command=self._export_csv).pack(side=tk.RIGHT,
                                                                          padx=5)
        self.result_tree = ttk.Treeview(
            res, columns=("device", "apk", "mode", "status", "duration", "progress",
                          "message"), show="headings", selectmode="extended")
        for cid, title, width in (("device", "设备", 170), ("apk", "APK", 200),
                                  ("mode", "模式", 60), ("status", "状态", 150),
                                  ("duration", "耗时", 70), ("progress", "进度", 90),
                                  ("message", "原因 / 下一步", 320)):
            self.result_tree.heading(cid, text=title)
            self.result_tree.column(cid, width=width,
                                    stretch=(cid in ("apk", "message")))
        self.result_tree.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        self.result_tree.bind("<Double-1>", self._on_result_double_click)
        self.result_tree.bind("<Button-3>", self._on_result_right_click)
        self.result_empty_label = ttk.Label(res, text=RESULT_EMPTY,
                                            style="Muted.TLabel", wraplength=900,
                                            justify=tk.LEFT)
        self.result_empty_label.pack(fill=tk.X, pady=(4, 0))
        self._tag_tree(self.result_tree)

        # 日志（可折叠）
        logbar = ttk.Frame(outer)
        logbar.pack(fill=tk.X, pady=(6, 0))
        self.log_toggle_btn = ttk.Button(logbar, text="日志 ▸",
                                         command=self._toggle_log)
        self.log_toggle_btn.pack(side=tk.LEFT)
        # S7：日志区搜索框（设备/APK/关键词）。
        self.log_search_var = tk.StringVar(value="")
        log_search = ttk.Entry(logbar, textvariable=self.log_search_var, width=22)
        log_search.pack(side=tk.LEFT, padx=8)
        self.log_search_var.trace_add("write", lambda *a: self._rebuild_log_view())
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(logbar, textvariable=self.status_var,
                  style="Muted.TLabel").pack(side=tk.LEFT, padx=8)
        self.log_frame = ttk.Frame(outer)
        self.log_text = tk.Text(self.log_frame, height=6, wrap=tk.WORD,
                                state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self._log_visible = False

    def _toggle_log(self):
        self._log_visible = not self._log_visible
        if self._log_visible:
            self.log_frame.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
            self.log_toggle_btn.configure(text="日志 ▾")
        else:
            self.log_frame.pack_forget()
            self.log_toggle_btn.configure(text="日志 ▸")

    def _build_note(self):
        # 深色简化版提示：放在步骤条右侧（重建样式后刷新）
        pass

    # -- 设备区 ---------------------------------------------------------------
    def _build_device_pane(self, main: ttk.PanedWindow):
        pane = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(pane, weight=1)
        self.device_title_var = tk.StringVar(value="① 设备")
        ttk.Label(pane, textvariable=self.device_title_var,
                  style="Card.TLabel").pack(anchor=tk.W)
        self.device_count_var = tk.StringVar(value="已选 0 / 共 0 台")
        ttk.Label(pane, textvariable=self.device_count_var,
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        btns = ttk.Frame(pane, style="Card.TFrame")
        btns.pack(fill=tk.X, pady=(4, 4))
        ttk.Button(btns, text="刷新设备", command=self._refresh_devices).pack(side=tk.LEFT)
        ttk.Button(btns, text="+ WiFi", command=self._wifi_dialog).pack(side=tk.LEFT,
                                                                        padx=4)
        ttk.Button(btns, text="全选", command=lambda: self._select_all_devices(True)).pack(side=tk.LEFT)
        ttk.Button(btns, text="反选", command=self._invert_devices).pack(side=tk.LEFT,
                                                                        padx=4)
        ttk.Button(btns, text="断开 WiFi", command=self._disconnect_wifi).pack(side=tk.LEFT)
        self.device_search_var = tk.StringVar(value="")
        search = ttk.Entry(pane, textvariable=self.device_search_var)
        search.pack(fill=tk.X, pady=(0, 4))
        search.insert(0, "")
        self.device_search_var.trace_add("write", lambda *a: self._rebuild_devices())
        # v4 M4（Tk 最小可用）：分组下拉筛选 + 按组全选/全不选（不要求折叠显示）。
        group_row = ttk.Frame(pane, style="Card.TFrame")
        group_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(group_row, text="分组", style="Card.TLabel").pack(side=tk.LEFT)
        self.device_group_var = tk.StringVar(value="全部")
        self.group_cb = ttk.Combobox(group_row, textvariable=self.device_group_var,
                                     values=["全部"], state="readonly", width=14)
        self.group_cb.pack(side=tk.LEFT, padx=4)
        self.group_cb.bind("<<ComboboxSelected>>",
                           lambda e: self._rebuild_devices())
        ttk.Button(group_row, text="选该组",
                   command=lambda: self._select_group_devices(True)).pack(side=tk.LEFT)
        ttk.Button(group_row, text="取消该组",
                   command=lambda: self._select_group_devices(False)).pack(side=tk.LEFT,
                                                                           padx=4)
        ttk.Label(pane, text="点整行即可勾选 / 取消勾选；双击改备注。",
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        self.device_tree = ttk.Treeview(
            pane, columns=("sel", "name", "conn", "status", "id"),
            show="headings", selectmode="extended")
        for cid, title, width in (("sel", "选择", 44), ("name", "设备", 150),
                                  ("conn", "连接", 62), ("status", "状态", 74),
                                  ("id", "序列号 / IP", 170)):
            self.device_tree.heading(cid, text=title)
            self.device_tree.column(cid, width=width, stretch=(cid == "name"))
        self.device_tree.pack(fill=tk.BOTH, expand=True)
        self.device_tree.bind("<Button-1>", self._on_device_click)
        self.device_tree.bind("<Double-1>", self._on_device_double_click)
        self.device_tree.bind("<Button-3>", self._on_device_right_click)
        self.device_empty_label = ttk.Label(pane, text=DEVICE_EMPTY,
                                            style="CardMuted.TLabel", wraplength=340,
                                            justify=tk.LEFT)
        self.device_empty_label.pack(fill=tk.X, pady=(6, 0))
        self._tag_tree(self.device_tree)

        # FTP 专区（仅 FTP 模式显示）
        self.ftp_frame = ttk.Frame(pane, style="Card.TFrame")
        scanrow = ttk.Frame(self.ftp_frame, style="Card.TFrame")
        scanrow.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(scanrow, text="网段", style="Card.TLabel").pack(side=tk.LEFT)
        self.subnet_var = tk.StringVar(value=self.settings.last_scan_subnet or "")
        ttk.Entry(scanrow, textvariable=self.subnet_var, width=18).pack(side=tk.LEFT,
                                                                        padx=4)
        ttk.Label(scanrow, text="端口", style="Card.TLabel").pack(side=tk.LEFT)
        self.scan_port_var = tk.StringVar(value="2121")
        ttk.Entry(scanrow, textvariable=self.scan_port_var, width=6).pack(side=tk.LEFT,
                                                                          padx=4)
        self.scan_btn = ttk.Button(scanrow, text="🔍 扫描局域网 FTP 设备",
                                   command=self._start_scan)
        self.scan_btn.pack(side=tk.LEFT, padx=4)
        self.scan_cancel_btn = ttk.Button(scanrow, text="取消扫描",
                                          command=self._cancel_scan,
                                          state=tk.DISABLED)
        self.scan_cancel_btn.pack(side=tk.LEFT)
        self.scan_status_var = tk.StringVar(value="")
        ttk.Label(self.ftp_frame, textvariable=self.scan_status_var,
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        self.scan_tree = ttk.Treeview(
            self.ftp_frame, columns=("host", "port", "identify", "seen"),
            show="headings", selectmode="extended", height=5)
        for cid, title, width in (("host", "IP", 120), ("port", "端口", 56),
                                  ("identify", "识别", 150), ("seen", "发现时间", 80)):
            self.scan_tree.heading(cid, text=title)
            self.scan_tree.column(cid, width=width, stretch=(cid == "identify"))
        self.scan_tree.pack(fill=tk.X, pady=(2, 0))
        self.scan_tree.bind("<Double-1>", self._on_scan_double_click)
        ttk.Button(self.ftp_frame, text="加入已选设备（双击也行）",
                   command=self._add_selected_scan).pack(anchor=tk.W, pady=(2, 0))
        ttk.Button(self.ftp_frame, text="手动添加 FTP 设备",
                   command=self._ftp_add_dialog).pack(anchor=tk.W, pady=(2, 0))
        self.mt_text = tk.Text(self.ftp_frame, height=11, wrap=tk.WORD,
                               state=tk.DISABLED)
        self.mt_text.pack(fill=tk.X, pady=(6, 0))
        self.mt_text.configure(state=tk.NORMAL)
        self.mt_text.insert("1.0", MT_GUIDE)
        self.mt_text.configure(state=tk.DISABLED)
        mtbtns = ttk.Frame(self.ftp_frame, style="Card.TFrame")
        mtbtns.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(mtbtns, text="我已开启，去扫描",
                   command=self._start_scan).pack(side=tk.LEFT)
        ttk.Button(mtbtns, text="复制这段步骤发给别人",
                   command=self._copy_mt_guide).pack(side=tk.LEFT, padx=6)
        self._tag_tree(self.scan_tree)

    def _copy_mt_guide(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(MT_GUIDE_COPY)
        self.status_var.set("已复制 MT 管理器开启步骤，可发给别人。")

    # -- APK 区 ---------------------------------------------------------------
    def _build_apk_pane(self, main: ttk.PanedWindow):
        pane = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(pane, weight=1)
        ttk.Label(pane, text="② APK", style="Card.TLabel").pack(anchor=tk.W)
        self.apk_count_var = tk.StringVar(value="已选 0 / 共 0 个 · 合计 0 B")
        ttk.Label(pane, textvariable=self.apk_count_var,
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        btns = ttk.Frame(pane, style="Card.TFrame")
        btns.pack(fill=tk.X, pady=(4, 4))
        ttk.Button(btns, text="添加文件", command=self._add_apk_files).pack(side=tk.LEFT)
        ttk.Button(btns, text="添加目录", command=self._add_apk_folder).pack(side=tk.LEFT,
                                                                            padx=4)
        ttk.Button(btns, text="移除选中", command=self._remove_selected_apks).pack(side=tk.LEFT)
        ttk.Button(btns, text="清空全部", command=self._clear_apks).pack(side=tk.LEFT,
                                                                        padx=4)
        # M7：详情按钮（与双击行等价；只读文本展示同样 8 项）
        ttk.Button(btns, text="详情", command=self._show_apk_details).pack(side=tk.LEFT)
        self.apk_search_var = tk.StringVar(value="")
        ttk.Entry(pane, textvariable=self.apk_search_var).pack(fill=tk.X, pady=(0, 4))
        self.apk_search_var.trace_add("write", lambda *a: self._rebuild_apks())
        ttk.Label(pane, text="Tk 模式不支持拖拽，请用上面按钮添加；不显示 APK 图标。",
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        ttk.Label(pane, text="点整行即可勾选 / 取消勾选。",
                  style="CardMuted.TLabel").pack(anchor=tk.W)
        self.apk_tree = ttk.Treeview(
            pane, columns=("sel", "name", "version", "size", "package"),
            show="headings", selectmode="extended")
        for cid, title, width in (("sel", "选择", 44), ("name", "应用名", 150),
                                  ("version", "版本", 80), ("size", "大小", 80),
                                  ("package", "包名", 170)):
            self.apk_tree.heading(cid, text=title)
            self.apk_tree.column(cid, width=width, stretch=(cid in ("name", "package")))
        self.apk_tree.pack(fill=tk.BOTH, expand=True)
        self.apk_tree.bind("<Button-1>", self._on_apk_click)
        # M7：双击行打开 APK 详情（只读文本，同样 8 项）
        self.apk_tree.bind("<Double-Button-1>", self._show_apk_details)
        self.apk_tree.bind("<Delete>", lambda e: self._remove_selected_apks())
        self.apk_empty_label = ttk.Label(pane, text=APK_EMPTY,
                                         style="CardMuted.TLabel", wraplength=340,
                                         justify=tk.LEFT)
        self.apk_empty_label.pack(fill=tk.X, pady=(6, 0))
        self._tag_tree(self.apk_tree)

    # -- 方式区 ---------------------------------------------------------------
    def _build_mode_pane(self, main: ttk.PanedWindow):
        pane = ttk.Frame(main, style="Card.TFrame", padding=8)
        main.add(pane, weight=0)
        ttk.Label(pane, text="③ 安装方式", style="Card.TLabel").pack(anchor=tk.W)
        self.mode_var = tk.StringVar(
            value="FTP 推包" if self.mode == InstallMode.FTP else "ADB 安装")
        mode_cb = ttk.Combobox(pane, textvariable=self.mode_var,
                               values=("ADB 安装", "FTP 推包"), state="readonly",
                               width=14)
        mode_cb.pack(anchor=tk.W, pady=(4, 0))
        mode_cb.bind("<<ComboboxSelected>>", lambda e: self._on_mode_change())
        self.mode_desc_var = tk.StringVar(value="")
        ttk.Label(pane, textvariable=self.mode_desc_var, style="CardMuted.TLabel",
                  wraplength=220, justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))
        self.mode_notice_var = tk.StringVar(value="")
        ttk.Label(pane, textvariable=self.mode_notice_var, style="CardMuted.TLabel",
                  wraplength=220, justify=tk.LEFT).pack(anchor=tk.W)
        ttk.Button(pane, text="高级设置…", command=self._settings_dialog).pack(
            anchor=tk.W, pady=(8, 0))
        ttk.Label(pane, text="深色模式为简化版\n（只换表格与背景色）。",
                  style="CardMuted.TLabel", justify=tk.LEFT).pack(anchor=tk.W,
                                                                 pady=(8, 0))
        ttk.Label(pane, text="FTP 推包成功只代表“已送达”，\n不代表“已安装”；装没装上\n请在手机 MT 管理器里确认。",
                  style="CardMuted.TLabel", justify=tk.LEFT).pack(anchor=tk.W,
                                                                 pady=(8, 0))

    # -- 模式切换 -------------------------------------------------------------
    def _apply_mode_ui(self):
        if self.mode == InstallMode.FTP:
            self.device_title_var.set("① FTP 设备")
            self.mode_desc_var.set(
                "FTP 推包：把 APK 传到设备上，设备收到后需在 MT 管理器里手动点安装；"
                "不需要 ADB 调试，适合 ADB 连不上、装不上的设备。")
            self.ftp_frame.pack(fill=tk.X, pady=(0, 0))
            if not self.subnet_var.get():
                subnet, _ip = bridge.local_subnet()
                self.subnet_var.set(self.settings.last_scan_subnet or subnet)
        else:
            self.device_title_var.set("① 设备")
            self.mode_desc_var.set(
                "ADB 安装：通过 ADB 直接安装，装完即用；需要设备开启 USB 调试 / 无线调试。")
            self.ftp_frame.pack_forget()
        self.mode_var.set("FTP 推包" if self.mode == InstallMode.FTP else "ADB 安装")
        self._rebuild_devices()
        self._update_counts()
        self._update_empty_states()

    def _on_mode_change(self):
        if self.running:
            self.mode_var.set("FTP 推包" if self.mode == InstallMode.FTP else "ADB 安装")
            messagebox.showwarning("运行中", "安装 / 推送进行中，不能切换模式。")
            return
        new_mode = (InstallMode.FTP if self.mode_var.get() == "FTP 推包"
                    else InstallMode.ADB)
        if new_mode == self.mode:
            return
        other = self.ftp_devices if new_mode == InstallMode.ADB else self.devices
        self.mode = new_mode
        self.settings.install_mode = new_mode.value
        self._save_settings()
        if any(d.is_selected for d in other):
            self.mode_notice_var.set(
                f"已切换到{' FTP 推包' if new_mode == InstallMode.FTP else ' ADB 安装'}，"
                "APK 选择保留，设备需重新选择。")
        if new_mode == InstallMode.FTP and not self._ftp_warned:
            self._show_ftp_warning()
        self._apply_mode_ui()
        self._log(f"已切换到{'FTP 推包' if new_mode == InstallMode.FTP else 'ADB 安装'}模式。")

    def _show_ftp_warning(self):
        """FTP 明文警告，带“不再提示”勾选（与 Qt 一致，P2-11）。"""
        win = tk.Toplevel(self.root)
        win.title("FTP 明文传输提醒")
        win.geometry("480x260")
        win.transient(self.root)
        ttk.Label(win, text=FTP_PLAINTEXT_WARNING, wraplength=440,
                  justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=10)
        var = tk.BooleanVar(value=False)
        ttk.Checkbutton(win, text="不再提示", variable=var).pack(anchor=tk.W,
                                                              padx=10)
        def _ok():
            if var.get():
                self._ftp_warned = True
                self._tk_state["dont_show_ftp_warning"] = True
                self._save_tk_state()
            win.destroy()
        ttk.Button(win, text="知道了", command=_ok).pack(pady=10)
        win.grab_set()
        self.root.wait_window(win)

    # -- 设备列表 -------------------------------------------------------------
    def _current_devices(self) -> list[DeviceInfo]:
        return self.ftp_devices if self.mode == InstallMode.FTP else self.devices

    def _is_double_click(self, name: str, item_id: str) -> bool:
        last = self._last_click.get(name)
        now = time.monotonic()
        if last and last[0] == item_id and now - last[1] < 0.3:
            return True
        self._last_click[name] = (item_id, now)
        return False

    def _rebuild_devices(self):
        tree = self.device_tree
        tree.delete(*tree.get_children())
        self._refresh_group_filter()
        query = self.device_search_var.get().strip().lower()
        # v4 M4：分组下拉筛选（"全部"不过滤；"未分组"只留无分组的设备）。
        group_filter = self.device_group_var.get() if hasattr(
            self, "device_group_var") else "全部"
        idx = 0
        for dev in self._current_devices():
            if group_filter and group_filter != "全部":
                dev_groups = list(getattr(dev, "groups", None) or [])
                if group_filter == "未分组":
                    if dev_groups:
                        continue
                elif group_filter not in dev_groups:
                    continue
            hay = (f"{dev.display_name} {dev.id} {dev.wifi_ip} {dev.model} "
                   f"{' '.join(getattr(dev, 'groups', None) or [])}").lower()
            if query and query not in hay:
                continue
            name = dev.display_name
            dev_groups = list(getattr(dev, "groups", None) or [])
            if dev_groups:
                name = f"{name} [{ '、'.join(dev_groups)}]"
            tree.insert("", tk.END, iid=dev.id, values=(
                "☑" if dev.is_selected else "☐",
                name,
                {"USB": "USB", "WIFI": "WiFi",
                 "FTP_ONLY": "FTP"}.get(dev.connection_type.value, dev.connection_type.value),
                STATUS_TEXT.get(dev.status, dev.status.value),
                dev.serial_or_ip), tags=("even" if idx % 2 == 0 else "odd",))
            idx += 1
        self._update_counts()
        self._update_empty_states()

    # -- v4 M4：Tk 分组（最小可用）-------------------------------------------
    def _group_names(self) -> list[str]:
        """下拉里的分组名：settings 定义在先，设备上未定义的分组补在后面。"""
        names = group_core.list_groups(self.settings)
        for d in list(self.devices) + list(self.ftp_devices):
            for g in (getattr(d, "groups", None) or []):
                if g not in names:
                    names.append(g)
        return names

    def _refresh_group_filter(self) -> None:
        """刷新分组下拉选项；当前选中的分组被删了就回到“全部”。"""
        if not hasattr(self, "group_cb"):
            return
        values = ["全部", "未分组"] + self._group_names()
        current = self.device_group_var.get()
        self.group_cb.configure(values=values)
        if current not in values:
            self.device_group_var.set("全部")

    def _select_group_devices(self, value: bool) -> None:
        """按组全选/全不选：只动当前分组筛选命中的设备（下拉为“全部”时
        就是全部设备；为“未分组”时只动无分组的设备）。"""
        group_filter = self.device_group_var.get()
        changed = False
        for d in self._current_devices():
            dev_groups = list(getattr(d, "groups", None) or [])
            if group_filter == "全部":
                pass
            elif group_filter == "未分组":
                if dev_groups:
                    continue
            elif group_filter not in dev_groups:
                continue
            d.is_selected = value
            changed = True
        if changed:
            self._rebuild_devices()
        self.status_var.set(
            f"已{'全选' if value else '取消选择'}分组“{group_filter}”的设备。")

    def _set_device_groups_dialog(self, dev: DeviceInfo) -> None:
        """右键“设置分组…”：多选框 + 可当场新建分组（Tk 最小可用版）。"""
        win = tk.Toplevel(self.root)
        win.title(f"设备分组：{dev.display_name}")
        win.transient(self.root)
        ttk.Label(win, text="勾选该设备所属的分组（可多选）：",
                  wraplength=320).pack(anchor=tk.W, padx=10, pady=(8, 4))
        vars_: list[tuple[str, tk.BooleanVar]] = []
        for g in self._group_names():
            var = tk.BooleanVar(value=g in (dev.groups or []))
            vars_.append((g, var))
            ttk.Checkbutton(win, text=g, variable=var).pack(anchor=tk.W, padx=10)
        ttk.Label(win, text="新建分组（留空则不新建）：").pack(
            anchor=tk.W, padx=10, pady=(8, 0))
        new_var = tk.StringVar(value="")
        ttk.Entry(win, textvariable=new_var, width=30).pack(
            anchor=tk.W, padx=10, pady=(4, 8))

        def _ok():
            chosen = [g for g, v in vars_ if v.get()]
            new = new_var.get().strip()
            if new and new not in chosen:
                chosen.append(new)
            group_core.set_device_groups(self.settings, dev.id, chosen,
                                         devices=list(self.devices)
                                         + list(self.ftp_devices))
            self._save_settings()
            self._refresh_group_filter()
            self._rebuild_devices()
            win.destroy()

        btns = ttk.Frame(win)
        btns.pack(pady=(0, 10))
        ttk.Button(btns, text="确定", command=_ok).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="取消", command=win.destroy).pack(side=tk.LEFT)
        win.grab_set()
        self.root.wait_window(win)

    def _update_empty_states(self):
        if not hasattr(self, "device_empty_label"):
            return
        if not self._current_devices():
            text = (DEVICE_EMPTY if self.mode == InstallMode.ADB else
                    "还没有 FTP 设备。先在手机 MT 管理器里开启 FTP 服务，"
                    "再点“扫描局域网 FTP 设备”，或点“手动添加 FTP 设备”。")
            self.device_empty_label.configure(text=text)
            self.device_empty_label.pack(fill=tk.X, pady=(6, 0))
        else:
            self.device_empty_label.pack_forget()
        if not self.apks:
            self.apk_empty_label.pack(fill=tk.X, pady=(6, 0))
        else:
            self.apk_empty_label.pack_forget()
        if not self.results:
            self.result_empty_label.pack(fill=tk.X, pady=(4, 0))
        else:
            self.result_empty_label.pack_forget()

    def _update_steps(self):
        dev_ok = any(d.is_selected for d in self._current_devices())
        apk_ok = any(a.is_selected for a in self.apks)
        labels = [
            ("① 连接设备 ✓" if dev_ok else "① 连接设备",
             "StepNow.TLabel" if not dev_ok else "Step.TLabel"),
            ("② 选择 APK ✓" if apk_ok else "② 选择 APK",
             "StepNow.TLabel" if dev_ok and not apk_ok else "Step.TLabel"),
            ("③ 安装与结果 ●" if self.running else "③ 安装与结果",
             "StepNow.TLabel" if self.running else "Step.TLabel"),
        ]
        for (text, style), (var, lbl, _name) in zip(labels, self.step_vars):
            var.set(text)
            lbl.configure(style=style)

    def _update_counts(self):
        devs = self._current_devices()
        sel_dev = sum(1 for d in devs if d.is_selected)
        sel_apk = [a for a in self.apks if a.is_selected]
        total_size = sum(a.file_size for a in sel_apk)
        self.device_count_var.set(f"已选 {sel_dev} / 共 {len(devs)} 台")
        self.apk_count_var.set(
            f"已选 {len(sel_apk)} / 共 {len(self.apks)} 个 · 合计 {format_size(total_size)}")
        # 混合批次（M3）：ADB 与 FTP 设备同时选中时，两路分开计、顺序跑。
        sel_adb = sum(1 for d in self.devices if d.is_selected)
        sel_ftp = sum(1 for d in self.ftp_devices if d.is_selected)
        mixed = sel_adb > 0 and sel_ftp > 0
        if self.running:
            self.main_btn.configure(state=tk.DISABLED)
            self.reason_var.set("")
        elif sel_adb + sel_ftp == 0 and len(sel_apk) == 0:
            self.main_btn.configure(state=tk.DISABLED)
            self.reason_var.set("请先选择至少 1 台设备，并添加至少 1 个 APK")
        elif sel_adb + sel_ftp == 0:
            self.main_btn.configure(state=tk.DISABLED)
            self.reason_var.set("请先选择至少 1 台设备")
        elif len(sel_apk) == 0:
            self.main_btn.configure(state=tk.DISABLED)
            self.reason_var.set("请先添加至少 1 个 APK")
        else:
            self.main_btn.configure(state=tk.NORMAL)
            self.reason_var.set("")
            n = len(sel_apk)
            if mixed:
                self.main_btn.configure(
                    text=f"开始 · ADB {sel_adb} 台 + FTP {sel_ftp} 台 × {n} 个包 = "
                         f"{(sel_adb + sel_ftp) * n} 次")
            elif self.mode == InstallMode.FTP:
                self.main_btn.configure(
                    text=f"开始传包 · {sel_ftp} 台 × {n} 个包 = {sel_ftp * n} 个文件")
            else:
                self.main_btn.configure(
                    text=f"开始安装 · {sel_adb} 台 × {n} 个包 = {sel_adb * n} 次安装")
        self._update_steps()

    def _on_device_click(self, event):
        iid = self.device_tree.identify_row(event.y)
        if not iid:
            return
        if self._is_double_click("device", iid):
            self.device_tree.selection_set(iid)
            return "break"
        dev = next((d for d in self._current_devices() if d.id == iid), None)
        if dev is None:
            return "break"
        dev.is_selected = not dev.is_selected
        self.device_tree.selection_set(iid)
        self.device_tree.focus(iid)
        self._rebuild_devices()
        self.device_tree.selection_set(iid)
        return "break"

    def _on_device_double_click(self, event):
        iid = self.device_tree.identify_row(event.y)
        if not iid:
            return
        dev = next((d for d in self._current_devices() if d.id == iid), None)
        if dev is None:
            return
        new = simpledialog.askstring("设备备注名", "给这台设备起个备注名（如“柜台 1 号”）：",
                                     initialvalue=dev.remark or dev.display_name,
                                     parent=self.root)
        if new is None:
            return
        dev.remark = new.strip()
        self.settings.device_remarks[dev.id] = dev.remark
        self._save_settings()
        self._rebuild_devices()

    def _on_device_right_click(self, event):
        iid = self.device_tree.identify_row(event.y)
        if not iid:
            return
        dev = next((d for d in self._current_devices() if d.id == iid), None)
        if dev is None:
            return
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="改备注名",
                         command=lambda: self._on_device_double_click(event))
        # v4 M4：右键设分组（Tk 侧唯一的分组分配入口；管理增删改名走 Qt 设置弹窗，
        # 分组定义与映射都在 settings.json，Tk 改完 Qt 立即可见）。
        menu.add_command(label="设置分组…",
                         command=lambda: self._set_device_groups_dialog(dev))
        menu.add_command(label="复制序列号 / IP",
                         command=lambda: (self.root.clipboard_clear(),
                                          self.root.clipboard_append(dev.id)))
        if self.mode == InstallMode.FTP:
            menu.add_command(label="从列表移除",
                             command=lambda: self._remove_ftp_device(dev))
        menu.post(event.x_root, event.y_root)

    def _remove_ftp_device(self, dev: DeviceInfo):
        self.ftp_devices = [d for d in self.ftp_devices if d.id != dev.id]
        self._rebuild_devices()

    def _select_all_devices(self, value: bool):
        for d in self._current_devices():
            d.is_selected = value
        self._rebuild_devices()

    def _invert_devices(self):
        for d in self._current_devices():
            d.is_selected = not d.is_selected
        self._rebuild_devices()

    def _check_adb_status(self):
        def _work():
            path, text = bridge.locate_adb(self.settings)
            self._adb_path = path
            self.event_q.put({"kind": "adb_status", "text": text, "path": path})
        threading.Thread(target=_work, daemon=True).start()

    def _refresh_devices(self):
        if self.mode == InstallMode.FTP:
            self.status_var.set("FTP 模式请用“扫描局域网 FTP 设备”或“手动添加 FTP 设备”。")
            return
        if not self._adb_path:
            self.status_var.set("ADB 未找到：请先在设置里指定 adb 路径，或安装 platform-tools。")
            messagebox.showwarning("ADB 未找到",
                                   "未找到 adb。请安装 Android platform-tools，"
                                   "或在“设置 → ADB 路径”里指定 adb.exe。")
            return
        if getattr(self, "_refreshing", False):
            return
        self._refreshing = True
        self.status_var.set("正在刷新设备…")
        self._refresh_cancel.clear()
        if (self.device_manager is None
                or self._device_manager_adb != self._adb_path):
            self.device_manager = bridge.make_device_manager(self._adb_path)
            self._device_manager_adb = self._adb_path
        if self.device_manager is None:
            self._refreshing = False
            self.status_var.set("设备管理核心不可用，暂不能刷新设备。")
            return
        threading.Thread(target=bridge.refresh_devices_thread,
                         args=(self.device_manager, self.event_q,
                               self._refresh_cancel), daemon=True).start()

    def _disconnect_wifi(self):
        if not self._adb_path:
            self.status_var.set("ADB 未找到，无法断开。")
            return
        targets = [d for d in self.devices
                   if d.is_selected and d.connection_type == ConnectionType.WIFI]
        if not targets:
            self.status_var.set("没有选中的 WiFi 设备可断开。")
            return
        if (self.device_manager is None
                or self._device_manager_adb != self._adb_path):
            self.device_manager = bridge.make_device_manager(self._adb_path)
            self._device_manager_adb = self._adb_path
        if self.device_manager is None:
            self.status_var.set("设备管理核心不可用，暂不能断开设备。")
            return
        threading.Thread(target=bridge.disconnect_wifi_thread,
                         args=(self.device_manager, targets, self.event_q),
                         daemon=True).start()

    # -- FTP 扫描 -------------------------------------------------------------
    def _start_scan(self):
        if self.mode != InstallMode.FTP:
            self.mode_var.set("FTP 推包")
            self._on_mode_change()
            if self.mode != InstallMode.FTP:
                return
        if self.scanning:
            return
        try:
            port = int(self.scan_port_var.get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showwarning("端口不对", "端口应在 1–65535 之间。")
            return
        subnet = self.subnet_var.get().strip()
        if not subnet:
            subnet, _ip = bridge.local_subnet()
            self.subnet_var.set(subnet)
        try:
            bridge.parse_subnet(subnet)
        except ValueError as exc:
            messagebox.showwarning("网段格式不对", str(exc))
            return
        self.settings.last_scan_subnet = subnet
        self._save_settings()
        self.scanning = True
        self._scan_cancel.clear()
        self._scan_started = time.monotonic()
        self.scan_btn.configure(state=tk.DISABLED)
        self.scan_cancel_btn.configure(state=tk.NORMAL)
        self.scan_status_var.set(f"正在扫描 {subnet}（先 2121 后 21）…")
        threading.Thread(target=bridge.scan_subnet_thread,
                         args=(subnet, port, self.event_q, self._scan_cancel,
                               self.settings.scan_workers,
                               self.settings.scan_tcp_timeout,
                               list(self.devices)),
                         daemon=True).start()

    def _cancel_scan(self):
        self._scan_cancel.set()
        self.scan_status_var.set("正在取消扫描…")

    def _on_scan_double_click(self, event):
        self._add_selected_scan()

    def _add_selected_scan(self):
        sel = self.scan_tree.selection()
        if not sel:
            self.status_var.set("请先在扫描结果里选一台设备。")
            return
        added = 0
        for iid in sel:
            result = self.scan_found.get(iid)
            if result is None:
                continue
            if any(d.id == result.key for d in self.ftp_devices):
                continue
            ep = FtpEndpoint(host=result.host, port=result.port,
                             auth_required=result.auth_required,
                             last_seen_at=time.time())
            self.ftp_endpoints[ep.key] = ep
            self.ftp_devices.append(DeviceInfo(
                id=ep.key, connection_type=ConnectionType.FTP_ONLY,
                model="", wifi_ip=result.host, is_online=True, is_selected=True,
                status=DeviceStatus.ONLINE, ftp_endpoint_key=ep.key))
            added += 1
        if added:
            self._save_ftp_endpoints()
            self._rebuild_devices()
            self.status_var.set(f"已加入 {added} 台 FTP 设备，可直接传包，不用再填地址端口。")
        else:
            self.status_var.set("选中的设备已在列表中。")

    def _save_ftp_endpoints(self):
        try:
            self.settings.ftp_endpoints = bridge.save_ftp_endpoints(
                self.ftp_endpoints, self.settings.ftp_remember_password)
        except Exception:  # noqa: BLE001
            pass
        self._save_settings()

    # -- APK 列表 -------------------------------------------------------------
    def _enqueue_apks(self, paths):
        from ..utils import dedup_case_insensitive
        paths = dedup_case_insensitive([str(p) for p in paths])
        existing = {a.path.lower() for a in self.apks}
        new_paths = []
        for p in paths:
            if p.lower() in existing:
                self.status_var.set(f"已在列表中：{Path(p).name}")
                continue
            if not Path(p).is_file():
                continue
            new_paths.append(p)
        for p in new_paths:
            info = ApkInfo(path=p, file_name=Path(p).name,
                           file_size=Path(p).stat().st_size,
                           parse_status=ParseStatus.FAILED,
                           parse_error="解析中…")
            self.apks.append(info)
        if new_paths:
            self._rebuild_apks()

            def _parse_all():
                for p in new_paths:
                    info = bridge.parse_apk_file(p)
                    self.event_q.put({"kind": "apk_parsed", "path": p, "info": info})
            threading.Thread(target=_parse_all, daemon=True).start()

    def _add_apk_files(self):
        paths = filedialog.askopenfilenames(
            title="选择 APK 文件",
            filetypes=[("APK 文件", "*.apk"),
                       ("分包文件", "*.apks *.xapk *.apkm"),
                       ("全部文件", "*.*")])
        if paths:
            self._enqueue_apks(list(paths))

    def _add_apk_folder(self):
        folder = filedialog.askdirectory(title="选择包含 APK 的文件夹")
        if not folder:
            return
        self.status_var.set(f"正在递归查找 {folder} 里的 APK…")

        def _work():
            found: list[str] = []
            # M8：文件夹递归也找分包容器（.apks/.xapk/.apkm）
            for pat in ("*.apk", "*.apks", "*.xapk", "*.apkm"):
                for p in Path(folder).rglob(pat):
                    if len(found) >= 5000:
                        break
                    try:
                        if p.is_file() and not p.is_symlink():
                            found.append(str(p))
                    except OSError:
                        continue
                if len(found) >= 5000:
                    break
            self.event_q.put({"kind": "apk_folder_found", "paths": found,
                              "folder": folder})
        threading.Thread(target=_work, daemon=True).start()

    def _remove_selected_apks(self):
        before = len(self.apks)
        self.apks = [a for a in self.apks if not a.is_selected]
        if len(self.apks) != before:
            self._rebuild_apks()
            self.status_var.set(f"已移除 {before - len(self.apks)} 个 APK（只移出列表，不删文件）。")

    def _clear_apks(self):
        if not self.apks:
            return
        if not messagebox.askyesno("清空全部", f"确定清空全部 {len(self.apks)} 个 APK 吗？只移出列表，不删文件。"):
            return
        self.apks.clear()
        self._rebuild_apks()

    def _rebuild_apks(self):
        tree = self.apk_tree
        tree.delete(*tree.get_children())
        query = self.apk_search_var.get().strip().lower()
        idx = 0
        for apk in self.apks:
            hay = f"{apk.display_name} {apk.package_name or ''} {apk.file_name}".lower()
            if query and query not in hay:
                continue
            version = apk.version_name or ("解析中…" if apk.parse_error == "解析中…"
                                           else "无法解析")
            # M8：分包行在应用名后标“[分包]”
            name = apk.app_name or apk.file_name
            if apk.is_split:
                name = f"{name} [分包]"
            tree.insert("", tk.END, iid=apk.path, values=(
                "☑" if apk.is_selected else "☐",
                name,
                version,
                format_size(apk.file_size),
                apk.package_name or "—"),
                tags=("even" if idx % 2 == 0 else "odd",))
            idx += 1
        self._update_counts()
        self._update_empty_states()

    def _on_apk_click(self, event):
        iid = self.apk_tree.identify_row(event.y)
        if not iid:
            return
        if self._is_double_click("apk", iid):
            self.apk_tree.selection_set(iid)
            return "break"
        apk = next((a for a in self.apks if a.path == iid), None)
        if apk is None:
            return "break"
        apk.is_selected = not apk.is_selected
        self.apk_tree.selection_set(iid)
        self.apk_tree.focus(iid)
        self._rebuild_apks()
        self.apk_tree.selection_set(iid)
        return "break"

    # -- M7 APK 详情（Tk 最小可用：只读文本，同样 8 项，无复制按钮）--------
    def _show_apk_details(self, event=None):
        sel = self.apk_tree.selection()
        iid = sel[0] if sel else (self.apk_tree.focus() or "")
        apk = next((a for a in self.apks if a.path == iid), None)
        if apk is None:
            self.status_var.set("请先点选一个 APK，再看详情（或双击该行）。")
            return
        win = tk.Toplevel(self.root)
        win.title(f"APK 详情：{apk.file_name}")
        win.geometry("560x420")
        win.transient(self.root)
        text = tk.Text(win, wrap=tk.WORD)
        text.insert("1.0", format_apk_details(apk))
        text.configure(state=tk.DISABLED)
        text.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=(0, 10))
        win.grab_set()
        self.root.wait_window(win)

    # -- 弹窗：WiFi 连接 / 配对 ----------------------------------------------
    def _wifi_dialog(self):
        if self._wifi_win is not None and self._wifi_win.winfo_exists():
            self._wifi_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._wifi_win = win
        win.title("WiFi 连接与配对")
        win.geometry("460x360")
        win.transient(self.root)
        ttk.Label(win, text="连接无线调试", font=("", 11, "bold")).pack(anchor=tk.W,
                                                                padx=10, pady=(10, 0))
        ttk.Label(win, text="输入手机“无线调试”页显示的 IP:端口（不写端口自动补 5555）。",
                  wraplength=430, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        row = ttk.Frame(win)
        row.pack(fill=tk.X, padx=10, pady=6)
        self._wifi_addr_var = tk.StringVar(value="192.168.1.10:5555")
        ttk.Entry(row, textvariable=self._wifi_addr_var).pack(side=tk.LEFT, fill=tk.X,
                                                             expand=True)
        ttk.Button(row, text="连接", command=self._do_wifi_connect).pack(side=tk.LEFT,
                                                                        padx=6)
        self._wifi_msg_var = tk.StringVar(value="")
        ttk.Label(win, textvariable=self._wifi_msg_var, wraplength=430,
                  justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        ttk.Separator(win).pack(fill=tk.X, padx=10, pady=10)
        ttk.Label(win, text="无线配对", font=("", 11, "bold")).pack(anchor=tk.W, padx=10)
        ttk.Label(win, text="在手机“无线调试 → 使用配对码配对设备”页抄配对地址和 6 位码。",
                  wraplength=430, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        row2 = ttk.Frame(win)
        row2.pack(fill=tk.X, padx=10, pady=6)
        ttk.Label(row2, text="配对地址").pack(side=tk.LEFT)
        self._pair_host_var = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self._pair_host_var, width=22).pack(side=tk.LEFT,
                                                                         padx=4)
        ttk.Label(row2, text="配对码").pack(side=tk.LEFT)
        self._pair_code_var = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self._pair_code_var, width=8).pack(side=tk.LEFT,
                                                                        padx=4)
        ttk.Button(row2, text="开始配对", command=self._do_pair).pack(side=tk.LEFT,
                                                                    padx=4)
        self._pair_msg_var = tk.StringVar(value="")
        ttk.Label(win, textvariable=self._pair_msg_var, wraplength=430,
                  justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        ttk.Label(win, text="配对成功后会自动尝试连接；连不上时把配对地址去掉端口、"
                            "补 :5555 再点“连接”。",
                  wraplength=430, justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=(8, 0))
        ttk.Separator(win).pack(fill=tk.X, padx=10, pady=10)
        ttk.Label(win, text="局域网发现（mDNS）", font=("", 11, "bold")).pack(anchor=tk.W, padx=10)
        ttk.Label(win, text="扫描同一局域网里开了无线调试的设备，点一行直接填入连接地址。",
                  wraplength=430, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        mdns_row = ttk.Frame(win)
        mdns_row.pack(fill=tk.X, padx=10, pady=6)
        ttk.Button(mdns_row, text="扫描局域网设备",
                   command=self._do_mdns_discover).pack(side=tk.LEFT)
        self._mdns_msg_var = tk.StringVar(value="")
        ttk.Label(mdns_row, textvariable=self._mdns_msg_var).pack(side=tk.LEFT, padx=6)
        self._mdns_listbox = tk.Listbox(win, height=5)
        self._mdns_listbox.pack(fill=tk.X, padx=10, pady=(0, 6))
        self._mdns_listbox.bind("<<ListboxSelect>>", self._on_mdns_select)
        win.geometry("460x560")

    def _do_mdns_discover(self):
        if not self._adb_path:
            self._mdns_msg_var.set("ADB 未找到：请先在设置里指定 adb 路径。")
            return
        self._mdns_msg_var.set("正在扫描…")
        self._mdns_listbox.delete(0, tk.END)
        threading.Thread(target=bridge.discover_mdns_thread,
                         args=(self._adb_path, self.event_q), daemon=True).start()

    def _on_mdns_select(self, event):
        sel = self._mdns_listbox.curselection()
        if not sel:
            return
        dev = self._mdns_devices[sel[0]] if sel[0] < len(self._mdns_devices) else None
        if dev is None:
            return
        if dev.is_pairing:
            self._pair_host_var.set(dev.address)
            self._mdns_msg_var.set(f"已填入配对地址：{dev.address}，再输配对码点“开始配对”。")
        else:
            self._wifi_addr_var.set(dev.address)
            self._mdns_msg_var.set(f"已填入连接地址：{dev.address}，点“连接”即可。")

    def _do_wifi_connect(self):
        if not self._adb_path:
            self._wifi_msg_var.set("ADB 未找到：请先在设置里指定 adb 路径。")
            return
        addr = self._wifi_addr_var.get().strip()
        try:
            parse_ip_port(addr, default_port=5555)
        except ValueError as exc:
            self._wifi_msg_var.set(str(exc))
            return
        if (self.device_manager is None
                or self._device_manager_adb != self._adb_path):
            self.device_manager = bridge.make_device_manager(self._adb_path)
            self._device_manager_adb = self._adb_path
        if self.device_manager is None:
            self._wifi_msg_var.set("设备管理核心不可用，暂不能连接。")
            return
        self._wifi_msg_var.set(f"正在连接 {addr}…")
        threading.Thread(target=bridge.connect_wifi_thread,
                         args=(self.device_manager, addr, self.event_q),
                         daemon=True).start()

    def _do_pair(self):
        if not self._adb_path:
            self._pair_msg_var.set("ADB 未找到：请先在设置里指定 adb 路径。")
            return
        self._pair_msg_var.set("正在配对…（请保持手机无线调试页打开）")
        threading.Thread(target=bridge.pair_wifi_thread,
                         args=(self._adb_path, self._pair_host_var.get().strip(),
                               self._pair_code_var.get().strip(), self.event_q),
                         daemon=True).start()

    # -- 弹窗：手动添加 FTP 设备 ----------------------------------------------
    def _ftp_add_dialog(self):
        if self._ftp_add_win is not None and self._ftp_add_win.winfo_exists():
            self._ftp_add_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._ftp_add_win = win
        win.title("手动添加 FTP 设备")
        win.geometry("440x380")
        win.transient(self.root)
        fields: dict[str, tk.StringVar] = {}
        for label, key, default, show in (
                ("IP 地址", "host", "", None), ("端口", "port", "2121", None),
                ("用户名", "user", "anonymous", None),
                ("密码（可空）", "password", "", "*"),
                ("远程目录（可空，默认根目录）", "remote_dir", "", None)):
            ttk.Label(win, text=label).pack(anchor=tk.W, padx=10, pady=(6, 0))
            var = tk.StringVar(value=default)
            ttk.Entry(win, textvariable=var, show=show or "").pack(fill=tk.X, padx=10)
            fields[key] = var
        self._ftp_remember_var = tk.BooleanVar(
            value=self.settings.ftp_remember_password)
        ttk.Checkbutton(win, text="记住密码（明文存在本机设置文件中，仅本机可用）",
                        variable=self._ftp_remember_var).pack(anchor=tk.W, padx=10,
                                                             pady=(6, 0))
        # S2：远程目录浏览入口（调核心 list_remote_dir；失败回落手填）。
        ttk.Button(win, text="浏览远程目录…",
                   command=lambda: self._ftp_browse_dialog(fields)).pack(
                       anchor=tk.W, padx=10, pady=(6, 0))
        self._ftp_test_var = tk.StringVar(value="")
        ttk.Label(win, textvariable=self._ftp_test_var, wraplength=400,
                  justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=(4, 0))
        row = ttk.Frame(win)
        row.pack(fill=tk.X, padx=10, pady=10)
        ttk.Button(row, text="测试连接",
                   command=lambda: self._ftp_test_connection(fields)).pack(side=tk.LEFT)
        ttk.Button(row, text="确定添加",
                   command=lambda: self._ftp_confirm_add(win, fields)).pack(side=tk.RIGHT)
        ttk.Button(row, text="取消", command=win.destroy).pack(side=tk.RIGHT, padx=6)

    def _ftp_test_connection(self, fields: dict[str, tk.StringVar]):
        import socket
        host = fields["host"].get().strip()
        try:
            port = int(fields["port"].get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self._ftp_test_var.set("端口应在 1–65535 之间。")
            return
        if not host:
            self._ftp_test_var.set("请先填 IP 地址。")
            return

        def _work():
            try:
                with socket.create_connection((host, port), timeout=5) as sock:
                    sock.settimeout(2)
                    banner = sock.recv(256).decode("utf-8", errors="replace").strip()
                if banner.startswith("220"):
                    msg = f"连接正常：{banner}"
                elif banner:
                    msg = f"端口开着，但返回的不是 FTP 欢迎语（{banner}），可能不是 FTP 服务。"
                else:
                    msg = "端口开着，但没有返回 FTP 欢迎语，可能不是 FTP 服务。"
                self.event_q.put({"kind": "ftp_test", "detail": msg})
            except OSError as exc:
                self.event_q.put({"kind": "ftp_test",
                                  "detail": f"连不上 {host}:{port}：{exc}。"
                                            "请确认设备 FTP 服务已开启、手机与电脑在同一 WiFi。"})
        threading.Thread(target=_work, daemon=True).start()

    def _ftp_confirm_add(self, win: tk.Toplevel, fields: dict[str, tk.StringVar]):
        host = fields["host"].get().strip()
        try:
            port = int(fields["port"].get())
            if not 1 <= port <= 65535:
                raise ValueError
            from ..utils import is_valid_ipv4
            if not is_valid_ipv4(host):
                raise ValueError("IP 格式不对，如 192.168.1.10")
        except ValueError as exc:
            self._ftp_test_var.set(str(exc))
            return
        self.settings.ftp_remember_password = self._ftp_remember_var.get()
        ep = FtpEndpoint(host=host, port=port,
                         username=fields["user"].get().strip() or "anonymous",
                         password=fields["password"].get(),
                         remote_dir=fields["remote_dir"].get().strip(),
                         last_seen_at=time.time())
        self.ftp_endpoints[ep.key] = ep
        self._save_ftp_endpoints()
        if not any(d.id == ep.key for d in self.ftp_devices):
            self.ftp_devices.append(DeviceInfo(
                id=ep.key, connection_type=ConnectionType.FTP_ONLY,
                wifi_ip=host, is_online=True, is_selected=True,
                status=DeviceStatus.ONLINE, ftp_endpoint_key=ep.key))
        self._rebuild_devices()
        win.destroy()
        self.status_var.set(f"已添加 FTP 设备 {ep.key}。")

    # -- S2 远程目录浏览（只调核心 list_remote_dir）-------------------------
    def _ftp_browse_dialog(self, fields: dict[str, tk.StringVar]):
        host = fields["host"].get().strip()
        try:
            port = int(fields["port"].get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self._ftp_test_var.set("端口应在 1–65535 之间。")
            return
        if not host:
            self._ftp_test_var.set("请先填 IP 地址。")
            return
        if self._ftp_browse_win is not None and self._ftp_browse_win.winfo_exists():
            self._ftp_browse_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._ftp_browse_win = win
        win.title("浏览远程目录")
        win.geometry("520x420")
        win.transient(self.root)
        self._ftp_browse_fields = fields
        start_dir = fields["remote_dir"].get().strip() or "/"
        self._ftp_browse_dir_var = tk.StringVar(value=start_dir)
        ttk.Label(win, textvariable=self._ftp_browse_dir_var,
                  wraplength=500, justify=tk.LEFT).pack(anchor=tk.W,
                                                        padx=10, pady=(8, 0))
        self._ftp_browse_msg_var = tk.StringVar(value="正在列出远程目录…")
        ttk.Label(win, textvariable=self._ftp_browse_msg_var, wraplength=500,
                  justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        self._ftp_browse_listbox = tk.Listbox(win, height=14)
        self._ftp_browse_listbox.pack(fill=tk.BOTH, expand=True,
                                      padx=10, pady=6)
        self._ftp_browse_listbox.bind("<Double-1>", self._ftp_browse_enter)
        self._ftp_browse_entries: list[dict] = []
        row = ttk.Frame(win)
        row.pack(fill=tk.X, padx=10, pady=(0, 10))
        ttk.Button(row, text="进入选中目录",
                   command=self._ftp_browse_enter).pack(side=tk.LEFT)
        ttk.Button(row, text="选择此目录为目标",
                   command=self._ftp_browse_choose).pack(side=tk.LEFT, padx=6)
        ttk.Button(row, text="取消",
                   command=self._ftp_browse_close).pack(side=tk.RIGHT)
        self._ftp_browse_refresh()

    def _ftp_browse_endpoint(self):
        fields = self._ftp_browse_fields or {}
        host = fields.get("host").get().strip() if fields.get("host") else ""
        try:
            port = int(fields.get("port").get()) if fields.get("port") else 2121
        except ValueError:
            port = 2121
        user = fields.get("user").get().strip() if fields.get("user") else "anonymous"
        pw = fields.get("password").get() if fields.get("password") else ""
        return FtpEndpoint(host=host, port=port, username=user or "anonymous",
                           password=pw)

    def _ftp_browse_refresh(self):
        """按当前目录调核心列目录（后台线程，结果走 ftp_browse 事件）。"""
        if getattr(self, "_ftp_browse_msg_var", None) is not None:
            self._ftp_browse_msg_var.set("正在列出远程目录…")
        current = self._ftp_browse_dir_var.get().strip() or "/"
        threading.Thread(target=bridge.list_remote_dir_thread,
                         args=(self._ftp_browse_endpoint(), current,
                               self.event_q),
                         daemon=True).start()

    def _fill_ftp_browse_list(self, remote_dir: str, entries: list[dict]):
        """ftp_browse 事件回来后填列表：目录在前；同名 APK 提示覆盖。"""
        if getattr(self, "_ftp_browse_listbox", None) is None:
            return
        self._ftp_browse_entries = list(entries)
        self._ftp_browse_dir_var.set(remote_dir or "/")
        lb = self._ftp_browse_listbox
        lb.delete(0, tk.END)
        for e in sorted(entries, key=lambda x: (not x.get("is_dir"), x.get("name", ""))):
            size = e.get("size")
            label = (f"[目录] {e['name']}" if e.get("is_dir")
                     else f"{e['name']}" + (f"（{format_size(size)}）"
                                            if size is not None else ""))
            lb.insert(tk.END, label)
        # S2：显示已有的同名 APK，提示覆盖。
        names = {e.get("name") for e in entries}
        clash = sorted({a.file_name for a in self.apks
                        if a.is_selected and a.file_name in names})
        if clash:
            self._ftp_browse_msg_var.set(
                "注意：该目录已有同名文件 " + "、".join(clash) + "，传包会覆盖它。")
        else:
            self._ftp_browse_msg_var.set(
                f"共 {len(entries)} 项。双击目录进入；点“选择此目录为目标”即用该目录。")

    def _ftp_browse_enter(self, event=None):
        lb = getattr(self, "_ftp_browse_listbox", None)
        if lb is None:
            return
        sel = lb.curselection()
        if not sel:
            return
        entry = self._ftp_browse_entries[sel[0]] \
            if sel[0] < len(getattr(self, "_ftp_browse_entries", [])) else None
        if entry is None or not entry.get("is_dir"):
            return
        current = (self._ftp_browse_dir_var.get() or "/").strip("/")
        nxt = f"/{current}/{entry['name']}" if current else f"/{entry['name']}"
        self._ftp_browse_dir_var.set(nxt)
        self._ftp_browse_refresh()

    def _ftp_browse_choose(self):
        fields = getattr(self, "_ftp_browse_fields", None)
        if fields is not None and "remote_dir" in fields:
            fields["remote_dir"].set(
                self._ftp_browse_dir_var.get().strip())
            self.status_var.set(
                f"远程目录已选为：{self._ftp_browse_dir_var.get().strip() or '/'}。")
        self._ftp_browse_close()

    def _ftp_browse_close(self):
        win = getattr(self, "_ftp_browse_win", None)
        self._ftp_browse_win = None
        self._ftp_browse_listbox = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    # -- 弹窗：设置 -------------------------------------------------------------
    def _settings_dialog(self):
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("设置")
        win.geometry("520x640")
        win.transient(self.root)
        s = self.settings
        vars_: dict[str, tk.Variable] = {
            "install_replace": tk.BooleanVar(value=s.install_replace),
            "grant_permissions": tk.BooleanVar(value=s.grant_permissions),
            "allow_downgrade": tk.BooleanVar(value=s.allow_downgrade),
            "allow_test_packages": tk.BooleanVar(value=s.allow_test_packages),
            "launch_after_install": tk.BooleanVar(value=s.launch_after_install),
            "ftp_remember_password": tk.BooleanVar(value=s.ftp_remember_password),
        }
        ttk.Label(win, text="安装选项", font=("", 11, "bold")).pack(anchor=tk.W,
                                                              padx=10, pady=(10, 0))
        for key, text in (
                ("install_replace", "覆盖安装（-r，默认开）"),
                ("grant_permissions", "授予权限（-g，默认开）"),
                ("allow_downgrade", "允许降级（-d，默认关；开启时可能丢失应用数据）"),
                ("allow_test_packages", "测试包（-t，默认关）"),
                ("launch_after_install", "安装后启动（默认关；多台设备会同时打开应用）")):
            ttk.Checkbutton(win, text=text, variable=vars_[key]).pack(anchor=tk.W,
                                                                     padx=10)
        ttk.Label(win, text="并发", font=("", 11, "bold")).pack(anchor=tk.W,
                                                            padx=10, pady=(10, 0))
        spins: dict[str, tk.Spinbox] = {}
        for key, text, lo, hi, default in (
                ("usb_concurrency", "USB 并发（1–16）", 1, 16, s.usb_concurrency),
                ("wifi_concurrency", "WiFi 并发（1–8）", 1, 8, s.wifi_concurrency),
                ("ftp_concurrency", "FTP 并行数（1–4，建议 ≤3）", 1, 4, s.ftp_concurrency),
                ("global_concurrency", "全局并发上限（1–16）", 1, 16, s.global_concurrency)):
            row = ttk.Frame(win)
            row.pack(fill=tk.X, padx=10, pady=2)
            ttk.Label(row, text=text).pack(side=tk.LEFT)
            sp = tk.Spinbox(row, from_=lo, to=hi, width=5)
            sp.delete(0, tk.END)
            sp.insert(0, str(default))
            sp.pack(side=tk.RIGHT)
            spins[key] = sp
        ttk.Label(win, text="ADB 路径", font=("", 11, "bold")).pack(anchor=tk.W,
                                                              padx=10, pady=(10, 0))
        ttk.Label(win, text="留空为自动查找（PATH → 常见 SDK 路径 → 自带 platform-tools）。",
                  wraplength=480, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        adb_row = ttk.Frame(win)
        adb_row.pack(fill=tk.X, padx=10, pady=4)
        adb_var = tk.StringVar(value=s.adb_path or "")
        ttk.Entry(adb_row, textvariable=adb_var).pack(side=tk.LEFT, fill=tk.X,
                                                      expand=True)

        def _browse_adb():
            p = filedialog.askopenfilename(
                title="选择 adb", filetypes=[("adb", "adb.exe"), ("全部文件", "*.*")])
            if p:
                adb_var.set(p)
        ttk.Button(adb_row, text="浏览…", command=_browse_adb).pack(side=tk.LEFT, padx=4)
        ttk.Label(win, text="FTP", font=("", 11, "bold")).pack(anchor=tk.W,
                                                             padx=10, pady=(10, 0))
        ttk.Label(win, text="远程目录（默认根目录；不存在时首次推送会尝试创建，"
                            "失败则回落根目录）。",
                  wraplength=480, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        ftp_dir_var = tk.StringVar(value=s.ftp_remote_dir_default)
        ttk.Entry(win, textvariable=ftp_dir_var).pack(fill=tk.X, padx=10, pady=2)
        # P2-12：FTP 限速（MB/s，0=不限），存 settings.ftp_speed_limit_mbps，
        # 传给 FtpPushEngine（见 core_bridge.EngineRunner）。
        speed_row = ttk.Frame(win)
        speed_row.pack(fill=tk.X, padx=10, pady=2)
        ttk.Label(speed_row, text="FTP 限速（MB/s，0=不限）").pack(side=tk.LEFT)
        ftp_speed_var = tk.StringVar(value=str(s.ftp_speed_limit_mbps))
        ttk.Entry(speed_row, textvariable=ftp_speed_var, width=8).pack(
            side=tk.LEFT, padx=4)
        ttk.Checkbutton(win, text="记住 FTP 密码（明文存在本机设置文件中，仅本机可用）",
                        variable=vars_["ftp_remember_password"]).pack(anchor=tk.W,
                                                                     padx=10)
        ttk.Label(win, text="扫描", font=("", 11, "bold")).pack(anchor=tk.W,
                                                             padx=10, pady=(10, 0))
        scan_row = ttk.Frame(win)
        scan_row.pack(fill=tk.X, padx=10, pady=2)
        ttk.Label(scan_row, text="并发").pack(side=tk.LEFT)
        scan_w_var = tk.StringVar(value=str(s.scan_workers))
        ttk.Entry(scan_row, textvariable=scan_w_var, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Label(scan_row, text="单点超时（秒）").pack(side=tk.LEFT)
        scan_t_var = tk.StringVar(value=str(s.scan_tcp_timeout))
        ttk.Entry(scan_row, textvariable=scan_t_var, width=6).pack(side=tk.LEFT, padx=4)
        # v4 M9/M10：外观与设备（跟随系统主题 + USB 插拔自动刷新）。
        ttk.Label(win, text="外观与设备", font=("", 11, "bold")).pack(anchor=tk.W,
                                                                padx=10, pady=(10, 0))
        theme_row = ttk.Frame(win)
        theme_row.pack(fill=tk.X, padx=10, pady=2)
        ttk.Label(theme_row, text="主题").pack(side=tk.LEFT)
        theme_var = tk.StringVar(value={
            "follow_system": "跟随系统", "light": "浅色", "dark": "深色",
        }.get(str(getattr(s, "theme_mode", "light") or "light").strip().lower(), "浅色"))
        ttk.Combobox(theme_row, textvariable=theme_var, width=10,
                     state="readonly",
                     values=["跟随系统", "浅色", "深色"]).pack(side=tk.LEFT, padx=4)
        track_var = tk.BooleanVar(
            value=bool(getattr(s, "track_devices_enabled", False)))
        ttk.Checkbutton(win, text="USB 插拔自动刷新（插上线就自动刷新设备列表；默认关闭）",
                        variable=track_var).pack(anchor=tk.W, padx=10)
        btns = ttk.Frame(win)
        btns.pack(fill=tk.X, padx=10, pady=14)

        def _save():
            for key, var in vars_.items():
                setattr(s, key, var.get())
            for key, sp in spins.items():
                try:
                    setattr(s, key, int(sp.get()))
                except ValueError:
                    pass
            s.adb_path = adb_var.get().strip() or None
            s.ftp_remote_dir_default = ftp_dir_var.get().strip()
            try:
                s.ftp_speed_limit_mbps = max(
                    0.0, min(1000.0, float(ftp_speed_var.get())))
            except ValueError:
                pass
            try:
                s.scan_workers = int(scan_w_var.get())
            except ValueError:
                pass
            try:
                s.scan_tcp_timeout = float(scan_t_var.get())
            except ValueError:
                pass
            s.theme_mode = {"跟随系统": "follow_system", "浅色": "light",
                            "深色": "dark"}.get(theme_var.get(), "light")
            s.track_devices_enabled = bool(track_var.get())
            self._save_settings()
            self._apply_saved_theme()
            self._sync_device_watcher()
            self._check_adb_status()
            win.destroy()
            self.status_var.set("设置已保存。")
        ttk.Button(btns, text="保存", command=_save).pack(side=tk.RIGHT)
        ttk.Button(btns, text="取消", command=win.destroy).pack(side=tk.RIGHT, padx=6)

    # -- 运行 / 取消 / 暂停 / 重试 / 导出 --------------------------------------
    def _start_run(self):
        if self.running:
            return
        adb_devs = [d for d in self.devices if d.is_selected]
        ftp_devs = [d for d in self.ftp_devices if d.is_selected]
        apks = [a for a in self.apks if a.is_selected]
        if (not adb_devs and not ftp_devs) or not apks:
            return
        if adb_devs and not self._adb_path:
            messagebox.showwarning("ADB 未找到",
                                   "未找到 adb。请先安装 platform-tools 或在设置里指定 adb 路径。")
            return
        options = bridge.build_options(self.settings)
        # 预检只对 ADB 设备跑（FTP 设备无 adb 状态可查）。
        problems = bridge.precheck_problems(adb_devs, apks, options) if adb_devs else []
        if problems:
            messagebox.showwarning("开始前检查未通过", "\n".join(f"• {p}" for p in problems))
            self.status_var.set("开始前检查未通过：" + "；".join(problems))
            return
        if ftp_devs:
            off = [d for d in ftp_devs if not d.is_online]
            if off:
                messagebox.showwarning(
                    "设备可能已下线",
                    "以下 FTP 设备刚才扫描到、现在可能已下线，仍会尝试连接，"
                    "连不上时会标“已跳过”：\n" +
                    "\n".join(d.id for d in off[:5]))
        # P1-5（S1）：ADB 设备先调一次 storage_precheck（每台最多等 5 秒，
        # 查不到放行），在后台线程里跑，不冻界面；结果回来再决定是否开跑。
        # FTP 专属批次不走这一步。
        self._pending_run = {"adb_devs": adb_devs, "ftp_devs": ftp_devs,
                             "apks": apks}
        if adb_devs:
            self.summary_var.set("正在预检设备剩余空间…")
            self.status_var.set("正在预检设备剩余空间（每台最多 5 秒，查不到放行）…")
            threading.Thread(target=bridge.storage_precheck_thread,
                             args=(self._adb_path, adb_devs, apks, self.event_q),
                             daemon=True).start()
            return
        self._begin_run_after_precheck([])

    def _begin_run_after_precheck(self, storage_problems: list[str]):
        """存储预检回来后的继续流程：超了的弹确认（取消则不开跑），
        确认后继续的把问题记下来（行里已无处标红——任务行尚未建出，
        确认文案与日志里明写哪台空间不足）。"""
        pending = self._pending_run or {}
        self._pending_run = None
        adb_devs = pending.get("adb_devs", [])
        ftp_devs = pending.get("ftp_devs", [])
        apks = pending.get("apks", [])
        if not adb_devs and not ftp_devs:
            return
        if storage_problems:
            self._storage_warnings = dict(
                getattr(self, "_storage_by_device", {}) or {})
            if not messagebox.askyesno(
                    "空间可能不足，仍要开始吗？",
                    "存储预检发现以下问题：\n" +
                    "\n".join(f"• {p}" for p in storage_problems) +
                    "\n\n点“是”仍会尝试安装（装到一半可能失败），"
                    "点“否”先去设备上清理空间。"):
                self.status_var.set("已取消开始：设备空间不足，请先清理后再试。")
                self._log("开始安装已取消（存储预检：空间不足）。")
                return
            self._log("存储预检有空间不足的设备，用户确认仍继续："
                      + "；".join(storage_problems))
        # 混合批次（M3）：ADB 阶段先跑，FTP 阶段后跑；结果汇总时 SUCCESS 与
        # PUSHED 分开计，绝不混淆。
        self._run_phases = []
        if adb_devs:
            self._run_phases.append({"mode": InstallMode.ADB, "devices": adb_devs,
                                     "apks": apks})
        if ftp_devs:
            self._run_phases.append({"mode": InstallMode.FTP, "devices": ftp_devs,
                                     "apks": apks})
        self._mixed_run = len(self._run_phases) > 1
        self._run_phase_idx = 0
        self.running = True
        self._run_started_at = time.monotonic()
        self._task_started.clear()
        self.results.clear()
        self.result_order.clear()
        self._verify_pending = 0
        self._verify_counts = {"verified": 0, "mismatch": 0, "unverified": 0}
        self._rebuild_results()
        self.main_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.pause_btn.configure(state=tk.NORMAL, text="暂停")
        self.progress.configure(value=0, maximum=100)
        self._begin_phase(0)

    def _begin_phase(self, idx: int):
        phase = self._run_phases[idx]
        self.mode = phase["mode"]
        self._apply_mode_ui()
        self.summary_var.set("正在开始…" if self.mode == InstallMode.ADB
                             else "正在开始传包…")
        self.runner.start(self.mode, phase["devices"], phase["apks"],
                          self.settings, adb_path=self._adb_path,
                          endpoints=dict(self.ftp_endpoints))

    def _toggle_pause(self):
        """M10 暂停/继续：暂停只在任务边界生效，在跑的任务跑完当前这一个
        后停住，排队的保持等待；继续后接着跑。"""
        if not self.running:
            return
        if self.runner.is_paused:
            self.runner.resume()
            self.pause_btn.configure(text="暂停")
            self.summary_var.set("已继续。")
            self._log("已继续运行。")
        else:
            self.runner.pause()
            self.pause_btn.configure(text="继续")
            done = sum(1 for r in self.results.values()
                       if r["status"] in (InstallStatus.SUCCESS, InstallStatus.FAILED,
                                          InstallStatus.SKIPPED, InstallStatus.PUSHED,
                                          InstallStatus.UNVERIFIED))
            todo = len(self.results) - done
            self.summary_var.set(f"已暂停：已完成 {done} 个，待继续 {todo} 个。")
            self._log(f"已暂停：已完成 {done} 个，待继续 {todo} 个。")

    def _cancel_run(self):
        if not self.running:
            return
        # P1-11 取消语义（保留真取消，与代码一致）：进行中的任务会被中断，
        # 排队的标“已跳过”。
        self.cancel_btn.configure(state=tk.DISABLED, text="正在取消…")
        self.pause_btn.configure(state=tk.DISABLED)
        self.summary_var.set("正在取消：进行中的任务会被中断，排队的标“已跳过”…")
        self.runner.cancel()

    def _finish_run(self, summary=None):
        # 混合批次：还有下一阶段时，先跑下一阶段，不做最终汇总。
        if self._mixed_run and self._run_phase_idx + 1 < len(self._run_phases):
            self._run_phase_idx += 1
            self._begin_phase(self._run_phase_idx)
            return
        was_running = self.running
        self.running = False
        self.cancel_btn.configure(state=tk.DISABLED, text="取消")
        self.pause_btn.configure(state=tk.DISABLED, text="暂停")
        self._update_counts()
        if not was_running:
            return
        elapsed = time.monotonic() - self._run_started_at
        rows = list(self.results.values())
        ok = sum(1 for r in rows if r["status"] == InstallStatus.SUCCESS)
        pushed = sum(1 for r in rows if r["status"] == InstallStatus.PUSHED)
        failed = sum(1 for r in rows if r["status"] == InstallStatus.FAILED)
        skipped = sum(1 for r in rows if r["status"] == InstallStatus.SKIPPED)
        # P1-6 对照：汇总里 UNVERIFIED 单独计数，不再被当成“成功/无事发生”。
        unverified = sum(1 for r in rows
                         if r["status"] == InstallStatus.UNVERIFIED)
        unverified_text = f" · {unverified} 未校验" if unverified else ""
        if self._mixed_run:
            text = (f"完成：{ok} 成功 · {pushed} 已送达 · {failed} 失败 · "
                    f"{skipped} 已跳过{unverified_text}。失败的可以点“仅重试失败项”。"
                    f"用时 {format_duration(elapsed)}")
        elif pushed and not ok:
            if failed == 0 and skipped == 0 and unverified == 0:
                text = (f"已送达 {pushed} 个文件到设备。请在设备上打开 MT 管理器安装。"
                        f"用时 {format_duration(elapsed)}")
            else:
                text = (f"完成：已送达 {pushed} · 推送失败 {failed} · 已跳过 {skipped}"
                        f"{unverified_text}。"
                        f"失败的可以点“仅重试失败项”。用时 {format_duration(elapsed)}")
        else:
            total = len(rows)
            if failed == 0 and skipped == 0 and unverified == 0 and total:
                text = f"全部完成：{total} 次安装全部成功，用时 {format_duration(elapsed)}。"
            else:
                text = (f"完成：{ok} 成功 · {failed} 失败 · {skipped} 已跳过"
                        f"{unverified_text}。"
                        f"失败的可以点“仅重试失败项”。用时 {format_duration(elapsed)}")
        self.summary_var.set(text)
        self.status_var.set(text)
        self._log(text)
        self._append_history(elapsed)
        self._update_rerun_last_state()
        self._start_verify()

    def _append_history(self, elapsed: float):
        """M5：每次运行结束自动记一条历史（v4 M3：走核心 HistoryStore，
        与 Qt 共用 history.json；只存元数据，不存 APK 文件与密码）。
        记录形状与 Qt 一致（核心 build_run_record）；mode 写回 UI 模式串，
        混合批次为小写 "mixed"（与 Qt 的写法一致，便于跨界面删/查）。"""
        rows = list(self.results.values())
        tasks = list(self.runner.tasks)
        try:
            if tasks:
                from ..models import RunSummary

                def _ver_count(want: str) -> int:
                    return sum(1 for t in tasks
                               if str(getattr(getattr(t, "verification", None),
                                              "value", "")) == want)

                summary = RunSummary(
                    mode=(InstallMode.FTP if self.mode == InstallMode.FTP
                          else InstallMode.ADB),
                    total=len(tasks),
                    success=sum(1 for r in rows
                                if r["status"] == InstallStatus.SUCCESS),
                    pushed=sum(1 for r in rows
                               if r["status"] == InstallStatus.PUSHED),
                    failed=sum(1 for r in rows
                               if r["status"] == InstallStatus.FAILED),
                    skipped=sum(1 for r in rows
                                if r["status"] == InstallStatus.SKIPPED),
                    verified=_ver_count("VERIFIED"),
                    mismatch=_ver_count("MISMATCH"),
                    unverified=_ver_count("UNVERIFIED"),
                    started_at=time.time() - elapsed,
                    ended_at=time.time())
                record = bridge.build_run_record(summary, tasks)
            else:
                # 引擎未产出任务对象时仍按核心记录形状记一条（任务明细为空）。
                record = {
                    "started_at": time.time() - elapsed,
                    "ended_at": time.time(),
                    "duration": round(elapsed, 2),
                    "mode": self.mode.value,
                    "preset": "",
                    "total": len(rows),
                    "success": sum(1 for r in rows
                                   if r["status"] == InstallStatus.SUCCESS),
                    "pushed": sum(1 for r in rows
                                  if r["status"] == InstallStatus.PUSHED),
                    "failed": sum(1 for r in rows
                                  if r["status"] == InstallStatus.FAILED),
                    "skipped": sum(1 for r in rows
                                   if r["status"] == InstallStatus.SKIPPED),
                    "verified": 0, "mismatch": 0, "unverified": 0,
                    "cancelled": False, "by_mode": {}, "tasks": [],
                    "device_ids": sorted({self._device_id_of(r["device"])
                                          for r in rows}),
                    "apk_keys": sorted({self._apk_key_of(r["apk"])
                                        for r in rows}),
                }
            # 核心 RunSummary.mode 只有 ADB/FTP；build 后把 mode 改回 UI 模式串。
            record["mode"] = "mixed" if self._mixed_run else self.mode.value.lower()
            bridge.record_history_run(record, self.store.path)
        except Exception as exc:  # noqa: BLE001 - 历史写失败不影响主流程
            log.warning("写安装历史失败：%s", exc)

    def _device_id_of(self, display: str) -> str:
        for d in list(self.devices) + list(self.ftp_devices):
            if d.display_name == display:
                return d.id
        return display

    def _apk_key_of(self, display: str) -> str:
        for a in self.apks:
            if a.display_name == display and a.package_name:
                return f"{a.package_name}|{a.version_code or ''}|{a.path}"
        return display

    def _start_verify(self):
        """M1：ADB 安装成功后逐台核对版本。核对失败不改 SUCCESS，只追加
        验证标记（✓ 已验证 / ⚠ 版本不符 / ? 无法验证）。"""
        if not self._adb_path:
            return
        checks = []
        for tid in self.result_order:
            r = self.results[tid]
            if r["status"] != InstallStatus.SUCCESS or r["mode"] != "ADB":
                continue
            task = self.runner.find_task(tid)
            if task is None or task.device is None or task.apk is None:
                continue
            if not task.apk.package_name:
                continue
            checks.append({"task_id": tid, "device_id": task.device.id,
                           "package": task.apk.package_name,
                           "version_name": task.apk.version_name,
                           "version_code": task.apk.version_code})
        if not checks:
            return
        self._verify_pending = len(checks)
        self._verify_counts = {"verified": 0, "mismatch": 0, "unverified": 0}
        self.status_var.set(f"正在核对已安装版本（{len(checks)} 项）…")
        threading.Thread(target=bridge.verify_installed_thread,
                         args=(self._adb_path, checks, self.event_q),
                         daemon=True).start()

    # -- P1-4 单任务取消：结果行“跳过这一项” -------------------------------
    def _on_result_right_click(self, event):
        tid = self.result_tree.identify_row(event.y)
        if not tid or tid not in self.results or tid.startswith("summary|"):
            return
        r = self.results[tid]
        if not self.running or r["status"] not in (
                InstallStatus.PENDING, InstallStatus.RUNNING):
            return
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="跳过这一项",
                         command=lambda: self._skip_task(tid))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _skip_selected_results(self):
        sel = [iid for iid in self.result_tree.selection()
               if iid in self.results and not iid.startswith("summary|")]
        if not sel:
            self.status_var.set("请先在结果表里选一行要跳过的任务。")
            return
        for tid in sel:
            self._skip_task(tid)

    def _skip_task(self, task_id: str) -> bool:
        """P1-4：接核心 cancel_task。排队的直接标 SKIPPED；在跑的先标
        “正在跳过…”，引擎中断后发来的 SKIPPED 事件再定稿（避免引擎
        随后把行翻回 FAILED）。引擎里找不到该任务时返回 False。"""
        row = self.results.get(task_id)
        if row is None:
            return False
        if not self.running or row["status"] not in (
                InstallStatus.PENDING, InstallStatus.RUNNING):
            self.status_var.set("该任务已结束或未在运行，无法跳过。")
            return False
        if not bridge.skip_task(self.runner, task_id):
            self.status_var.set("该任务不在当前运行引擎中，无法跳过。")
            return False
        if row["status"] == InstallStatus.PENDING:
            row["status"] = InstallStatus.SKIPPED
            row["message"] = "已跳过（手动跳过）"
            self._rebuild_results()
        else:
            row["message"] = "正在跳过…"
            self._rebuild_results()
        self._log(f"已跳过任务：{row['device']} × {row['apk']}。")
        return True

    def _retry_failed(self):
        failed = [r for r in self.results.values()
                  if r["status"] == InstallStatus.FAILED]
        if not failed:
            self.status_var.set("暂无失败项可重试。")
            return
        if not self.runner.retry_failed():
            self.status_var.set("重试失败：引擎未启动或没有可重试的失败项。")
            return
        self.running = True
        self.main_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.pause_btn.configure(state=tk.NORMAL, text="暂停")
        self.status_var.set(f"正在重试 {len(failed)} 个失败项…")

    def _export_csv(self):
        if not self.results:
            messagebox.showinfo("没有结果", "还没有安装结果可导出。")
            return
        tasks = self.runner.tasks
        if not tasks:
            messagebox.showinfo("无法导出", "引擎未产出任务对象，无法导出 CSV。")
            return
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = filedialog.asksaveasfilename(
            title="导出结果", defaultextension=".csv",
            initialfile=f"install_log_{stamp}.csv",
            filetypes=[("CSV 文件", "*.csv"), ("HTML 报告", "*.html"),
                       ("全部文件", "*.*")])
        if not path:
            return
        try:
            if str(path).lower().endswith(".html"):
                # v4 M6：HTML 汇总报告（单文件、内联样式，每台设备一行）。
                bridge.export_results_html(tasks, Path(path))
            else:
                # 只走核心导出（PUSHED 写“已推送”，不写“成功”）。
                bridge.export_results_csv(tasks, Path(path))
            self.status_var.set(f"已导出：{path}")
        except (OSError, ValueError) as exc:
            messagebox.showerror("导出失败", f"写文件失败：{exc}")

    def _rerun_single(self, task_id: str):
        """M6 第二步：卸载成功后，只重装这一行（不清空已有结果）。"""
        task = self.runner.find_task(task_id)
        if task is None or task.device is None or task.apk is None:
            self.status_var.set("找不到该任务，无法重装。")
            return
        row = self.results.get(task_id)
        if row is not None:
            row["status"] = InstallStatus.PENDING
            row["message"] = "卸载旧版后重新安装…"
            row["verify_text"] = ""
        self._run_phases = [{"mode": task.mode, "devices": [task.device],
                             "apks": [task.apk]}]
        self._mixed_run = False
        self._run_phase_idx = 0
        self.running = True
        self._run_started_at = time.monotonic()
        self.main_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.pause_btn.configure(state=tk.NORMAL, text="暂停")
        self._rebuild_results()
        self._begin_phase(0)

    # -- 预设（M2）/ 历史（M5）/ 已装版本对比（M4）--------------------------
    # v4 M3：预设与历史全部走核心存储（bridge → PresetStore/HistoryStore，
    # 与 Qt 共用 presets.json/history.json）；tk_state.json 不再存这两项。
    def _preset_names(self) -> list[str]:
        return bridge.list_preset_names(self.store.path)

    def _save_preset_dialog(self):
        name = simpledialog.askstring("保存为预设", "给这次运行起个预设名（如“门店标配”）：",
                                      parent=self.root)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        try:
            bridge.save_preset_from_selection(
                name, list(self.devices) + list(self.ftp_devices),
                list(self.apks),
                {"replace": self.settings.install_replace,
                 "grant": self.settings.grant_permissions,
                 "downgrade": self.settings.allow_downgrade,
                 "test_only": self.settings.allow_test_packages,
                 "launch_after": self.settings.launch_after_install},
                self.mode.value.lower(), self.store.path)
        except ValueError as exc:
            messagebox.showwarning("保存预设失败", str(exc))
            return
        self.preset_cb.configure(values=self._preset_names())
        self.preset_var.set(name)
        self.status_var.set(f"已保存预设“{name}”。")

    def _select_from_resolve(self, result: dict) -> list[str]:
        """按核心 resolve() 的结果设置选中态；返回缺失项描述列表。
        匹配规则与 Qt 一致（设备按序列号/IP/备注，APK 按包名+版本码；
        与旧 Tk 的区别：APK 有版本码时不再按原路径回落——以核心为准）。"""
        matched_dev_ids = {d.id for d in result["devices"]}
        for d in list(self.devices) + list(self.ftp_devices):
            d.is_selected = d.id in matched_dev_ids
        matched_apk_ids = {id(a) for a in result["apks"]}
        for a in self.apks:
            a.is_selected = id(a) in matched_apk_ids
        missing = [f"设备 {(f'分组“{d.group}”' if getattr(d, 'group', '') else (d.remark or d.device_id))} 不在当前列表"
                   for d in result["missing_devices"]]
        missing += [f"APK {a.package_name or a.path} 未找到"
                    for a in result["missing_apks"]]
        return missing

    def _apply_preset_options(self, opts: dict):
        """把预设里的安装选项写回设置。Qt 存 "test"/"launch"，旧 Tk 存
        "test_only"/"launch_after"，两种键名都认。"""
        if not opts:
            return
        self.settings.install_replace = bool(opts.get("replace", True))
        self.settings.grant_permissions = bool(opts.get("grant", True))
        self.settings.allow_downgrade = bool(opts.get("downgrade", False))
        self.settings.allow_test_packages = bool(
            opts.get("test_only", opts.get("test", False)))
        self.settings.launch_after_install = bool(
            opts.get("launch_after", opts.get("launch", False)))
        self._save_settings()

    def _apply_preset(self):
        name = self.preset_var.get().strip()
        preset = bridge.load_preset(name, self.store.path) if name else None
        if not name or preset is None:
            self.status_var.set("请先在预设下拉里选一个已保存的预设。")
            return
        result = bridge.resolve_preset(
            preset, list(self.devices) + list(self.ftp_devices),
            list(self.apks), self.store.path)
        missing = self._select_from_resolve(result)
        self._apply_preset_options(preset.get("options", {}))
        mode = str(preset.get("mode") or "").lower()
        if mode == "adb":
            self.mode = InstallMode.ADB
        elif mode == "ftp":
            self.mode = InstallMode.FTP
        # "mixed" 不改 mode：混合由 ADB/FTP 两路的选中情况决定。
        self._apply_mode_ui()
        self._rebuild_devices()
        self._rebuild_apks()
        if missing:
            messagebox.showwarning("预设里有缺失项",
                                   "以下预设内容当前找不到，已列出，未静默跳过：\n" +
                                   "\n".join(missing[:10]))
        self.status_var.set(f"已应用预设“{name}”（{len(result['apks'])} 个 APK 已匹配）。"
                            + (" 有缺失项，见弹窗。" if missing else ""))

    def _delete_preset(self):
        name = self.preset_var.get().strip()
        if not name:
            self.status_var.set("请先选一个要删除的预设。")
            return
        if not messagebox.askyesno("删除预设", f"确定删除预设“{name}”吗？"):
            return
        if not bridge.delete_preset(name, self.store.path):
            self.status_var.set(f"预设“{name}”找不到了。")
            return
        self.preset_cb.configure(values=self._preset_names())
        self.preset_var.set("")
        self.status_var.set(f"已删除预设“{name}”。")

    def _history_dialog(self):
        if self._history_win is not None and self._history_win.winfo_exists():
            self._history_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._history_win = win
        win.title("安装历史（保留 90 天）")
        win.geometry("760x420")
        win.transient(self.root)
        tree = ttk.Treeview(win, columns=("time", "mode", "counts", "devices", "apks"),
                            show="headings", selectmode="browse")
        for cid, title, width in (("time", "时间", 140), ("mode", "模式", 70),
                                  ("counts", "结果", 170), ("devices", "设备", 170),
                                  ("apks", "APK", 200)):
            tree.heading(cid, text=title)
            tree.column(cid, width=width, stretch=(cid in ("devices", "apks")))
        tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self._refresh_history_tree(tree)
        self._history_tree = tree
        row = ttk.Frame(win)
        row.pack(fill=tk.X, padx=10, pady=(0, 10))
        ttk.Button(row, text="重跑这批",
                   command=self._rerun_history).pack(side=tk.LEFT)
        # S4：Tk 历史单条删除（抄 Qt 的 delete_history_entry，走核心接口）。
        ttk.Button(row, text="删除选中",
                   command=lambda: self._delete_history_selected(tree)).pack(
                       side=tk.LEFT, padx=6)
        ttk.Button(row, text="关闭", command=win.destroy).pack(side=tk.RIGHT)
        ttk.Label(win, text="重跑：按设备 id 与 APK 包名+版本码匹配当前列表，"
                            "找不到的会列出来，不静默跳过。",
                  wraplength=720, justify=tk.LEFT).pack(anchor=tk.W, padx=10,
                                                       pady=(0, 8))

    def _refresh_history_tree(self, tree) -> None:
        """按核心 history.json 重填历史树（删除后刷新用）。"""
        tree.delete(*tree.get_children())
        history = bridge.list_history(100, self.store.path)
        for i, h in enumerate(history):
            devs, apks = _history_display_names(h)
            tree.insert("", tk.END, iid=str(i), values=(
                time.strftime("%Y-%m-%d %H:%M", time.localtime(h.get("ended_at", 0))),
                str(h.get("mode", "")).upper(),
                f"{h.get('success', 0)} 成功 · {h.get('pushed', 0)} 已送达 · "
                f"{h.get('failed', 0)} 失败 · {h.get('skipped', 0)} 跳过",
                "、".join(devs[:3]),
                "、".join(apks[:3])))

    def _delete_history_selected(self, tree) -> None:
        """S4：删选中那一条历史（走核心 delete_history_entry，与 Qt 同接口；
        删后 Qt 也看不到）。"""
        sel = tree.selection()
        if not sel:
            self.status_var.set("请先在历史里选一条要删除的记录。")
            return
        history = bridge.list_history(100, self.store.path)
        idx = int(sel[0])
        if idx >= len(history):
            return
        rec = history[idx]
        if not messagebox.askyesno(
                "删除这条历史",
                "确定删除这条安装历史吗？只删记录，不删 APK 文件。"):
            return
        if bridge.delete_history_entry(rec, self.store.path):
            self._refresh_history_tree(tree)
            self._update_rerun_last_state()
            self.status_var.set("已删除该条历史记录。")
        else:
            self.status_var.set("删除失败：该条记录找不到了。")

    def _update_rerun_last_state(self) -> None:
        """S6：无历史记录时“重跑上次”按钮标灰；有记录时可用。"""
        btn = getattr(self, "rerun_last_btn", None)
        if btn is None:
            return
        try:
            has = bool(bridge.list_history(1, self.store.path))
        except Exception:  # noqa: BLE001 - 历史读失败时按无记录处理
            has = False
        btn.configure(state=tk.NORMAL if has else tk.DISABLED)

    def _rerun_last(self):
        """S6：首页“重跑上次”——读最新一条历史恢复上次设备+APK+选项，
        缺失的标出来（弹窗列出），确认后才跑。"""
        if self.running:
            messagebox.showwarning("运行中", "请等当前批次跑完再重跑上次。")
            return
        history = bridge.list_history(1, self.store.path)
        if not history:
            messagebox.showinfo("没有上次运行", "还没有安装历史记录，无法重跑上次。")
            self._update_rerun_last_state()
            return
        rec = history[0]
        result = bridge.resolve_preset(
            _history_record_to_preset(rec),
            list(self.devices) + list(self.ftp_devices),
            list(self.apks), self.store.path)
        missing = self._select_from_resolve(result)
        mode = str(rec.get("mode") or "").lower()
        if mode == "adb":
            self.mode = InstallMode.ADB
        elif mode == "ftp":
            self.mode = InstallMode.FTP
        # "mixed" 不改 mode：混合由 ADB/FTP 两路的选中情况决定。
        self._apply_mode_ui()
        self._rebuild_devices()
        self._rebuild_apks()
        devs, apks = _history_display_names(rec)
        when = time.strftime("%Y-%m-%d %H:%M",
                             time.localtime(rec.get("ended_at", 0)))
        detail = (f"上次运行（{when}，{str(rec.get('mode', '')).upper()}）：\n"
                  f"设备：{'、'.join(devs[:5]) or '（无）'}\n"
                  f"APK：{'、'.join(apks[:5]) or '（无）'}\n")
        if missing:
            # 缺失标红：弹窗里明写哪些设备/APK 不在了，确认后只跑能匹配上的。
            detail += ("\n以下内容当前找不到（标红缺失），重跑时只跑能匹配上的：\n"
                       + "\n".join(missing[:10]))
        detail += "\n\n确认按上次的设备 + APK 重新跑一次吗？"
        if not messagebox.askyesno("重跑上次", detail):
            return
        self._start_run()

    def _rerun_history(self):
        tree = getattr(self, "_history_tree", None)
        if tree is None:
            return
        sel = tree.selection()
        if not sel:
            self.status_var.set("请先在历史里选一条记录。")
            return
        history = bridge.list_history(100, self.store.path)
        idx = int(sel[0])
        if idx >= len(history):
            return
        rec = history[idx]
        result = bridge.resolve_preset(
            _history_record_to_preset(rec),
            list(self.devices) + list(self.ftp_devices),
            list(self.apks), self.store.path)
        missing = self._select_from_resolve(result)
        if self._history_win is not None:
            self._history_win.destroy()
        self._apply_mode_ui()
        self._rebuild_devices()
        self._rebuild_apks()
        if missing:
            messagebox.showwarning("历史重跑有缺失项",
                                   "以下内容当前找不到：\n" + "\n".join(missing[:10]))
        self._start_run()

    def _installed_versions_dialog(self):
        """M4：查选中 APK 对应包名在各选中设备上的已装版本，对比显示。"""
        if not self._adb_path:
            messagebox.showwarning("ADB 未找到", "未找到 adb，无法查询已装版本。")
            return
        devs = [d for d in self.devices if d.is_selected]
        pkgs = sorted({a.package_name for a in self.apks
                       if a.is_selected and a.package_name})
        if not devs or not pkgs:
            messagebox.showinfo("查已装版本", "请先选中至少 1 台 ADB 设备和 1 个已解析出包名的 APK。")
            return
        if self._installed_win is not None and self._installed_win.winfo_exists():
            self._installed_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._installed_win = win
        win.title("已装版本对比")
        win.geometry("760x400")
        win.transient(self.root)
        tree = ttk.Treeview(win, columns=("device", "package", "to_install",
                                          "installed", "compare"),
                            show="headings", selectmode="browse")
        for cid, title, width in (("device", "设备", 150), ("package", "包名", 170),
                                  ("to_install", "要装版本", 120),
                                  ("installed", "设备上版本", 120),
                                  ("compare", "对比", 180)):
            tree.heading(cid, text=title)
            tree.column(cid, width=width, stretch=(cid in ("package", "compare")))
        tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        tree.insert("", tk.END, values=("", "", "", "", "正在查询…（每台约几秒）"))
        self._installed_tree = tree
        ttk.Label(win, text="相同版本可跳过不装；设备上更新时要装就是降级；"
                            "查不到写“未安装”或“未知”，不拦安装。",
                  wraplength=720, justify=tk.LEFT).pack(anchor=tk.W, padx=10,
                                                       pady=(0, 8))
        threading.Thread(target=bridge.installed_versions_thread,
                         args=(self._adb_path, [d.id for d in devs], pkgs,
                               self.event_q), daemon=True).start()

    # -- 结果表 -----------------------------------------------------------------
    def _ensure_result_row(self, task_id: str) -> dict:
        row = self.results.get(task_id)
        if row is not None:
            return row
        parts = task_id.split("|")
        device = parts[0] if parts else task_id
        apk = Path(parts[1]).name if len(parts) > 1 else ""
        mode = parts[2] if len(parts) > 2 else self.mode.value
        row = {"device": device, "apk": apk, "mode": mode,
               "status": InstallStatus.PENDING, "message": "",
               "raw_output": "", "duration": 0.0, "progress": None,
               "bytes_sent": 0, "bytes_total": 0}
        self.results[task_id] = row
        self.result_order.append(task_id)
        self._rebuild_results()
        return row

    def _rebuild_results(self):
        tree = self.result_tree
        tree.delete(*tree.get_children())
        if self._summary_mode:
            self._rebuild_results_summary(tree)
            self._update_empty_states()
            return
        filt = self.filter_var.get()
        # S7：结果表搜索词（设备/APK/包名/状态）。
        search = self.result_search_var.get() \
            if hasattr(self, "result_search_var") else ""
        idx = 0
        for tid in self.result_order:
            r = self.results[tid]
            # P1-6 对照：UNVERIFIED 不再隐身——“仅看失败”包含 FAILED +
            # UNVERIFIED，另有“仅看未校验”单列。
            if filt == "仅看失败" and r["status"] not in (
                    InstallStatus.FAILED, InstallStatus.UNVERIFIED):
                continue
            if filt == "仅看未校验" and r["status"] != InstallStatus.UNVERIFIED:
                continue
            if filt == "仅看成功 / 已送达" and r["status"] not in (
                    InstallStatus.SUCCESS, InstallStatus.PUSHED):
                continue
            if not result_matches_search(r, search):
                continue
            status_text = RESULT_TEXT.get(r["status"], str(r["status"]))
            if r["status"] == InstallStatus.RUNNING and r["mode"] == "FTP":
                status_text = FTP_RUNNING_TEXT
            # M1：装后验证标记追加到原因列，不改任务状态。
            msg = r.get("message", "")
            verify = r.get("verify_text", "")
            if verify:
                msg = f"{msg} [{verify}]" if msg else f"[{verify}]"
            if r["mode"] == "FTP" and r.get("progress") is not None:
                pct = f"{r['progress'] * 100:.0f}%"
                if r.get("bytes_total"):
                    pct += (f" · {format_size(r['bytes_sent'])} / "
                            f"{format_size(r['bytes_total'])}")
                prog = pct
            elif r["status"] == InstallStatus.RUNNING:
                prog = "…"
            else:
                prog = "—"
            tag = ("even" if idx % 2 == 0 else "odd",)
            if r["status"] == InstallStatus.FAILED:
                tag = ("failed",)
            elif r["status"] == InstallStatus.UNVERIFIED:
                tag = ("pushed",)
            elif r["status"] == InstallStatus.PUSHED:
                tag = ("pushed",)
            elif r["status"] == InstallStatus.SUCCESS:
                tag = ("ok",)
            tree.insert("", tk.END, iid=tid, values=(
                r["device"], r["apk"], r["mode"], status_text,
                f"{r.get('duration', 0):.1f}s" if r.get("duration") else "—",
                prog, msg), tags=tag)
            idx += 1
        self._update_empty_states()

    def _rebuild_results_summary(self, tree):
        """M8 按设备汇总视图：每台设备一行，列出成功/已送达/失败/跳过数，
        以及缺了哪个包（失败或跳过的 APK）；失败设备排前面标红。"""
        from collections import OrderedDict

        grouped: dict[str, list[dict]] = OrderedDict()
        for tid in self.result_order:
            r = self.results[tid]
            grouped.setdefault(r["device"], []).append(r)

        def _sort_key(item):
            rows = item[1]
            failed = sum(1 for r in rows if r["status"] in (
                InstallStatus.FAILED, InstallStatus.UNVERIFIED))
            return (-failed, item[0])

        idx = 0
        for device, rows in sorted(grouped.items(), key=_sort_key):
            ok = sum(1 for r in rows if r["status"] == InstallStatus.SUCCESS)
            pushed = sum(1 for r in rows if r["status"] == InstallStatus.PUSHED)
            # P1-6 对照：UNVERIFIED 计入失败并进“缺了哪个包”，不再漏计。
            failed = sum(1 for r in rows if r["status"] in (
                InstallStatus.FAILED, InstallStatus.UNVERIFIED))
            unverified = sum(1 for r in rows
                             if r["status"] == InstallStatus.UNVERIFIED)
            skipped = sum(1 for r in rows if r["status"] == InstallStatus.SKIPPED)
            missing = [r["apk"] for r in rows
                       if r["status"] in (InstallStatus.FAILED,
                                          InstallStatus.SKIPPED,
                                          InstallStatus.UNVERIFIED)]
            total = len(rows)
            status_text = (f"{ok} 成功 · {pushed} 已送达 · {failed} 失败 · "
                           f"{skipped} 跳过" if (pushed or ok) else
                           f"{failed} 失败 · {skipped} 跳过")
            if unverified:
                status_text += f"（其中 {unverified} 未校验）"
            msg = ("缺：" + "、".join(missing)) if missing else "全部齐了" if total else ""
            tag = ("failed",) if failed else ("ok",) if ok or pushed else (
                "even" if idx % 2 == 0 else "odd",)
            tree.insert("", tk.END, iid=f"summary|{device}", values=(
                device, f"共 {total} 个包", "汇总", status_text, "—", "—", msg),
                tags=tag)
            idx += 1

    def _toggle_summary_view(self):
        self._summary_mode = not self._summary_mode
        self.summary_toggle_btn.configure(
            text="按任务列表" if self._summary_mode else "按设备汇总")
        self._rebuild_results()

    def _on_result_double_click(self, event):
        tid = self.result_tree.identify_row(event.y)
        if not tid or tid not in self.results:
            return
        r = self.results[tid]
        win = tk.Toplevel(self.root)
        win.title("详情")
        win.geometry("620x420")
        win.transient(self.root)
        ttk.Label(win, text=f"{r['device']} × {r['apk']}",
                  font=("", 11, "bold")).pack(anchor=tk.W, padx=10, pady=(8, 0))
        ttk.Label(win, text=RESULT_TEXT.get(r["status"], str(r["status"])),
                  wraplength=580, justify=tk.LEFT).pack(anchor=tk.W, padx=10)
        ttk.Label(win, text=r.get("message", "") or "—",
                  wraplength=580, justify=tk.LEFT).pack(anchor=tk.W, padx=10, pady=(4, 0))
        ttk.Label(win, text="完整原文（adb / FTP 原文，可复制）：").pack(anchor=tk.W,
                                                                padx=10, pady=(8, 0))
        text = tk.Text(win, wrap=tk.WORD)
        text.insert("1.0", r.get("raw_output", "") or r.get("message", "") or "（无）")
        text.configure(state=tk.DISABLED)
        text.pack(fill=tk.BOTH, expand=True, padx=10)
        row = ttk.Frame(win)
        row.pack(fill=tk.X, padx=10, pady=8)
        full = r.get("raw_output", "") or r.get("message", "")
        ttk.Button(row, text="复制完整错误",
                   command=lambda: (self.root.clipboard_clear(),
                                    self.root.clipboard_append(full))).pack(side=tk.LEFT)
        # M6：ADB 失败行提供“卸载旧版再装”（二次确认，只对这一行生效）。
        if r["status"] == InstallStatus.FAILED and r["mode"] == "ADB":
            ttk.Button(row, text="卸载旧版再装",
                       command=lambda: self._uninstall_and_reinstall(tid, win)
                       ).pack(side=tk.LEFT, padx=6)
        # P2-13：失败行详情里按核心 action/action_label 给一键动作按钮
        # （uninstall_reinstall 已有 M6 按钮，不重复给）。
        if r["status"] == InstallStatus.FAILED and r["mode"] == "ADB":
            action, label = failure_action_for(r)
            if action not in ("none", "", "uninstall_reinstall") and label:
                ttk.Button(row, text=label,
                           command=lambda a=action: self._do_failure_action(
                               a, tid, win)).pack(side=tk.LEFT, padx=6)
        ttk.Button(row, text="关闭", command=win.destroy).pack(side=tk.RIGHT)

    def _do_failure_action(self, action: str, task_id: str,
                           detail_win: tk.Toplevel):
        """P2-13：一键动作的执行（只对用户点的这一行生效）。
        retry_*：先改对应设置再只重跑这一行；reconnect：刷新设备；
        authorize/free_space/replace_apk：给明确下一步（不自动做危险操作）；
        switch_ftp：切到 FTP 模式；retry：只重跑这一行。"""
        if action == "retry_downgrade":
            self.settings.allow_downgrade = True
            self._save_settings()
            detail_win.destroy()
            self._rerun_single(task_id)
        elif action == "retry_replace":
            self.settings.install_replace = True
            self._save_settings()
            detail_win.destroy()
            self._rerun_single(task_id)
        elif action == "retry_test_only":
            self.settings.allow_test_packages = True
            self._save_settings()
            detail_win.destroy()
            self._rerun_single(task_id)
        elif action == "uninstall_reinstall":
            # _uninstall_and_reinstall 自己做二次确认并关详情窗，这里不先关。
            self._uninstall_and_reinstall(task_id, detail_win)
        elif action == "retry":
            detail_win.destroy()
            self._rerun_single(task_id)
        elif action == "reconnect":
            detail_win.destroy()
            self.status_var.set("正在刷新设备，请稍候…")
            self._refresh_devices()
        elif action == "authorize":
            messagebox.showinfo("去手机上点允许",
                                "在手机弹窗上点“允许 USB 调试”，然后点“刷新设备”"
                                "再重试这一行。")
        elif action == "free_space":
            detail_win.destroy()
            messagebox.showinfo("清理空间后重试",
                                "请到设备上清理存储空间（删不用的应用/文件）后，"
                                "再点“仅重试失败项”重试这一行。")
        elif action == "replace_apk":
            detail_win.destroy()
            self._add_apk_files()
        elif action == "switch_ftp":
            detail_win.destroy()
            self.mode_var.set("FTP 推包")
            self._on_mode_change()
            self.status_var.set("已切换到 FTP 推包：请选中 FTP 设备后重新传包。")
        else:
            self.status_var.set(f"该失败没有一键动作（{action}）。")

    def _uninstall_and_reinstall(self, task_id: str, detail_win: tk.Toplevel):
        """M6：二次确认后先 adb uninstall，再对这一行重装一次。
        卸载会丢失该应用在设备上的数据，绝不批量自动执行。"""
        if self.running:
            messagebox.showwarning("运行中", "请等当前批次跑完再操作这一行。")
            return
        task = self.runner.find_task(task_id)
        if task is None or task.device is None or task.apk is None:
            messagebox.showwarning("找不到任务", "该任务对象已不在引擎里，无法重装。")
            return
        if not task.apk.package_name:
            messagebox.showwarning("不知道包名", "该 APK 未解析出包名，无法卸载旧版。")
            return
        if not messagebox.askyesno(
                "卸载旧版再装",
                f"将先卸载设备 {task.device.display_name} 上的 "
                f"{task.apk.package_name}，再重新安装。\n\n"
                "卸载会丢失该应用在设备上的数据。确定继续吗？"):
            return
        if not self._adb_path:
            messagebox.showwarning("ADB 未找到", "未找到 adb，无法卸载。")
            return
        self._pending_uninstall_task = task_id
        detail_win.destroy()
        self.status_var.set(f"正在卸载 {task.apk.package_name}…")
        threading.Thread(target=bridge.uninstall_thread,
                         args=(self._adb_path, task.device.id,
                               task.apk.package_name, task_id, self.event_q),
                         daemon=True).start()

    # -- 事件泵：queue.Queue + after() 轮询 -------------------------------------
    def _pump_queue(self):
        # P2-11：每 tick 处理事件数放宽并加时间预算，避免 FTP 进度 burst 时
        # UI 滞后；单 tick 最多 500 个事件或 100ms，剩下的下一 tick 再处理。
        deadline = time.monotonic() + 0.1
        for _ in range(500):
            if time.monotonic() >= deadline:
                break
            try:
                event = self.event_q.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(event)
            except Exception as exc:  # noqa: BLE001 - 单个事件异常不杀轮询
                log.exception("处理 UI 事件失败：%s", exc)
        if not self._closing:
            self._schedule_after(150, self._pump_queue)

    def _handle_event(self, event: dict):
        kind = event.get("kind")
        if kind == "log":
            self._append_log(event.get("text", ""))
        elif kind == "adb_status":
            self.adb_status_var.set(event.get("text", ""))
            if event.get("path"):
                self._adb_path = event["path"]
        elif kind == "devices_changed":
            # v4 M9：插拔导致设备集合变化 → 刷新列表（安装进行中不刷新）。
            if not self._closing and not self.running:
                self._refresh_devices()
        elif kind == "devices":
            self._refreshing = False
            devices = event.get("devices", [])
            remarks = self.settings.device_remarks or {}
            for d in devices:
                if d.id in remarks and not d.remark:
                    d.remark = remarks[d.id]
            # v4 M4：刷新后按 settings.json 的映射回填分组（与备注名同理）。
            group_core.apply_groups_to_devices(self.settings, devices)
            self.devices = devices
            self._refresh_group_filter()
            self._rebuild_devices()
            online = sum(1 for d in devices if d.is_online)
            unauth = sum(1 for d in devices if d.status == DeviceStatus.UNAUTHORIZED)
            extra = f"，{unauth} 台未授权（请在手机上点“允许 USB 调试”）" if unauth else ""
            self.status_var.set(f"刷新完成：{online}/{len(devices)} 台在线{extra}。")
        elif kind == "devices_error":
            self._refreshing = False
            self.status_var.set(f"刷新设备失败：{event.get('detail', '')}")
        elif kind == "wifi_connected":
            dev = event["device"]
            if not any(d.id == dev.id for d in self.devices):
                self.devices.append(dev)
            if dev.id not in self.settings.saved_wifi_devices:
                self.settings.saved_wifi_devices.append(dev.id)
                self._save_settings()
            self._rebuild_devices()
            self.status_var.set(f"已连接 WiFi 设备：{dev.id}。")
            if hasattr(self, "_wifi_msg_var"):
                self._wifi_msg_var.set(f"已连接：{dev.id}")
        elif kind == "wifi_error":
            self.status_var.set(event.get("detail", "连接失败"))
            if hasattr(self, "_wifi_msg_var"):
                self._wifi_msg_var.set(event.get("detail", "连接失败"))
        elif kind == "wifi_disconnected":
            gone = set(event.get("ids", []))
            self.devices = [d for d in self.devices if d.id not in gone]
            self.settings.saved_wifi_devices = [
                x for x in self.settings.saved_wifi_devices if x not in gone]
            self._save_settings()
            self._rebuild_devices()
            self.status_var.set("已断开选中的 WiFi 设备。")
        elif kind == "pair_done":
            self.status_var.set(event.get("detail", "配对成功"))
            if hasattr(self, "_pair_msg_var"):
                self._pair_msg_var.set(event.get("detail", "配对成功"))
            target = event.get("connect_target")
            if target and self._adb_path:
                if (self.device_manager is None
                        or self._device_manager_adb != self._adb_path):
                    self.device_manager = bridge.make_device_manager(self._adb_path)
                    self._device_manager_adb = self._adb_path
                if self.device_manager is not None:
                    threading.Thread(target=bridge.connect_wifi_thread,
                                     args=(self.device_manager, target, self.event_q),
                                     daemon=True).start()
        elif kind == "pair_error":
            self.status_var.set(event.get("detail", "配对失败"))
            if hasattr(self, "_pair_msg_var"):
                self._pair_msg_var.set(event.get("detail", "配对失败"))
        elif kind == "ftp_test":
            if hasattr(self, "_ftp_test_var"):
                self._ftp_test_var.set(event.get("detail", ""))
        elif kind == "apk_parsed":
            info = event["info"]
            for i, a in enumerate(self.apks):
                if a.path == event["path"]:
                    self.apks[i] = info
                    break
            self._rebuild_apks()
        elif kind == "apk_folder_found":
            paths = event.get("paths", [])
            if not paths:
                self.status_var.set(f"在 {event.get('folder', '')} 里没有找到 APK。")
            else:
                self.status_var.set(f"在文件夹中找到 {len(paths)} 个 APK，已添加。")
                self._enqueue_apks(paths)
        elif kind == "scan_result":
            result = event["result"]
            if isinstance(result, FtpScanResult):
                key = result.key
                self.scan_found[key] = result
                matched = ""
                if result.matched_device_id:
                    dev = next((d for d in self.devices
                                if d.id == result.matched_device_id), None)
                    if dev is not None:
                        matched = f"↔ 与 ADB 设备“{dev.display_name}”是同一台"
                if not matched:
                    for d in self.devices:
                        if result.host in (d.wifi_ip, d.id.split(":")[0]):
                            matched = f"↔ 与 ADB 设备“{d.display_name}”是同一台"
                            break
                ident = matched or "未识别设备"
                if not self.scan_tree.exists(key):
                    self.scan_tree.insert("", tk.END, iid=key, values=(
                        result.host, result.port, ident,
                        time.strftime("%H:%M:%S",
                                      time.localtime(result.last_seen_at))))
            else:
                self._append_log(f"扫描发现（核心返回形态未识别）：{result!r}")
        elif kind == "scan_progress":
            elapsed = event.get("elapsed", 0)
            self.scan_status_var.set(
                f"已扫 {event.get('scanned', 0)}/{event.get('total', 0)} · "
                f"已发现 {event.get('found', 0)} 台 · 用时 {elapsed:.0f} 秒")
        elif kind == "scan_done":
            self.scanning = False
            self.scan_btn.configure(state=tk.NORMAL)
            self.scan_cancel_btn.configure(state=tk.DISABLED)
            found = event.get("found", 0)
            elapsed = event.get("elapsed", 0)
            if event.get("cancelled"):
                self.scan_status_var.set(
                    f"已取消：已扫 {event.get('scanned', 0)} 个地址，发现 {found} 台。")
            elif found == 0:
                subnet = self.subnet_var.get()
                self.scan_status_var.set(
                    f"没有发现开了 FTP 的设备（已扫 {subnet}，用时 {elapsed:.0f} 秒）。\n"
                    "请检查：① 手机和电脑在同一个 WiFi 吗？② MT 管理器里的 FTP 服务开了吗？"
                    "③ 端口是 2121 吗？如果不是，改一下端口再扫。")
                messagebox.showinfo(
                    "没有发现 FTP 设备",
                    "没有发现开了 FTP 的设备。\n\n请检查：① 手机和电脑在同一个 WiFi 吗？"
                    "② MT 管理器里的 FTP 服务开了吗？③ 端口是 2121 吗？"
                    "如果不是，改一下端口再扫。")
            else:
                self.scan_status_var.set(
                    f"扫描完成：发现 {found} 台 FTP 设备，用时 {elapsed:.0f} 秒。"
                    "双击一行或点“加入已选设备”即可传包。")
            self.status_var.set(self.scan_status_var.get().split("\n")[0])
        elif kind == "scan_error":
            self.scanning = False
            self.scan_btn.configure(state=tk.NORMAL)
            self.scan_cancel_btn.configure(state=tk.DISABLED)
            self.scan_status_var.set(f"扫描失败：{event.get('detail', '')}")
        elif kind == "storage_precheck_done":
            # P1-5：S1 预检回来——有问题弹确认（在 _begin_run_after_precheck
            # 里），没问题直接开跑；预检线程失败时 problems 为空，即放行。
            self._storage_by_device = event.get("by_device", {}) or {}
            self._begin_run_after_precheck(event.get("problems", []) or [])
        elif kind == "ftp_browse":
            # S2：远程目录列出来了，填进浏览弹窗（弹窗已关则只记日志）。
            entries = event.get("entries", []) or []
            win = getattr(self, "_ftp_browse_win", None)
            if win is not None and win.winfo_exists():
                self._fill_ftp_browse_list(event.get("remote_dir", ""), entries)
            else:
                self._log(f"远程目录 {event.get('remote_dir', '')}："
                          f"{len(entries)} 项。")
        elif kind == "ftp_browse_error":
            # S2：LIST 解析失败——回落手填，不卡住（浏览弹窗里明说）。
            detail = event.get("detail", "")
            win = getattr(self, "_ftp_browse_win", None)
            if win is not None and win.winfo_exists() \
                    and getattr(self, "_ftp_browse_msg_var", None) is not None:
                self._ftp_browse_msg_var.set(
                    f"列不出远程目录（服务端可能不支持 MLSD/NLST）：{detail}"
                    "请直接手填远程目录。")
            self.status_var.set(f"远程目录浏览失败，已回落手填：{detail}")
        elif kind == "core_missing":
            self.status_var.set(event.get("detail", "核心调用失败"))
            self._append_log(event.get("detail", ""))
            if self.running and event.get("what", "") == "engine":
                self._finish_run()
            messagebox.showwarning("核心不可用", event.get("detail", "核心调用失败"))
        elif kind == "core_api_mismatch":
            self.status_var.set(event.get("detail", "核心接口不一致"))
            self._append_log(event.get("detail", ""))
            if self.running:
                self._finish_run()
            messagebox.showwarning("核心接口不一致",
                                   event.get("detail", "核心接口与文档约定不一致。"))
        elif kind == "mdns_result":
            devices = event.get("devices", [])
            self._mdns_devices = devices
            if hasattr(self, "_mdns_listbox"):
                self._mdns_listbox.delete(0, tk.END)
                for d in devices:
                    kind_text = "配对" if d.is_pairing else "连接"
                    self._mdns_listbox.insert(
                        tk.END, f"{d.instance_name} [{kind_text}] {d.address}")
                self._mdns_msg_var.set(
                    f"发现 {len(devices)} 台。" if devices else
                    "同一局域网里没有发现开了无线调试的设备。")
        elif kind == "mdns_error":
            if hasattr(self, "_mdns_msg_var"):
                self._mdns_msg_var.set(event.get("detail", "局域网发现失败"))
        elif kind == "verify_result":
            tid = event.get("task_id", "")
            row = self.results.get(tid)
            if row is not None:
                state = event.get("state", "unverified")
                name = event.get("installed_name")
                if state == "verified":
                    row["verify_text"] = "✓ 已验证（版本一致）"
                elif state == "mismatch":
                    row["verify_text"] = f"⚠ 版本不符（设备上是 {name or '未知版本'}）"
                else:
                    row["verify_text"] = "? 无法验证（设备上查不到该包）"
                self._verify_counts[state] = self._verify_counts.get(state, 0) + 1
                self._rebuild_results()
            self._verify_pending -= 1
            if self._verify_pending <= 0:
                c = self._verify_counts
                self._log(f"装后核对完成：{c['verified']} 已验证 · "
                          f"{c['mismatch']} 版本不符 · {c['unverified']} 无法验证。")
                self.status_var.set(
                    f"核对完成：{c['verified']} 已验证 · {c['mismatch']} 版本不符 · "
                    f"{c['unverified']} 无法验证。")
        elif kind == "installed_versions":
            if self._installed_tree is not None:
                tree = self._installed_tree
                tree.delete(*tree.get_children())
                want = {(a.package_name, a.version_name, a.version_code)
                        for a in self.apks if a.package_name}
                for row in event.get("rows", []):
                    pkg = row["package"]
                    target = next((w for w in want if w[0] == pkg), None)
                    inst = row["version_name"]
                    if inst is None and row["version_code"] is None:
                        cmp_text, tag = "未安装", "even"
                    elif target is None:
                        cmp_text, tag = f"设备上 {inst or '未知版本'}", "even"
                    elif target[1] == inst and target[2] == row["version_code"]:
                        cmp_text, tag = f"相同（{inst}，可跳过）", "ok"
                    elif (row["version_code"] is not None and target[2] is not None
                          and row["version_code"] > target[2]):
                        cmp_text, tag = f"设备上更新（{inst} → 要装 {target[1]}，降级）", "failed"
                    else:
                        cmp_text, tag = f"设备上 {inst or '?'} → 要装 {target[1] or '?'}（升级）", "ok"
                    tree.insert("", tk.END, values=(
                        row["device_id"], pkg,
                        f"{target[1] or '?'}（{target[2] or '?'}）" if target else "—",
                        f"{inst or '—'}（{row['version_code'] or '—'}）",
                        cmp_text), tags=(tag,))
        elif kind == "uninstall_done":
            tid = event.get("task_id", "")
            if event.get("ok"):
                self.status_var.set("旧版已卸载，正在重新安装…")
                self._rerun_single(tid)
            else:
                self.status_var.set(f"卸载旧版失败：{event.get('detail', '')}，未重装。")
                messagebox.showwarning("卸载失败",
                                       f"卸载旧版失败，未重新安装。\n{event.get('detail', '')}")
            self._pending_uninstall_task = None
        elif kind == "task":
            self._on_task_event(event)
        elif kind == "engine":
            ev = event.get("event")
            if ev in ("finished", "cancelled"):
                self._finish_run(event.get("summary"))
            elif ev in ("not_started", "error"):
                self._finish_run()

    def _on_task_event(self, event: dict):
        task_id = event.get("task_id", "")
        if not task_id:
            return
        row = self._ensure_result_row(task_id)
        try:
            status = InstallStatus(event.get("status", ""))
        except ValueError:
            return
        row["status"] = status
        row["message"] = event.get("message", row.get("message", ""))
        # TaskEvent 里没有 raw_output / duration / 设备与 APK 的显示名，
        # 到引擎的 InstallTask 对象上拿（核心把原文存在 task.raw_output）。
        task = self.runner.find_task(task_id)
        if task is not None:
            if getattr(task, "raw_output", ""):
                row["raw_output"] = task.raw_output
            if getattr(task, "duration", 0):
                row["duration"] = task.duration
            if task.device is not None:
                row["device"] = task.device.display_name
            if task.apk is not None:
                row["apk"] = task.apk.display_name
        prog = event.get("progress")
        if prog is not None:
            try:
                row["progress"] = float(prog)
            except (TypeError, ValueError):
                pass
        row["bytes_sent"] = event.get("bytes_sent", 0) or 0
        row["bytes_total"] = event.get("bytes_total", 0) or 0
        if status == InstallStatus.RUNNING:
            self._task_started.setdefault(task_id, time.monotonic())
        elif status in (InstallStatus.SUCCESS, InstallStatus.FAILED,
                        InstallStatus.SKIPPED, InstallStatus.PUSHED,
                        InstallStatus.UNVERIFIED):
            started = self._task_started.get(task_id)
            if started:
                row["duration"] = time.monotonic() - started
        total = event.get("total") or 0
        completed = event.get("completed") or 0
        if total:
            self.progress.configure(maximum=total, value=completed)
            ok = sum(1 for r in self.results.values()
                     if r["status"] == InstallStatus.SUCCESS)
            pushed = sum(1 for r in self.results.values()
                         if r["status"] == InstallStatus.PUSHED)
            failed = sum(1 for r in self.results.values()
                         if r["status"] == InstallStatus.FAILED)
            unverified = sum(1 for r in self.results.values()
                             if r["status"] == InstallStatus.UNVERIFIED)
            unverified_text = f" · 未校验 {unverified}" if unverified else ""
            if self.mode == InstallMode.FTP:
                self.summary_var.set(f"进度 {completed}/{total} · "
                                     f"已送达 {pushed} · 失败 {failed}"
                                     f"{unverified_text}")
            else:
                self.summary_var.set(f"进度 {completed}/{total} · "
                                     f"成功 {ok} · 失败 {failed}"
                                     f"{unverified_text}")
        self._rebuild_results()

    # -- 关闭 -------------------------------------------------------------------
    def on_close(self):
        if self._closing:
            return
        # v4 M9：先停插拔监听（后台线程）。
        if self._device_watcher is not None:
            try:
                self._device_watcher.stop()
            except Exception:
                pass
            self._device_watcher = None
        if self.running:
            if not messagebox.askyesno("正在运行",
                                       "安装 / 推送正在进行，确定要退出吗？"
                                       "正在进行的任务会被中断，排队的标“已跳过”。"):
                return
            self.runner.cancel()
        if self.scanning:
            self._scan_cancel.set()
        # P2-11：取消后等待引擎线程真正结束再关闭，不析构仍在运行的线程。
        self._closing = True
        self._close_deadline = time.monotonic() + 15
        self.root.title("ADB 批量安装工具 — 正在等待引擎停止…")
        self._wait_for_engine_and_close()

    def _wait_for_engine_and_close(self):
        if self.runner.is_alive:
            if time.monotonic() < self._close_deadline:
                self.root.after(200, self._wait_for_engine_and_close)
                return
            log.warning("等待引擎线程结束超时（15 秒），仍强制关闭")
        for after_id in list(self._after_ids):
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self._save_settings()
        self._save_tk_state()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def run_tk() -> int:
    """Tk 入口：建设置、建窗口、跑主循环。返回进程退出码。

    P1-7：先探核心——缺任何一个核心模块/名字就弹框说明缺什么并退出 1，
    绝不带着缺失的核心进界面、绝不静默降级。
    """
    import tkinter as tk

    from ..config import SettingsStore
    from ..logging_setup import setup_logging

    setup_logging()  # 控制台 + logs/adbinstall.log（滚动，5MB×5）
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"Tk 界面无法启动：{exc}\n请安装 PySide6 后重试：pip install PySide6")
        return 1
    try:
        missing = bridge.core_missing_summary()
        if missing:
            detail = "核心模块缺失，无法启动：\n" + "\n".join(missing)
            print(detail, file=sys.stderr)
            try:
                from tkinter import messagebox as _mb
                root.withdraw()
                _mb.showerror("核心模块缺失", detail)
            except tk.TclError:
                pass
            root.destroy()
            return 1
        store = SettingsStore()
        TkApp(root, store, bridge.APP_ROOT)
    except Exception as exc:  # noqa: BLE001
        log.exception("Tk 界面启动失败")
        print(f"Tk 界面启动失败：{exc}")
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_tk())
