"""主窗口：单窗口三段式（UX §4.1）。

顶栏（标题 + ADB 状态徽章 + ADB 路径 + 深浅切换）
→ 步骤条 ①连接设备 ②选择 APK ③安装与结果
→ 设备区 / APK 区 / 方式区三栏
→ 底部执行条（全宽主按钮，文案带数字）
→ 结果表。

核心对接点：全部核心调用走 core_adapter；安装执行走 workers.InstallRunner
（QThread + CallbackBridge，禁止引擎线程碰控件）。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QKeyEvent
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QProgressBar,
    QSplitter, QVBoxLayout, QWidget,
)

from . import core_adapter as core
from . import theme
from . import v6_compat
from .apk_list_view import ApkListPanel
from .device_view import DevicePanel
from .dialogs import (
    AboutDialog, ApkGroupDialog, DashboardDialog, FtpDeviceDialog,
    FtpFirstUseDialog, GroupAssignDialog, HistoryDialog,
    PresetApplyDialog, RenameDialog, ResumeDialog, SettingsDialog, WifiDialog,
)
from .error_translation import translate
from .results_view import ResultsPanel
from .workers import (
    CallbackBridge, DeviceRefreshWorker, DisconnectWorker, FolderScanWorker,
    FtpProbeWorker, FtpScanWorker, InstallRunner, InstalledVersionWorker,
    PairWorker, StoragePrecheckWorker, UpdateCheckWorker, WifiConnectWorker,
    _BaseWorker, run_in_thread,
)

log = logging.getLogger(__name__)

ADB_CARD = "通过 ADB 直接安装，装完即用；需要设备开启 USB 调试 / 无线调试。"
FTP_CARD = "把 APK 传到设备上，设备收到后需在 MT 管理器里手动点安装；不需要 ADB 调试，适合 ADB 连不上、装不上的设备。"
SCAN_EMPTY = (
    "没有发现开了 FTP 的设备（已扫 {subnet}，端口 {ports}，用时 {elapsed:.0f} 秒）。\n"
    "请检查：① 手机和电脑在同一个 WiFi 吗？② MT 管理器里的 FTP 服务开了吗？\n"
    "③ 端口对吗？如果不是，在“高级设置 → FTP 扫描端口”里改了再扫。")


from PySide6.QtCore import Signal as _Signal


class _FallbackWifiReconnectManager:
    """M10 后备实现：核心 core/wifi_reconnect.py 未落地时顶上，
    与任务书给定的核心签名一致——
    WifiReconnectManager(connect_fn, on_reconnected=None, on_gave_up=None,
    enabled=True, delays=(30, 60, 120), max_attempts=5)；
    方法 device_offline(device) / device_online(device) /
    device_disconnected_manually(device) / stop()。

    语义：掉线后按 delays 退避重试（用完一轮后重复最后一档），最多
    max_attempts 次；连上调 on_reconnected，5 次都失败调 on_gave_up
    并停手；手动断开的设备记入 _manual，不再追；device_online 取消
    待重试。核心落地后主窗口自动改用核心版，本类即可删除。
    """

    def __init__(self, connect_fn, on_reconnected=None, on_gave_up=None,
                 enabled=True, delays=(30, 60, 120), max_attempts=5):
        self.connect_fn = connect_fn
        self.on_reconnected = on_reconnected
        self.on_gave_up = on_gave_up
        self.enabled = bool(enabled)
        self.delays = tuple(delays) or (30,)
        self.max_attempts = max(1, int(max_attempts))
        self._pending: dict[str, dict] = {}
        self._manual: set[str] = set()
        self._lock = threading.Lock()
        self._stopped = False

    @staticmethod
    def _key(device) -> str:
        if isinstance(device, dict):
            return str(device.get("id") or device.get("key") or "")
        return str(getattr(device, "id", "") or "")

    def device_offline(self, device) -> None:
        key = self._key(device)
        if not key or not self.enabled or self._stopped:
            return
        with self._lock:
            if key in self._manual or key in self._pending:
                return
            self._pending[key] = {"device": device, "attempt": 0,
                                  "timer": None}
        self._schedule(key)

    def _schedule(self, key: str) -> None:
        with self._lock:
            entry = self._pending.get(key)
            if entry is None or self._stopped:
                return
            delay = self.delays[min(entry["attempt"], len(self.delays) - 1)]
            timer = threading.Timer(delay, self._attempt, args=(key,))
            timer.daemon = True
            entry["timer"] = timer
        timer.start()

    def _attempt(self, key: str) -> None:
        with self._lock:
            entry = self._pending.get(key)
            if entry is None or self._stopped:
                return
            device = entry["device"]
            attempt = entry["attempt"] + 1
            entry["attempt"] = attempt
        ok = False
        try:
            ok = bool(self.connect_fn(device))
        except Exception:
            ok = False
        if ok:
            with self._lock:
                self._pending.pop(key, None)
            if self.on_reconnected is not None:
                try:
                    self.on_reconnected(device)
                except Exception:
                    pass
            return
        if attempt >= self.max_attempts:
            with self._lock:
                self._pending.pop(key, None)
            if self.on_gave_up is not None:
                try:
                    self.on_gave_up(device)
                except Exception:
                    pass
            return
        self._schedule(key)

    def _cancel_pending(self, key: str) -> None:
        with self._lock:
            entry = self._pending.pop(key, None)
        if entry is not None and entry.get("timer") is not None:
            try:
                entry["timer"].cancel()
            except Exception:
                pass

    def device_online(self, device) -> None:
        key = self._key(device)
        self._cancel_pending(key)
        with self._lock:
            self._manual.discard(key)

    def device_disconnected_manually(self, device) -> None:
        key = self._key(device)
        self._cancel_pending(key)
        if key:
            with self._lock:
                self._manual.add(key)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            entries = list(self._pending.values())
            self._pending.clear()
        for entry in entries:
            if entry.get("timer") is not None:
                try:
                    entry["timer"].cancel()
                except Exception:
                    pass


# M10：核心版优先，未落地用本地后备（同签名，行为一致）。
_CoreWifiReconnectManager = core.load_wifi_reconnect_manager()
WifiReconnectManager = (_CoreWifiReconnectManager
                        or _FallbackWifiReconnectManager)


from PySide6.QtCore import Signal as _Signal


class _AdbCheckWorker(_BaseWorker):
    done = _Signal(bool, object, object)

    def run(self) -> None:
        try:
            ok, path, ver = core.adb_status()
            self.done.emit(ok, path, ver)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class MainWindow(QMainWindow):
    # M9：插拔监听在后台线程回调，用排队信号回主线程刷新设备列表。
    devices_changed = _Signal()
    # M10：WiFi 自动重连在后台线程回调，用排队信号回主线程提示/刷新。
    wifi_reconnected = _Signal(object)   # 设备对象
    wifi_gave_up = _Signal(object)       # 设备对象

    def __init__(self) -> None:
        super().__init__()
        # P1-7：核心缺失即大声失败（main() 弹框说明缺哪个模块并退出）
        core.require_core()
        self.setWindowTitle("ADB 批量安装工具")
        self.resize(int(core.settings.get("window_width", 1280)),
                    int(core.settings.get("window_height", 800)))
        self.setMinimumSize(1100, 700)
        self.setAcceptDrops(True)

        self.mode = str(core.settings.get("install_mode", "adb"))
        if self.mode not in ("adb", "ftp"):
            self.mode = "adb"
        self.adb_ok: bool | None = None
        self.adb_path: str | None = None
        self.running = False
        self.cancelled = False
        self._paused = False
        self._close_pending = False
        self._closed = False  # 关闭已接受后为 True：滞后投递的引擎/任务事件一律丢弃
        # M8：_defer_close 超 30 秒后的强制关闭出口（见 _on_close_wait_timeout）
        self._force_close = False
        self._close_timer: QTimer | None = None
        # P1-11：运行中收到的插拔事件不丢，记下来跑完补刷
        self._pending_refresh = False
        # M10：监听快照上一份（{device_id: state}），用于判断哪台 WiFi 掉线
        self._watcher_snapshot: dict[str, str] = {}
        self._wifi_reconnect = None  # M10：WiFi 自动重连管理器（_build_ui 后建）
        self._precheck_worker = None  # P2-23：后台存储预检 worker
        self._precheck_thread = None
        self._pending_start = None  # P2-23：等预检结果的那一批 (devices, apks)
        self._update_worker = None  # S10：启动时更新检查 worker
        self._update_thread = None
        self._last_effective_theme = "light"  # P1-5：轮询定时器比对用
        self._run_tasks: list = []       # InstallTask（核心模型或兜底 dataclass）
        self._task_rows: dict[str, dict] = {}
        self._started_at: float = 0.0
        self._completed = 0
        self._total = 0
        self._durations: list[float] = []
        self._threads: list = []
        self._undo_timer: QTimer | None = None
        self._undo_payload = None
        self._scan_worker = None
        self._scan_thread = None
        self._refresh_worker = None
        self._refresh_thread = None
        self._install_runner = None
        self._install_thread = None
        self._ftp_passwords: dict[str, str] = {}  # 本次运行才用的 FTP 密码，不保存
        # M4：{包名: {设备 id: (versionName, versionCode)}}
        self._installed_map: dict[str, dict[str, tuple]] = {}
        self._installed_worker = None
        self._installed_thread = None
        self._installed_fetch_timer: QTimer | None = None
        # M4：“跳过已是最新”的任务对 {(设备 id, APK 路径)}
        self._skip_pairs: set[tuple[str, str]] = set()
        # M1：装后核对计数 + 汇总基线（核对完后追加验证行）
        self._verify_counts = {"VERIFIED": 0, "MISMATCH": 0, "UNVERIFIED": 0}
        self._verify_total = 0
        self._last_summary_text = ""
        self._last_summary_rich = False
        self._verify_worker = None
        self._verify_thread = None
        self._device_watcher = None  # M9：adb track-devices 监听（默认关闭）
        self.bridge = CallbackBridge()
        self.bridge.task_event.connect(self._on_task_event)
        self.bridge.log_event.connect(self._on_log_event)
        self.bridge.engine_event.connect(self._on_engine_event)
        self._wifi_dialog: WifiDialog | None = None

        self._build_ui()
        self._apply_mode_to_ui()
        self._update_start_button()
        self._update_steps()
        self._check_adb_async()
        self.devices_changed.connect(self._on_devices_changed)
        self.wifi_reconnected.connect(self._on_wifi_reconnected)
        self.wifi_gave_up.connect(self._on_wifi_gave_up)
        self._wifi_reconnect = self._make_wifi_reconnect_manager()
        self._sync_device_watcher()
        # P1-5：跟随系统主题的真跟随机制——1 秒轮询一次系统主题，变了才重应用
        self._theme_poll_timer = QTimer(self)
        self._theme_poll_timer.setInterval(1000)
        self._theme_poll_timer.timeout.connect(self._poll_system_theme)
        self._theme_poll_timer.start()
        # S10：启动 2 秒后在后台查一次 GitHub Releases，有新版只提示不下载
        QTimer.singleShot(2000, self._check_update_startup)
        QTimer.singleShot(300, self._refresh_devices)
        QTimer.singleShot(600, self._check_corrupt_settings)
        # M1：启动 1.5 秒后查断网续跑快照（有未完成任务才弹提示，不拦启动）
        self._resume_snapshot = None  # 本次启动读到的快照（续跑完即清）
        QTimer.singleShot(1500, self._check_resume_snapshot)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        # P1-9：“关于”入口（菜单；设置里的入口在 SettingsDialog）。
        help_menu = self.menuBar().addMenu("帮助")
        about_act = help_menu.addAction("关于…")
        about_act.triggered.connect(self._open_about)
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- 顶栏 ----
        top = QFrame()
        top.setObjectName("topBar")
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(12, 8, 12, 8)
        title = QLabel("ADB 批量安装工具")
        title.setObjectName("titleLabel")
        top_l.addWidget(title)
        top_l.addStretch()
        self.adb_badge = QLabel("ADB: 检测中…")
        self.adb_badge.setObjectName("adbBadge")
        self.adb_badge.setProperty("adb", "checking")
        top_l.addWidget(self.adb_badge)
        self.adb_path_btn = QPushButton("ADB 路径…")
        self.adb_path_btn.clicked.connect(self._choose_adb_path)
        top_l.addWidget(self.adb_path_btn)
        self.theme_btn = QPushButton("🌙 深色" if core.settings.get("theme") == "light" else "☀️ 浅色")
        self.theme_btn.clicked.connect(self._toggle_theme)
        top_l.addWidget(self.theme_btn)
        root.addWidget(top)

        # ---- 步骤条 ----
        steps = QFrame()
        steps.setObjectName("stepBar")
        steps_l = QHBoxLayout(steps)
        steps_l.setContentsMargins(12, 6, 12, 6)
        self.step1_lbl = QLabel("① 连接设备")
        self.step1_lbl.setObjectName("stepLabel")
        self.step2_lbl = QLabel("② 选择 APK")
        self.step2_lbl.setObjectName("stepLabel")
        self.step3_lbl = QLabel("③ 安装与结果")
        self.step3_lbl.setObjectName("stepLabel")
        for lbl in (self.step1_lbl, self.step2_lbl, self.step3_lbl):
            steps_l.addWidget(lbl)
        steps_l.addStretch()
        root.addWidget(steps)

        # ---- 预设行（M2/M5）：预设下拉 + 保存为预设 + 安装历史 ----
        preset_bar = QFrame()
        preset_l = QHBoxLayout(preset_bar)
        preset_l.setContentsMargins(12, 4, 12, 4)
        preset_l.addWidget(QLabel("预设"))
        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(180)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_chosen)
        preset_l.addWidget(self.preset_combo)
        self.preset_del_btn = QPushButton("删除")
        self.preset_del_btn.setObjectName("smallButton")
        self.preset_del_btn.clicked.connect(self._on_delete_preset)
        preset_l.addWidget(self.preset_del_btn)
        self.save_preset_btn = QPushButton("保存为预设")
        self.save_preset_btn.clicked.connect(self._on_save_preset)
        preset_l.addWidget(self.save_preset_btn)
        self.history_btn = QPushButton("安装历史")
        self.history_btn.clicked.connect(self._open_history)
        preset_l.addWidget(self.history_btn)
        # 新 P1-2：预设页导出/导入预设（调核心 bundle）；M6：统计仪表盘入口。
        self.export_presets_btn = QPushButton("导出预设")
        self.export_presets_btn.clicked.connect(self._on_export_presets)
        preset_l.addWidget(self.export_presets_btn)
        self.import_presets_btn = QPushButton("导入预设")
        self.import_presets_btn.clicked.connect(self._on_import_presets)
        preset_l.addWidget(self.import_presets_btn)
        self.dashboard_btn = QPushButton("统计")
        self.dashboard_btn.setToolTip("统计仪表盘：累计安装、成功率、常用 APK/设备排行、近 30 天曲线")
        self.dashboard_btn.clicked.connect(self._open_dashboard)
        preset_l.addWidget(self.dashboard_btn)
        # S6：首页“重跑上次”——上次的设备+APK+选项原样恢复，缺失标灰/标红，确认后直接跑
        self.rerun_last_btn = QPushButton("重跑上次")
        self.rerun_last_btn.clicked.connect(self._on_rerun_last)
        preset_l.addWidget(self.rerun_last_btn)
        self.preset_status = QLabel("")
        self.preset_status.setObjectName("hintLabel")
        preset_l.addWidget(self.preset_status)
        preset_l.addStretch()
        root.addWidget(preset_bar)
        self._refresh_preset_combo()

        # ---- 三栏 ----
        splitter = QSplitter(Qt.Horizontal)
        self.device_panel = DevicePanel()
        self.apk_panel = ApkListPanel()
        self.mode_panel = self._build_mode_panel()
        splitter.addWidget(self.device_panel)
        splitter.addWidget(self.apk_panel)
        splitter.addWidget(self.mode_panel)
        splitter.setSizes([480, 480, 300])
        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 5)
        splitter.setStretchFactor(2, 3)
        root.addWidget(splitter, 1)

        # ---- 执行条 ----
        exec_bar = QFrame()
        exec_bar.setObjectName("execBar")
        exec_l = QVBoxLayout(exec_bar)
        exec_l.setContentsMargins(12, 10, 12, 10)
        exec_l.setSpacing(6)
        row = QHBoxLayout()
        self.start_btn = QPushButton("开始安装")
        self.start_btn.setObjectName("startButton")
        self.start_btn.clicked.connect(self._on_start_clicked)
        row.addWidget(self.start_btn, 1)
        self.settings_btn = QPushButton("高级设置 ▾")
        self.settings_btn.clicked.connect(self._open_settings)
        row.addWidget(self.settings_btn)
        exec_l.addLayout(row)
        self.start_reason = QLabel("")
        self.start_reason.setObjectName("hintLabel")
        self.start_reason.setWordWrap(True)
        # S6：预检问题里 bundletool 下载链接要可点（富文本 + 外链可点）。
        self.start_reason.setTextFormat(Qt.RichText)
        self.start_reason.setOpenExternalLinks(True)
        exec_l.addWidget(self.start_reason)
        # 进行中进度行（平时隐藏）
        self.progress_row = QWidget()
        pr = QHBoxLayout(self.progress_row)
        pr.setContentsMargins(0, 0, 0, 0)
        self.total_bar = QProgressBar()
        self.total_bar.setMinimum(0)
        self.total_bar.setValue(0)
        pr.addWidget(self.total_bar, 1)
        self.progress_lbl = QLabel("")
        pr.addWidget(self.progress_lbl)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setObjectName("dangerButton")
        self.cancel_btn.clicked.connect(self._on_cancel_clicked)
        pr.addWidget(self.cancel_btn)
        # M10：暂停/继续（主按钮旁）
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        pr.addWidget(self.pause_btn)
        self.progress_row.hide()
        exec_l.addWidget(self.progress_row)
        # 撤销条（移除 APK 后 5 秒）
        self.undo_row = QWidget()
        ur = QHBoxLayout(self.undo_row)
        ur.setContentsMargins(0, 0, 0, 0)
        self.undo_lbl = QLabel("")
        ur.addWidget(self.undo_lbl)
        self.undo_btn = QPushButton("撤销")
        self.undo_btn.clicked.connect(self._on_undo)
        ur.addWidget(self.undo_btn)
        ur.addStretch()
        self.undo_row.hide()
        exec_l.addWidget(self.undo_row)
        root.addWidget(exec_bar)

        # ---- 结果区 ----
        self.results_panel = ResultsPanel()
        self.results_panel.retry_failed_requested.connect(self._on_retry_failed)
        self.results_panel.retry_one_requested.connect(self._on_retry_one)
        self.results_panel.switch_to_ftp_requested.connect(self._on_switch_to_ftp)
        self.results_panel.export_requested.connect(self._on_export)
        # M9：结果页“打包失败日志”按钮
        self.results_panel.pack_failure_log_requested.connect(self._on_pack_failure_log)
        root.addWidget(self.results_panel, 1)

        # ---- 拖拽遮罩 ----
        self.drop_overlay = QLabel("松手添加 APK", self)
        self.drop_overlay.setAlignment(Qt.AlignCenter)
        self.drop_overlay.setStyleSheet(
            "background: rgba(9,105,218,0.12); color: #0969DA; font-size: 28px; "
            "font-weight: bold; border: 3px dashed #0969DA; border-radius: 12px;")
        self.drop_overlay.hide()

        # ---- 信号 ----
        self.device_panel.selection_changed.connect(self._on_selection_changed)
        self.device_panel.refresh_requested.connect(self._refresh_devices)
        self.device_panel.refresh_cancel_requested.connect(self._cancel_refresh)
        self.device_panel.wifi_dialog_requested.connect(self._open_wifi_dialog)
        self.device_panel.scan_requested.connect(self._start_ftp_scan)
        self.device_panel.scan_cancel_requested.connect(self._cancel_ftp_scan)
        self.device_panel.ftp_add_requested.connect(self._open_ftp_add)
        self.device_panel.guide_scan_requested.connect(self._guide_scan)
        self.device_panel.rename_device.connect(self._rename_device)
        # v4 M4：卡片“分组”按钮 -> GroupAssignDialog
        self.device_panel.assign_groups_requested.connect(
            self._assign_device_groups)
        # P0-3：WiFi 设备卡片“断开”按钮 -> DeviceManager.disconnect -> 刷新列表
        self.device_panel.disconnect_requested.connect(self._on_disconnect_device)
        self.apk_panel.add_files_requested.connect(self._add_apk_files)
        self.apk_panel.add_folder_requested.connect(self._add_apk_folder)
        # M5：APK 组——“添加一组”/“管理组…”（组存在预设旁的 apk_groups.json）。
        self.apk_panel.add_group_requested.connect(self._on_add_apk_group)
        self.apk_panel.manage_groups_requested.connect(self._open_apk_groups)
        self.apk_panel.selection_changed.connect(self._on_selection_changed)
        self.apk_panel.duplicate_noticed.connect(
            lambda msg: self.apk_panel.set_status(msg))
        self.apk_panel.undo_available.connect(self._show_undo)
        self.apk_panel.skip_up_to_date_requested.connect(self._on_skip_up_to_date)
        self.apk_panel.clear_skips_requested.connect(self._on_clear_skips)
        self.results_panel.uninstall_reinstall_requested.connect(
            self._on_uninstall_reinstall)
        # P1-4：结果行右键“跳过这一项”；P2-13：失败行一键动作按钮
        self.results_panel.skip_one_requested.connect(self._on_skip_task)
        self.results_panel.action_requested.connect(self._on_failure_action)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_progress)

        self._apply_effective_theme()
        theme.set_ftp_mode(self, self.mode == "ftp")

    def _build_mode_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        v = QVBoxLayout(panel)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(8)
        title = QLabel("③ 安装方式")
        title.setObjectName("stepLabel")
        title.setProperty("state", "todo")
        v.addWidget(title)
        seg = QHBoxLayout()
        seg.setSpacing(0)
        self.seg_adb = QPushButton("ADB 安装")
        self.seg_adb.setObjectName("segButton")
        self.seg_adb.setCheckable(True)
        self.seg_adb.clicked.connect(lambda: self.set_mode("adb"))
        self.seg_ftp = QPushButton("FTP 推包")
        self.seg_ftp.setObjectName("segButton")
        self.seg_ftp.setCheckable(True)
        self.seg_ftp.clicked.connect(lambda: self.set_mode("ftp"))
        # M3：混合批次——ADB 设备走 ADB、FTP 设备走 FTP，按设备来源分流
        self.seg_mixed = QPushButton("混合")
        self.seg_mixed.setObjectName("segButton")
        self.seg_mixed.setCheckable(True)
        self.seg_mixed.clicked.connect(lambda: self.set_mode("mixed"))
        seg.addWidget(self.seg_adb)
        seg.addWidget(self.seg_ftp)
        seg.addWidget(self.seg_mixed)
        v.addLayout(seg)
        self.mode_hint = QLabel("")
        self.mode_hint.setObjectName("warnLabel")
        self.mode_hint.setWordWrap(True)
        self.mode_hint.hide()
        v.addWidget(self.mode_hint)
        self.mode_card = QFrame()
        self.mode_card.setObjectName("modeCard")
        mc = QVBoxLayout(self.mode_card)
        mc.setContentsMargins(10, 10, 10, 10)
        self.mode_card_lbl = QLabel(ADB_CARD)
        self.mode_card_lbl.setWordWrap(True)
        self.mode_card_lbl.setObjectName("cardSub")
        mc.addWidget(self.mode_card_lbl)
        v.addWidget(self.mode_card)
        self.ftp_note_lbl = QLabel(
            "FTP 是明文传输，仅限局域网使用。传完需在设备上手动安装，电脑不知道装没装上。")
        self.ftp_note_lbl.setObjectName("hintLabel")
        self.ftp_note_lbl.setWordWrap(True)
        self.ftp_note_lbl.hide()
        v.addWidget(self.ftp_note_lbl)
        v.addStretch()
        return panel

    # ------------------------------------------------------------------ 主题/ADB
    def _effective_theme(self) -> str:
        """M10：跟随系统时读系统主题（读不到回落 light）；手动时用当前 theme。"""
        mode = str(core.settings.get("theme_mode", "light") or "light").strip().lower()
        if mode == "follow_system":
            return theme.effective_theme("follow_system", QApplication.instance())
        return str(core.settings.get("theme", "light"))

    def _apply_effective_theme(self) -> None:
        """M10：按当前 theme_mode 重新应用主题，并同步顶栏按钮文案。"""
        eff = self._effective_theme()
        theme.apply_theme(QApplication.instance(), eff, self)
        self.theme_btn.setText("🌙 深色" if eff == "light" else "☀️ 浅色")
        self._last_effective_theme = eff

    def _poll_system_theme(self) -> None:
        """P1-5：跟随系统主题的真跟随机制——1 秒查一次系统主题，变了才重应用。

        只在 theme_mode == follow_system 时生效；手动浅色/深色下系统切
        主题不该动应用。检测顺序见 qt_app/theme.py 的优先级注释（核心
        系统检测优先，Qt 调色板只作回落）。"""
        if str(core.settings.get("theme_mode", "light") or "light").strip().lower() \
                != "follow_system":
            return
        eff = theme.effective_theme("follow_system", QApplication.instance())
        if eff != self._last_effective_theme:
            self._apply_effective_theme()

    def _toggle_theme(self) -> None:
        cur = str(core.settings.get("theme", "light"))
        nxt = "dark" if cur == "light" else "light"
        # 手动切换即离开“跟随系统”模式，改回显式浅色/深色。
        core.settings.set("theme", nxt)
        core.settings.set("theme_mode", nxt)
        core.settings.save()
        theme.apply_theme(QApplication.instance(), nxt, self)
        self.theme_btn.setText("🌙 深色" if nxt == "light" else "☀️ 浅色")

    def _sync_device_watcher(self) -> None:
        """M9：按设置启停 adb track-devices 监听（默认关闭）。

        监听只发“设备集合变了”事件，不改 UI 状态；刷新走主线程的
        _refresh_devices（不重置选中和备注）。
        """
        enabled = bool(core.settings.get("track_devices_enabled", False))
        if enabled and self._device_watcher is None:
            try:
                from ..adb.locator import find_adb
                from ..core.device_watcher import DeviceWatcher
                adb_path = find_adb() or self.adb_path
                if not adb_path:
                    # P2-6：监听启动时 adb 缺失不能静默 return——写日志并
                    # 提示用户（设置里开着监听却实际未监听是最容易误解的状态）。
                    log.warning("设备插拔监听未启动：找不到 adb（设置里开着插拔监听）")
                    self.bridge.on_log_event(
                        "设备插拔监听未启动：找不到 adb，请安装 platform-tools "
                        "或点右上角“ADB 路径…”选择 adb", "warning")
                    self.statusBar().showMessage("插拔监听未启动：找不到 adb")
                    return
                self._device_watcher = DeviceWatcher(
                    adb_path,
                    on_change=lambda snap: self._on_watcher_snapshot(snap),
                    on_error=lambda msg: self.results_panel.add_log_line(
                        f"设备监听：{msg}"))
                self._device_watcher.start()
            except Exception as exc:  # noqa: BLE001 - 监听起不来不拦启动
                self.results_panel.add_log_line(f"设备监听启动失败：{exc}")
                self._device_watcher = None
        elif not enabled and self._device_watcher is not None:
            try:
                self._device_watcher.stop()
            except Exception:
                pass
            self._device_watcher = None

    def _on_watcher_snapshot(self, snap: dict) -> None:
        """M9/M10：监听快照 {device_id: state}（监听线程回调）。

        先做 M10 的掉线/上线判断（只对本工具连上的 WiFi 设备），再发
        devices_changed 刷新列表。日志经 bridge 回主线程写（监听线程
        不直接碰控件）。"""
        prev = dict(self._watcher_snapshot)
        self._watcher_snapshot = dict(snap or {})
        mgr = self._wifi_reconnect
        if mgr is not None and getattr(mgr, "enabled", True):
            saved = set(core.settings.get("saved_wifi_devices") or [])
            # 新 P2-7：掉线判定只认 offline（或快照里消失）；unauthorized /
            # no permissions / unknown 走授权提示分支，不进重连、不烧 5 次。
            _AUTH_STATES = ("unauthorized", "no permissions", "unknown")
            for dev_id, state in (snap or {}).items():
                was = prev.get(dev_id)
                dev = next((d for d in self.device_panel.devices
                            if d.id == dev_id), None)
                if dev is None:
                    continue
                conn = str(getattr(getattr(dev, "connection_type", ""),
                                   "value",
                                   getattr(dev, "connection_type", ""))).upper()
                if conn != "WIFI" and ":" not in str(dev_id):
                    continue
                if state in _AUTH_STATES:
                    # 授权问题：提示用户去设备上点允许，不自动重连
                    if was == "device":
                        self.bridge.on_log_event(
                            f"WiFi 设备 {dev_id} 未授权（{state}）：请在手机上点"
                            "“允许 USB 调试”，授权后自动恢复，不会自动重连",
                            "warning")
                        v6_compat.record_device_event(dev_id, online=False)
                    continue
                if was == "device" and state != "device":
                    # 掉线：只对本工具连上的设备自动重连
                    if dev_id in saved:
                        try:
                            mgr.device_offline(dev)
                        except Exception:
                            pass
                        self.bridge.on_log_event(
                            f"WiFi 设备 {dev_id} 掉线，开始自动重连…", "info")
                        v6_compat.record_device_event(dev_id, online=False)
                elif state == "device" and was is not None and was != "device":
                    try:
                        mgr.device_online(dev)
                    except Exception:
                        pass
                    v6_compat.record_device_event(dev_id, online=True)
            # 快照里消失的设备也算掉线（新 P2-7：只有 offline 或消失才进重连）
            for dev_id, was in prev.items():
                if dev_id in (snap or {}) or was != "device":
                    continue
                dev = next((d for d in self.device_panel.devices
                            if d.id == dev_id), None)
                if dev is None:
                    continue
                conn = str(getattr(getattr(dev, "connection_type", ""),
                                   "value",
                                   getattr(dev, "connection_type", ""))).upper()
                if conn != "WIFI" and ":" not in str(dev_id):
                    continue
                if dev_id in saved:
                    try:
                        mgr.device_offline(dev)
                    except Exception:
                        pass
                    self.bridge.on_log_event(
                        f"WiFi 设备 {dev_id} 掉线（快照里消失），开始自动重连…",
                        "info")
                    v6_compat.record_device_event(dev_id, online=False)
        self.devices_changed.emit()

    def _on_devices_changed(self) -> None:
        """M9/P1-11：插拔导致设备集合变化 → 刷新列表；安装进行中不直接
        丢掉事件，记 pending_refresh，跑完后补刷一次。"""
        if self._closed:
            return
        if self.running:
            self._pending_refresh = True
            return
        self._refresh_devices()

    def _flush_pending_refresh(self) -> None:
        """P1-11：跑完后补刷一次运行中攒下的插拔事件。"""
        if self._pending_refresh:
            self._pending_refresh = False
            self._refresh_devices()

    # -- M10：WiFi 自动重连 ----------------------------------------------
    def _make_wifi_reconnect_manager(self):
        """建 WiFi 自动重连管理器（核心版优先，未落地用本地同签名后备）。
        connect_fn 收设备对象，返回是否连上；回调经 Qt 信号回主线程。"""
        try:
            return WifiReconnectManager(
                connect_fn=self._reconnect_wifi_device,
                on_reconnected=lambda dev: self.wifi_reconnected.emit(dev),
                on_gave_up=lambda dev: self.wifi_gave_up.emit(dev),
                enabled=bool(core.settings.get("wifi_reconnect_enabled", True)))
        except Exception as exc:  # noqa: BLE001 - 重连起不来不拦启动
            self.results_panel.add_log_line(f"WiFi 自动重连未启用：{exc}")
            return None

    def _sync_wifi_reconnect(self) -> None:
        """设置弹窗改了重连开关后立即生效（不重建管理器，只改开关）。"""
        if self._wifi_reconnect is None:
            self._wifi_reconnect = self._make_wifi_reconnect_manager()
            return
        try:
            self._wifi_reconnect.enabled = bool(
                core.settings.get("wifi_reconnect_enabled", True))
        except Exception:
            pass

    def _reconnect_wifi_device(self, device) -> bool:
        """M10：重连一台 WiFi 设备（管理器后台线程调）。返回是否连上。"""
        if isinstance(device, dict):
            dev_id = str(device.get("id") or device.get("key") or "")
            wifi_ip = str(device.get("wifi_ip") or "")
        else:
            dev_id = str(getattr(device, "id", "") or "")
            wifi_ip = str(getattr(device, "wifi_ip", "") or "")
        addr = dev_id if dev_id and ":" in dev_id else (
            f"{wifi_ip}:5555" if wifi_ip else "")
        if not addr:
            return False
        try:
            ok, _raw, _dev = core.connect_wifi(addr)
            return bool(ok)
        except Exception:
            return False

    def _on_wifi_reconnected(self, dev) -> None:
        """M10：重连上了——恢复在线并提示，刷新设备列表。"""
        name = core.device_display_name(dev) if dev is not None else ""
        msg = f"WiFi 设备 {name or getattr(dev, 'id', '')} 已自动重连恢复在线"
        self.results_panel.add_log_line(msg)
        self.statusBar().showMessage(msg)
        self._refresh_devices()

    def _on_wifi_gave_up(self, dev) -> None:
        """M10：重连 5 次都失败——停手并提示（标“连接不稳定”，不无限重试）。"""
        name = core.device_display_name(dev) if dev is not None else ""
        msg = (f"WiFi 设备 {name or getattr(dev, 'id', '')} 自动重连 5 次失败，"
               "已停止重试（连接不稳定），请检查设备 WiFi 后手动重连")
        self.results_panel.add_log_line(msg)
        self.statusBar().showMessage(msg)

    # -- P1-9 / S10：关于与更新检查 ----------------------------------------
    def _open_about(self) -> None:
        """P1-9：菜单里的“关于”入口（设置里的入口在 SettingsDialog）。"""
        dlg = AboutDialog(self)
        dlg.exec()

    def _check_update_startup(self) -> None:
        """S10：启动时在后台查一次 GitHub Releases；有新版只在状态栏/
        日志里提示，不下载、不弹框。
        新 P2-16：设置里“启动时检查更新”关掉后不查（离线环境不再每次
        启动等 8 秒超时后台请求）。"""
        if not bool(core.settings.get("check_update_on_startup", True)):
            return
        try:
            from adbinstall import __version__ as _ver
        except Exception:
            _ver = "0.0.0"
        worker = UpdateCheckWorker(_ver)
        worker.done.connect(self._on_update_checked_startup)
        self._update_worker = worker
        self._update_thread = run_in_thread(worker)

    def _on_update_checked_startup(self, has_update: bool, tag: str, info: str) -> None:
        if has_update and tag:
            msg = (f"有新版 {tag}，去 GitHub Releases 下载"
                   "（只提示，不自动下载安装）")
            self.statusBar().showMessage(msg)
            self.results_panel.add_log_line(msg)

    def _check_adb_async(self) -> None:
        worker = _AdbCheckWorker()
        worker.done.connect(self._on_adb_checked)
        worker.error.connect(lambda e: self._on_adb_checked(False, None, None))
        self._threads.append(run_in_thread(worker))

    def _on_adb_checked(self, ok: bool, path, ver) -> None:
        self.adb_ok = ok
        self.adb_path = path
        self.adb_badge.setText(
            "ADB: ✓ 可用" if ok else "ADB: ✗ 不可用，点右侧设置")
        self.adb_badge.setProperty("adb", "ok" if ok else "bad")
        self.adb_badge.style().unpolish(self.adb_badge)
        self.adb_badge.style().polish(self.adb_badge)
        self.adb_badge.setToolTip((ver or path or "未找到 adb") if path else
                                  "未找到 adb：请安装 Android platform-tools，"
                                  "或点“ADB 路径…”手动选择 adb")
        self._update_start_button()

    def _choose_adb_path(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb", "", "adb 可执行文件 (adb adb.exe);;所有文件 (*)")
        if not path:
            return
        core.settings.set("adb_path", path)
        core.settings.save()
        self.adb_badge.setText("ADB: 检测中…")
        self.adb_badge.setProperty("adb", "checking")
        self._check_adb_async()

    # ------------------------------------------------------------------ 模式
    def set_mode(self, mode: str) -> None:
        if self.running or mode == self.mode:
            return
        other_selected = (self.device_panel.selected_count() > 0)
        self.mode = mode
        # M3：混合模式是 Qt 侧的会话态（核心 Settings.install_mode 只认 ADB/FTP），不写回设置
        if mode in ("adb", "ftp"):
            core.settings.set("install_mode", mode)
            core.settings.save_debounced()
        if other_selected:
            if mode == "ftp":
                hint = "已切换到 FTP 推包，APK 选择保留，设备需重新选择。"
            elif mode == "mixed":
                hint = "已切换到混合批次：ADB 设备走 ADB 安装，FTP 设备走 FTP 推包，APK 选择保留。"
            else:
                hint = "已切换到 ADB 安装，APK 选择保留，设备需重新选择。"
            self.mode_hint.setText(hint)
            self.mode_hint.show()
        else:
            self.mode_hint.hide()
        if mode == "ftp" and not core.settings.get("dont_show_ftp_warning"):
            dlg = FtpFirstUseDialog(self)
            if dlg.exec():
                if dlg.dont_show_cb.isChecked():
                    core.settings.set("dont_show_ftp_warning", True)
                    core.settings.save()
        self._apply_mode_to_ui()
        self._update_start_button()
        self._update_steps()

    def _apply_mode_to_ui(self) -> None:
        is_ftp = self.mode == "ftp"
        is_mixed = self.mode == "mixed"
        self.seg_adb.setChecked(not is_ftp and not is_mixed)
        self.seg_ftp.setChecked(is_ftp)
        self.seg_mixed.setChecked(is_mixed)
        if is_mixed:
            self.mode_card_lbl.setText(
                "混合批次：有 ADB 的设备走 ADB 直接安装，只有 FTP 的设备走 FTP 推包；"
                "汇总时“成功”与“已送达”分开计。")
        else:
            self.mode_card_lbl.setText(FTP_CARD if is_ftp else ADB_CARD)
        self.ftp_note_lbl.setVisible(is_ftp)
        self.device_panel.set_mode(self.mode)
        theme.set_ftp_mode(self, is_ftp)

    def _check_corrupt_settings(self) -> None:
        """P1-13：启动检测到设置损坏时提示一次（状态栏 + 弹窗），不静默恢复默认。"""
        msgs = []
        corrupt = getattr(core.settings, "corrupt_file", None)
        if corrupt:
            msgs.append(f"设置文件损坏，已恢复默认，旧文件在 {corrupt}")
        overlay_corrupt = getattr(core.settings, "overlay_corrupt_file", None)
        if overlay_corrupt:
            msgs.append(f"界面设置文件损坏，已恢复默认，旧文件在 {overlay_corrupt}")
        if not msgs:
            return
        text = "\n".join(msgs)
        self.statusBar().showMessage(text)
        # offscreen（测试）环境不弹模态框，只留状态栏提示
        if QApplication.instance() is not None and \
                QApplication.instance().platformName() != "offscreen":
            QMessageBox.warning(self, "设置文件损坏", text)

    # ------------------------------------------------------------------ 选择/步骤/主按钮
    def _on_selection_changed(self) -> None:
        # M3：已选 APK 总大小同步给设备区，卡片上“剩余空间装不下已选 APK”
        # 时标红要实时跟上已选 APK。
        total = sum(getattr(a, "file_size", 0) or 0
                    for a in self.apk_panel.selected_apks())
        self.device_panel.set_apk_total_size(total)
        self._update_start_button()
        self._update_steps()
        self._schedule_installed_fetch()

    def _update_steps(self) -> None:
        dev_ok = len(self._selected_devices()) > 0
        apk_ok = self.apk_panel.selected_count() > 0
        self._set_step(self.step1_lbl, "done" if dev_ok else "current")
        self._set_step(self.step2_lbl, "done" if apk_ok else ("current" if dev_ok else "todo"))
        self._set_step(self.step3_lbl, "current" if (dev_ok and apk_ok) else "todo")

    _STEP_NAMES = {"①": "连接设备", "②": "选择 APK", "③": "安装与结果"}

    @staticmethod
    def _set_step(lbl: QLabel, state: str) -> None:
        num = lbl.text()[0]
        name = MainWindow._STEP_NAMES[num]
        mark = "✓" if state == "done" else "●" if state == "current" else ""
        lbl.setText(f"{num} {name} {mark}".rstrip())
        lbl.setProperty("state", state)
        lbl.style().unpolish(lbl)
        lbl.style().polish(lbl)

    def _selected_devices(self) -> list:
        if self.mode == "ftp":
            return self.device_panel.selected_ftp_devices()
        if self.mode == "mixed":
            return (self.device_panel.selected_adb_devices()
                    + self.device_panel.selected_ftp_devices())
        return self.device_panel.selected_adb_devices()

    def _skipped_pair_count(self) -> int:
        """M4：当前选中范围内被“跳过已是最新”排除的任务对数。"""
        if not self._skip_pairs:
            return 0
        dev_ids = {d.id if not isinstance(d, dict) else d["key"]
                   for d in self._selected_devices()}
        apk_paths = {a.path for a in self.apk_panel.selected_apks()}
        return sum(1 for (did, p) in self._skip_pairs
                   if did in dev_ids and p in apk_paths)

    def _update_start_button(self) -> None:
        if self.running:
            return
        # 计数只算实际参与的设备：离线/未授权的 ADB 设备默认不参与安装（UX §2-13）
        n_adb = len(self.device_panel.selected_adb_devices())
        n_ftp = len(self.device_panel.selected_ftp_devices())
        n_apk = self.apk_panel.selected_count()
        skipped = self._skipped_pair_count()
        if self.mode == "mixed":
            # M3：主按钮文案改为“开始 · 3 台 ADB + 2 台 FTP = 17 次”
            total = (n_adb + n_ftp) * n_apk - skipped
            if total > 0:
                self.start_btn.setText(
                    f"开始 · {n_adb} 台 ADB + {n_ftp} 台 FTP = {total} 次")
            else:
                self.start_btn.setText("开始")
            n_dev = n_adb + n_ftp
        else:
            n_dev = n_ftp if self.mode == "ftp" else n_adb
            total = n_dev * n_apk - skipped
            verb = "开始传包" if self.mode == "ftp" else "开始安装"
            unit = "个文件" if self.mode == "ftp" else "次安装"
            if total > 0:
                self.start_btn.setText(f"{verb} · {n_dev} 台 × {n_apk} 个包 = {total} {unit}")
            else:
                self.start_btn.setText(f"{verb}")
        reasons = []
        if self.mode in ("adb", "mixed") and self.adb_ok is False and n_adb > 0:
            reasons.append("ADB 不可用：请安装 platform-tools 或点右上角“ADB 路径…”选择 adb")
        if n_dev == 0:
            if self.device_panel.selected_count() > 0:
                reasons.append("选中的设备都不在线（离线/未授权），请先刷新设备或在手机上点“允许 USB 调试”")
            else:
                reasons.append("请先选择至少 1 台设备")
        if n_apk == 0:
            reasons.append("请先添加至少 1 个 APK")
        self.start_btn.setEnabled(not reasons)
        text = "；".join(reasons)
        if skipped:
            # 仅提示，不禁用开始按钮
            text = (text + "；" if text else "") + \
                f"已跳过 {skipped} 个已是最新版本的安装（可在 APK 区清除）"
        self.start_reason.setText(text)

    # ------------------------------------------------------------------ 设备
    def _refresh_devices(self) -> None:
        if self.mode == "ftp":
            return
        if self._refresh_thread is not None:
            try:
                if self._refresh_thread.isRunning():
                    return
            except RuntimeError:
                # run_in_thread 在线程结束时 deleteLater 析构 QThread：
                # 上一次刷新跑完后这里的引用已指向被删的 C++ 对象，
                # 访问即抛 RuntimeError，应视为“已跑完”而不是报错。
                self._refresh_thread = None
        self.device_panel.set_refreshing(True, 0, 1)
        worker = DeviceRefreshWorker()
        worker.progress.connect(
            lambda d, t: self.device_panel.set_refresh_progress(d, t))
        worker.devices.connect(self._on_devices_refreshed)
        worker.error.connect(lambda e: self._on_devices_error(e))
        worker.finished.connect(lambda: self.device_panel.set_refreshing(False))
        self._refresh_worker = worker
        self._refresh_thread = run_in_thread(worker)

    def _on_devices_refreshed(self, devices: list) -> None:
        # 备注名与勾选：核心 DeviceManager._upsert 已保留 remark/is_selected，
        # 这里只做一次兜底合并
        old = {d.id: d for d in self.device_panel.devices}
        for d in devices:
            if d.id in old:
                d.remark = core.device_remark(old[d.id]) or core.device_remark(d)
                d.is_selected = getattr(old[d.id], "is_selected", True)
                # v4 M4：刷新新建的 DeviceInfo 对象没有 groups，按 settings.json
                # 的映射回填（与备注名同理，刷新不丢分组）。
                d.groups = list(getattr(old[d.id], "groups", None) or [])
        # 备注名兜底合并后，再按 settings 映射统一回填一次（新设备也进组）。
        core.apply_device_groups(devices)
        # S5：设备换 IP 时提示“IP 从 .101 变成了 .107”（按设备 id 认出同一台，
        # 不当成新设备；提示写进日志与状态栏）。先只读比较，再由
        # set_devices 记下本次设备（新设备这次不标“上次扫到”，下次才标）。
        try:
            for ch in v6_compat.detect_ip_changes(devices):
                msg = (f"设备 {ch['device_id']} 的 IP 从 "
                       f"{ch['old_ip']} 变成了 {ch['new_ip']}")
                self.results_panel.add_log_line(msg)
                self.statusBar().showMessage(msg)
        except Exception:
            pass
        self.device_panel.set_devices(devices)
        self._on_selection_changed()

    def _on_disconnect_device(self, key: str) -> None:
        """P0-3：断开按钮 -> DeviceManager.disconnect（后台）-> 刷新列表。"""
        dev = next((d for d in self.device_panel.devices if d.id == key), None)
        if dev is None:
            return
        # M10：用户手动断开——告诉重连管理器别追这台（不是掉线）。
        if self._wifi_reconnect is not None:
            try:
                self._wifi_reconnect.device_disconnected_manually(dev)
            except Exception:
                pass
        worker = DisconnectWorker(dev)
        worker.done.connect(lambda ok: self._on_disconnected(ok, key))
        worker.error.connect(lambda e: self.results_panel.add_log_line(f"断开失败：{e}"))
        self._threads.append(run_in_thread(worker))

    def _on_disconnected(self, ok: bool, key: str) -> None:
        self.results_panel.add_log_line(
            f"已断开 {key}" if ok else f"断开 {key} 失败")
        self._refresh_devices()

    def _on_devices_error(self, msg: str) -> None:
        self.results_panel.add_log_line(f"刷新设备失败：{msg}")
        self.results_panel.set_summary(f"刷新设备失败：{msg}", failed=True)

    def _cancel_refresh(self) -> None:
        if self._refresh_worker is not None:
            self._refresh_worker.cancel()

    def _open_wifi_dialog(self) -> None:
        dlg = WifiDialog(self)
        dlg.connect_requested.connect(lambda addr: self._connect_wifi(addr, dlg))
        dlg.pair_requested.connect(lambda h, c: self._pair(h, c, dlg))
        self._wifi_dialog = dlg
        dlg.exec()

    def _connect_wifi(self, addr: str, dlg: WifiDialog) -> None:
        worker = WifiConnectWorker(addr)
        worker.done.connect(lambda ok, msg, dev: self._on_wifi_connected(ok, msg, dev, dlg))
        worker.error.connect(lambda e: dlg.set_pair_status(f"连接失败：{e}"))
        self._threads.append(run_in_thread(worker))

    def _on_wifi_connected(self, ok: bool, msg: str, dev, dlg: WifiDialog) -> None:
        if ok and dev is not None:
            # M10：本工具连上的设备若之前在重连等待里，取消待重试。
            if self._wifi_reconnect is not None:
                try:
                    self._wifi_reconnect.device_online(dev)
                except Exception:
                    pass
            saved = list(core.settings.get("saved_wifi_devices") or [])
            if dev.id not in saved:
                saved.append(dev.id)
                core.settings.set("saved_wifi_devices", saved)
                core.settings.save()
            devs = list(self.device_panel.devices)
            if all(d.id != dev.id for d in devs):
                devs.append(dev)
            self.device_panel.set_devices(devs)
            dlg.accept()
            self._on_selection_changed()
        else:
            # P1-10：连接失败按设备模式翻译，不泄漏英文原文；原文只进日志
            reason, nxt = translate(msg, mode="DEVICE")
            dlg.set_pair_status(f"连接失败：{reason}。{nxt}")
            self.results_panel.add_log_line(f"连接失败原文：{msg}")

    def _pair(self, host: str, code: str, dlg: WifiDialog) -> None:
        worker = PairWorker(host, code)
        worker.done.connect(lambda ok, msg, dev: self._on_paired(ok, msg, host, dlg, dev))
        self._threads.append(run_in_thread(worker))

    def _on_paired(self, ok: bool, msg: str, host: str, dlg: WifiDialog, dev=None) -> None:
        if ok:
            ip = host.rsplit(":", 1)[0]
            if dev is not None:
                devs = list(self.device_panel.devices)
                if all(d.id != dev.id for d in devs):
                    devs.append(dev)
                self.device_panel.set_devices(devs)
                dlg.set_pair_status(f"✅ 配对成功！已自动连接：{dev.id}")
                dlg.accept()
                self._on_selection_changed()
            else:
                dlg.set_pair_status(
                    f"✅ 配对成功！未能自动发现连接端口，请在手机「无线调试」页面查找主端口号，"
                    f"再手动连接（已为你填好 {ip}:5555）。")
                dlg.addr_edit.setText(f"{ip}:5555")
                self._refresh_devices()
        else:
            from .error_translation import translate_pairing
            dlg.set_pair_status(translate_pairing(msg))

    def _rename_device(self, key: str, current: str) -> None:
        dlg = RenameDialog(self, current)
        if not dlg.exec():
            return
        name = dlg.name()
        if self.mode == "ftp":
            for d in self.device_panel.ftp_devices:
                if d["key"] == key:
                    d["nickname"] = name
            self.device_panel.set_ftp_devices(self.device_panel.ftp_devices)
        else:
            core.settings.set_device_name(key, name)
            for d in self.device_panel.devices:
                if d.id == key:
                    d.remark = name
            self.device_panel.set_devices(self.device_panel.devices)

    def _assign_device_groups(self, key: str, current: list) -> None:
        """v4 M4：卡片“分组”按钮 -> 勾选分组 -> 写回 settings.json 并刷新设备区。"""
        dev = next((d for d in self.device_panel.devices if d.id == key), None)
        if dev is None:
            return
        dlg = GroupAssignDialog(
            self, core.device_display_name(dev),
            all_groups=core.list_device_groups(), current=list(current))
        if not dlg.exec():
            return
        core.set_device_groups(key, dlg.groups(),
                               devices=self.device_panel.devices)
        self.device_panel.set_devices(self.device_panel.devices)

    # ------------------------------------------------------------------ APK 添加
    def _add_apk_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "添加 APK 文件", "", "APK 文件 (*.apk)")
        if paths:
            self._add_apk_paths(paths)

    def _add_apk_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择包含 APK 的文件夹")
        if not folder:
            return
        self.apk_panel.set_status("正在查找 APK…")
        worker = FolderScanWorker(folder)
        worker.found.connect(lambda paths: self._on_folder_found(folder, paths))
        worker.error.connect(lambda e: self.apk_panel.set_status(f"查找失败：{e}"))
        self._threads.append(run_in_thread(worker))

    def _on_folder_found(self, folder: str, paths: list[str]) -> None:
        added, dup, _ = self.apk_panel.add_paths(paths)
        self.apk_panel.set_status(f"在文件夹中找到 {len(paths)} 个 APK，已添加 {added} 个"
                                  + (f"，{dup} 个已在列表中" if dup else ""))
        self._on_selection_changed()

    def _add_apk_paths(self, paths: list[str]) -> None:
        added, dup, ignored = self.apk_panel.add_paths(paths)
        parts = []
        if added:
            parts.append(f"已添加 {added} 个")
        if dup:
            parts.append(f"{dup} 个已在列表中")
        if ignored:
            parts.append(f"{ignored} 个不是 APK，已忽略")
        self.apk_panel.set_status("，".join(parts))
        self._on_selection_changed()

    # ------------------------------------------------------------------ FTP 扫描
    def _guide_scan(self) -> None:
        self._start_ftp_scan(self.device_panel.subnet_edit.text(),
                             core.get_scan_ports())

    def _start_ftp_scan(self, subnet_text: str, ports=None) -> None:
        # M6：ports 为设置里的 ftp_scan_ports 列表（默认 [2121, 21]）；
        # 兼容旧式单个端口 int（直接当成单元素列表）。
        if ports is None:
            ports = core.get_scan_ports()
        elif isinstance(ports, int):
            ports = [ports]
        try:
            ports = [int(p) for p in ports]
        except (TypeError, ValueError):
            ports = core.get_scan_ports()
        self.device_panel.set_scan_ports(ports)
        try:
            total = len(core.parse_subnet(subnet_text))
        except ValueError as exc:
            self.device_panel.subnet_edit.setProperty("error", "true")
            self.device_panel.subnet_edit.style().unpolish(self.device_panel.subnet_edit)
            self.device_panel.subnet_edit.style().polish(self.device_panel.subnet_edit)
            self.device_panel.set_scan_finished_text(str(exc))
            return
        self.device_panel.subnet_edit.setProperty("error", "false")
        self.device_panel.subnet_edit.style().unpolish(self.device_panel.subnet_edit)
        self.device_panel.subnet_edit.style().polish(self.device_panel.subnet_edit)
        core.settings.set("last_scan_subnet", subnet_text)
        core.settings.save_debounced()
        local = core.local_subnet()
        if subnet_text.strip() != local:
            self.device_panel.set_scan_finished_text(
                f"当前网段 {subnet_text} 与本机网段 {local} 不同，可能扫错了。")
        if self._scan_thread is not None and self._scan_thread.isRunning():
            return
        self.device_panel.set_scanning(True)
        self.device_panel.set_scan_progress(0, total, 0, 0)
        worker = FtpScanWorker(subnet_text, ports=ports,
                               adb_devices=list(self.device_panel.devices))
        worker.found.connect(self._on_ftp_found)
        worker.progress.connect(
            lambda s, t, f, e: self.device_panel.set_scan_progress(s, t, f, e))
        worker.scan_finished.connect(lambda r: self._on_scan_finished(r, subnet_text, ports))
        worker.error.connect(lambda e: self.device_panel.set_scan_finished_text(f"扫描失败：{e}"))
        worker.finished.connect(lambda: self.device_panel.set_scanning(False))
        self._scan_worker = worker
        self._scan_thread = run_in_thread(worker)

    def _on_ftp_found(self, r: dict) -> None:
        key = f"{r['host']}:{r['port']}"
        if any(d["key"] == key for d in self.device_panel.ftp_devices):
            return
        matched_name = None
        matched_id = r.get("matched_device_id")
        if matched_id:
            for d in self.device_panel.devices:
                if d.id == matched_id:
                    matched_name = core.device_display_name(d)
                    break
        if matched_name is None:
            for d in self.device_panel.devices:
                if d.wifi_ip and r["host"] in d.wifi_ip:
                    matched_name = core.device_display_name(d)
                    break
        entry = dict(r)
        entry["key"] = key
        entry["matched_name"] = matched_name
        entry["selected"] = True
        entry["nickname"] = ""
        # 同一 IP 换设备拦截（UX §6.5）：有旧备注但对不上 ADB 时不自动沿用
        saved = (core.settings.get("ftp_endpoints") or {}).get(key, {})
        old_nick = saved.get("nickname", "")
        if old_nick and not matched_name:
            entry["nickname"] = ""
            entry["selected"] = False
            entry["last_seen_note"] = (
                f"该 IP 上次是‘{old_nick}’，本次未确认是同一台，请确认")
        elif old_nick:
            entry["nickname"] = old_nick
        # M7：扫描去重——同一台设备双频 WiFi 两个 IP 时按指纹合并成一行，
        # 两个 IP 都可见；指纹不一致的两行不合并（UI 不做猜测合并）。
        merged = v6_compat.merge_scan_results(
            self.device_panel.ftp_devices + [entry])
        self.device_panel.set_ftp_devices(merged)
        self._on_selection_changed()

    def _on_scan_finished(self, results: list, subnet_text: str, ports) -> None:
        if self._scan_worker is not None and self._scan_worker.cancelled:
            self.device_panel.set_scan_finished_text(
                f"已取消：已扫 {len(results)} 台（部分结果），已发现的设备可直接传。")
            return
        ports_text = ", ".join(str(p) for p in (ports or []))
        if not results:
            elapsed = self._scan_worker.last_elapsed if self._scan_worker else 0.0
            self.device_panel.set_scan_finished_text(
                SCAN_EMPTY.format(subnet=subnet_text, ports=ports_text, elapsed=elapsed))
        else:
            self.device_panel.set_scan_finished_text(
                f"扫描完成：发现 {len(results)} 台 FTP 设备。")
        self._on_selection_changed()

    def _cancel_ftp_scan(self) -> None:
        if self._scan_worker is not None:
            self._scan_worker.cancel()

    def _open_ftp_add(self) -> None:
        dlg = FtpDeviceDialog(
            self, apk_names=[a.display_name for a in self.apk_panel.selected_apks()])
        dlg.accepted_endpoint.connect(self._add_ftp_endpoint)
        dlg.exec()

    def _add_ftp_endpoint(self, ep: dict) -> None:
        # 经核心 endpoints 存取：密码只有勾选“记住密码”时才写盘
        model = core.ftp_endpoint_from_ui_dict(ep)
        core.save_ftp_endpoint(model, remember_password=bool(ep.get("password")))
        if all(d["key"] != ep["key"] for d in self.device_panel.ftp_devices):
            self.device_panel.set_ftp_devices(
                self.device_panel.ftp_devices + [ep])
        self._on_selection_changed()

    # ------------------------------------------------------------------ 预检与执行
    def _run_devices(self) -> list:
        """本次运行的设备对象：ADB 用面板 DeviceInfo；FTP 把面板 dict 转 DeviceInfo。"""
        if self.mode == "ftp":
            return [core.ftp_device_info(d)
                    for d in self.device_panel.selected_ftp_devices()]
        if self.mode == "mixed":
            return (self.device_panel.selected_adb_devices()
                    + [core.ftp_device_info(d)
                       for d in self.device_panel.selected_ftp_devices()])
        return self.device_panel.selected_adb_devices()

    def _run_options(self) -> dict:
        return {
            "replace": bool(core.settings.get("install_replace")),
            "grant": bool(core.settings.get("grant_permissions")),
            "downgrade": bool(core.settings.get("allow_downgrade")),
            "test": bool(core.settings.get("allow_test_packages")),
            "launch": bool(core.settings.get("launch_after_install")),
            "usb_concurrency": int(core.settings.get("usb_concurrency", 4)),
            "wifi_concurrency": int(core.settings.get("wifi_concurrency", 2)),
            "ftp_concurrency": int(core.settings.get("ftp_concurrency", 3)),
            # P1-8：全局并发取核心 Settings，不再写死 8
            "global_concurrency": int(core.settings.get("global_concurrency", 8)),
            # M8：并发自动/手动交给核心引擎（BatchEngine 每批开始前按
            # suggest_concurrency 微调，Qt 侧只做一次可见的原因预览）。
            "concurrency_mode": ("auto" if str(core.settings.get(
                "concurrency_mode", "手动") or "手动") == "自动" else "manual"),
            "remote_dir": str(core.settings.get("ftp_remote_dir", "")),
        }

    def _preflight(self, devices, apks) -> list[str]:
        """核心 precheck（不调 adb）+ ADB 可用检查。返回拦截问题列表。"""
        problems = []
        if self.mode in ("adb", "mixed") and self.adb_ok is False:
            adb_devs = self.device_panel.selected_adb_devices()
            if adb_devs:
                problems.append("ADB 不可用：请安装 platform-tools 或点右上角“ADB 路径…”选择 adb")
        # devices 已是实际参与的设备（离线/未授权已排除）；核心 precheck 负责其余项
        problems += core.precheck(devices, apks, self._run_options())
        # S6：分包失败给明确下一步——bundletool 不在装前拦住并明说缺什么，
        # 提示含可点下载链接 + “下载后放到哪”的路径；缺 base APK 同样装前拦住。
        split_apks = [a for a in (apks or []) if getattr(a, "is_split", False)]
        if split_apks and self.mode in ("adb", "mixed"):
            try:
                from adbinstall.apk.bundletool import (
                    BUNDLETOOL_DOWNLOAD_URL, find_bundletool,
                    missing_bundletool_message)
                bt = find_bundletool(core.find_adb())
                if bt is None:
                    names = "、".join(a.file_name or a.path for a in split_apks)
                    problems.append(
                        missing_bundletool_message(names)
                        + f" 下载链接：<a href=\"{BUNDLETOOL_DOWNLOAD_URL}\">"
                        f"{BUNDLETOOL_DOWNLOAD_URL}</a>")
            except Exception:
                pass
            try:
                from adbinstall.apk.splits import detect_split
                for a in split_apks:
                    info = detect_split(a.path)
                    if not info.is_split:
                        continue
                    if info.corrupt:
                        problems.append(
                            f"分包 {a.file_name or a.path} 已损坏：{info.reason}，"
                            "装前拦住：请重新下载/重新导出后再试。")
                    elif not info.base_apk:
                        # 容器里一个可安装的 APK 都没有（base_apk 只在无条目时
                        # 为空，见 splits._pick_base 的回落规则）。
                        problems.append(
                            f"分包 {a.file_name or a.path} 缺 base APK"
                            "（容器里没有可安装的 APK），装前拦住：请换一个完整"
                            "的 .apks 文件再试。")
            except Exception:
                pass
        return problems

    def _run_endpoints(self) -> dict:
        """本次 FTP 运行的端点表：已保存配置 + 面板当前设备（密码只进内存，不保存）。"""
        eps = core.load_ftp_endpoints()
        for d in self.device_panel.selected_ftp_devices():
            ep = core.ftp_endpoint_from_ui_dict(d)
            if ep.key in eps and eps[ep.key].password:
                ep.password = eps[ep.key].password
            if d["key"] in self._ftp_passwords:
                ep.password = self._ftp_passwords[d["key"]]
            eps[ep.key] = ep
        return eps

    def _on_start_clicked(self) -> None:
        devices = self._run_devices()
        apks = self.apk_panel.selected_apks()
        for a in apks:
            a.is_selected = True
        problems = self._preflight(devices, apks)
        if problems:
            self.start_reason.setText("；".join(problems))
            self.results_panel.set_summary("开始前检查未通过：" + "；".join(problems), failed=True)
            return
        # S2：电量 <15% 装前黄字提示（不拦安装，只提示：安装中可能关机）。
        low = []
        for d in devices:
            try:
                b = int(getattr(d, "battery_level", None))
            except (TypeError, ValueError):
                continue
            if b < 15:
                low.append(f"{core.device_display_name(d)}（电量 {b}%）")
        if low:
            warn = "⚠ 电量低，安装中可能关机：" + "、".join(low)
            self.start_reason.setText(warn)
            self.start_reason.setStyleSheet("color: #B45309;")
            self.results_panel.add_log_line(warn)
        else:
            self.start_reason.setStyleSheet("")
        # S1：装前签名冲突检查（只警告、不硬拦；红字警告，确认后才跑）。
        if self.mode in ("adb", "mixed"):
            warnings = core.check_signature_conflicts(apks)
            if warnings:
                text = "<br>".join(f"• {w}" for w in warnings)
                if QMessageBox.question(
                        self, "签名 / 重复警告",
                        f"<p style='color:#D1242F'>{text}</p>"
                        "<p>确认无误后仍要继续吗？</p>",
                        QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
                    self.start_reason.setText("；".join(warnings))
                    self.results_panel.set_summary(
                        "已取消开始：" + "；".join(warnings), failed=True)
                    return
        # P2-23：存储空间预检改后台线程（不再冻界面约 5 秒）；结果回来
        # 再决定是弹确认还是直接开跑（见 _on_storage_precheck_done）。
        if self.mode in ("adb", "mixed"):
            self._pending_start = (devices, apks)
            worker = StoragePrecheckWorker(devices, apks)
            worker.done.connect(self._on_storage_precheck_done)
            worker.error.connect(lambda e: self._on_storage_precheck_done([]))
            self._precheck_worker = worker
            self._precheck_thread = run_in_thread(worker)
            return
        self._begin_run(devices, apks)

    def _on_storage_precheck_done(self, storage_problems) -> None:
        """P2-23：后台存储预检回来了。超了弹确认（选否则取消开始，
        方案与原来一致：不预先标红删任务，超了也允许用户坚持继续），
        没超直接开跑。"""
        self._precheck_worker = None
        pending = self._pending_start
        self._pending_start = None
        if pending is None:
            return
        devices, apks = pending
        if storage_problems:
            # S2：空间不足时按设置“拦截/只提示”（默认只提示）。
            if str(core.settings.get("space_precheck_mode", "提示") or "提示") == "拦截":
                text = "\n".join(storage_problems)
                self.start_reason.setText("空间不足，已按设置拦截，未开始安装：" + text)
                self.results_panel.set_summary(
                    "空间不足，已拦截（设置：空间不足时“拦截”）：" + "；".join(storage_problems),
                    failed=True)
                return
            text = "\n".join(storage_problems)
            if QMessageBox.question(
                    self, "存储空间可能不足",
                    f"{text}\n\n现在开始安装可能会装到一半失败。仍要继续吗？",
                    QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
                self.start_reason.setText("；".join(storage_problems))
                self.results_panel.set_summary(
                    "已取消开始：" + "；".join(storage_problems), failed=True)
                return
        self._begin_run(devices, apks)

    def _begin_run(self, devices, apks, only_keys: set | None = None) -> None:
        """_on_start_clicked 的后半段（预检/签名检查都通过后才进）：
        FTP 密码、建任务、填结果表、开跑。only_keys（M1 续跑用）：
        只保留 (device_id, apk_path) 在集合里的任务，只续跑没跑完的。"""
        # FTP：需要账号密码且没保存过的，传包前只问一次密码（行内问，不进表单）
        self._ftp_passwords = {}
        problems: list[str] = []
        if self.mode in ("ftp", "mixed"):
            eps = self._run_endpoints()
            for d in self.device_panel.selected_ftp_devices():
                ep = eps.get(d["key"])
                if ep is not None and ep.auth_required and not ep.password:
                    pw, ok = QInputDialog.getText(
                        self, "FTP 需要密码",
                        f"{ep.host}:{ep.port} 需要账号密码（MT 管理器里显示的）：",
                        QLineEdit.Password)
                    if not ok:
                        problems.append(f"未输入 {ep.host}:{ep.port} 的 FTP 密码")
                        break
                    self._ftp_passwords[d["key"]] = pw
        if problems:
            self.start_reason.setText("；".join(problems))
            self.results_panel.set_summary("开始前检查未通过：" + "；".join(problems), failed=True)
            return
        # M3 混合批次：按设备来源分流建任务（ADB 设备走 ADB、FTP 设备走 FTP）
        if self.mode == "mixed":
            adb_devs = self.device_panel.selected_adb_devices()
            ftp_devs = [core.ftp_device_info(d)
                        for d in self.device_panel.selected_ftp_devices()]
            self._run_tasks = (core.build_tasks(adb_devs, apks, "ADB")
                               + core.build_tasks(ftp_devs, apks, "FTP"))
        else:
            self._run_tasks = core.build_tasks(devices, apks, self.mode)
        # M4：“跳过已是最新”的任务对不建任务
        if self._skip_pairs:
            self._run_tasks = [
                t for t in self._run_tasks
                if (t.device.id if t.device else "", t.apk.path if t.apk else "")
                not in self._skip_pairs]
        # M1：续跑只跑没跑完的（only_keys 是续跑确认后给的任务键集合）。
        if only_keys is not None:
            self._run_tasks = [
                t for t in self._run_tasks
                if (t.device.id if t.device else "",
                    t.apk.path if t.apk else "") in only_keys]
        # M1：运行开始时把任务清单快照写盘（设备+APK+选项+已完成状态，
        # 不含密码），每完成一个任务更新快照（见 _on_task_event）。
        self._write_resume_snapshot()
        rows = []
        for t in self._run_tasks:
            rows.append({"task_id": t.id,
                         "device": core.device_display_name(t.device) if t.device else "",
                         "device_id": t.device.id if t.device else "",
                         "apk": t.apk.display_name if t.apk else "",
                         "mode": t.mode.value if hasattr(t.mode, "value") else str(t.mode),
                         "status": "PENDING", "message": "",
                         "raw": "", "duration": None, "remote_path": "",
                         "progress_text": "", "verify": "",
                         "installed_version": "",
                         # P2-7：分包任务带标记，结果表给独立状态
                         "is_split": bool(getattr(t.apk, "is_split", False))})
        self._task_rows = {r["task_id"]: r for r in rows}
        self.results_panel.set_tasks(rows)
        self._start_run()

    def _on_pack_failure_log(self) -> None:
        """M9：结果页“打包失败日志”按钮——调核心 build_failure_log_zip，
        失败任务的 adb 原文 + 设备信息 + APK 信息 + 设置快照打成一个 zip，
        文件名带时间戳；无失败任务时按钮本身置灰，这里是兜底。"""
        failed = [t for t in self._run_tasks
                  if str(getattr(t.status, "value", t.status)).upper()
                  in ("FAILED", "UNVERIFIED")]
        if not failed:
            # 任务对象里没有，但结果表里有失败行时用行 dict 兜底
            failed = [r for r in self.results_panel.tasks.values()
                      if r.get("status") in ("FAILED", "UNVERIFIED")]
        if not failed:
            QMessageBox.information(self, "打包失败日志", "当前没有失败任务，无需打包。")
            return
        settings_snapshot = {
            k: core.settings.get(k)
            for k in ("usb_concurrency", "wifi_concurrency", "ftp_concurrency",
                      "global_concurrency", "install_replace", "allow_downgrade",
                      "timeout_multiplier", "auto_retry_failed", "ftp_scan_ports")}
        log_text = "\n".join(self.results_panel._log_lines)
        out_dir = Path.home() / "Downloads"
        if not out_dir.exists():
            out_dir = Path.cwd()
        try:
            path = core.build_failure_log_zip(
                failed, list(self.device_panel.devices),
                settings_snapshot, log_text, str(out_dir))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "打包失败", f"打包失败日志失败：{exc}")
            return
        self.results_panel.add_log_line(f"失败日志已打包：{path}")
        QMessageBox.information(
            self, "打包失败日志",
            f"失败日志已打包：\n{path}\n\n可把这个 zip 发给别人定位问题。")

    def _start_run(self) -> None:
        self.running = True
        self.cancelled = False
        self._paused = False
        self._verify_counts = {"VERIFIED": 0, "MISMATCH": 0, "UNVERIFIED": 0}
        self._verify_total = 0
        self._total = len(self._run_tasks)
        self._completed = 0
        self._durations = []
        self._started_at = time.time()
        self.start_btn.setEnabled(False)
        if self.mode == "mixed":
            self.start_btn.setText("安装 / 传包中…")
        else:
            self.start_btn.setText("安装中…" if self.mode == "adb" else "传包中…")
        self.progress_row.show()
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText("暂停")
        self.total_bar.setMaximum(max(self._total, 1))
        self.total_bar.setValue(0)
        self.progress_lbl.setText(f"0/{self._total}")
        self._lock_ui(True)
        self._elapsed_timer.start()
        endpoints = self._run_endpoints() if self.mode in ("ftp", "mixed") else None
        # M8：并发自动调——设置里“自动”时先算一次建议值，把调整原因写进
        # 日志与状态栏（原因字符串来自 suggest_concurrency）；真正的
        # 并发调整由核心 BatchEngine 每批开始前做（从设置上限出发，每次
        # ±1），这里不改 global_concurrency——否则自动模式只能往下调、
        # 永远升不回上限。
        options = self._run_options()
        if str(options.get("concurrency_mode", "manual")) == "auto":
            try:
                avg = v6_compat.history_avg_seconds(
                    core.list_history(limit=200))
                online = len([d for d in self._run_devices()
                              if getattr(d, "status", "") in ("ONLINE", "device")])
                cap = int(options.get("global_concurrency", 8))
                _suggested, reason = v6_compat.suggest_concurrency(
                    online, avg, cap, cap, "auto")
                msg = f"并发自动调：{reason}"
                self.results_panel.add_log_line(msg)
                self.statusBar().showMessage(msg)
            except Exception as exc:  # noqa: BLE001 - 自动调失败不拦安装
                self.results_panel.add_log_line(f"并发自动调失败，用设置值：{exc}")
        runner = InstallRunner(self._run_tasks, self.mode.upper(),
                               options, bridge=self.bridge,
                               endpoints=endpoints)
        self._install_runner = runner
        self._install_thread = run_in_thread(runner)

    # -- M1：断网/断电续跑（快照写盘 / 更新 / 收尾）--------------------------
    def _write_resume_snapshot(self) -> None:
        """运行开始时写快照：全部任务 pending；key 为 InstallTask.id，
        state 为核心格式（小写 pending/done/failed/skipped）；不含密码。"""
        try:
            tasks = [{
                "key": t.id or "",
                "device_id": t.device.id if t.device else "",
                "device_label": core.device_display_name(t.device) if t.device else "",
                "apk_path": t.apk.path if t.apk else "",
                "package": getattr(t.apk, "package_name", "") or "",
                "mode": str(getattr(t.mode, "value", t.mode)).lower(),
                "state": "pending", "attempts": 0,
            } for t in self._run_tasks]
            v6_compat.write_resume_snapshot(tasks, self._run_options())
        except Exception as exc:  # noqa: BLE001 - 快照写失败不拦安装
            log.warning("写续跑快照失败：%s", exc)

    def _sync_resume_snapshot(self) -> None:
        """跑完后按任务终态同步快照：还有未完成任务留快照（下次启动可续跑），
        全部完成则清掉快照。崩溃时正在跑的那一个任务仍是 pending，
        下次启动标“未完成”不标“成功”。"""
        try:
            if not self._run_tasks:
                v6_compat.clear_resume_snapshot()
                return
            tasks = []
            for t in self._run_tasks:
                row = self._task_rows.get(t.id, {})
                tasks.append({
                    "key": t.id or "",
                    "device_id": t.device.id if t.device else "",
                    "device_label": core.device_display_name(t.device) if t.device else "",
                    "apk_path": t.apk.path if t.apk else "",
                    "package": getattr(t.apk, "package_name", "") or "",
                    "mode": str(getattr(t.mode, "value", t.mode)).lower(),
                    "state": v6_compat.map_status_to_snapshot_state(
                        row.get("status", "PENDING")),
                    "attempts": int(getattr(t, "attempts", 0) or 0),
                })
            if v6_compat.pending_count({"tasks": tasks}) == 0:
                v6_compat.clear_resume_snapshot()
            else:
                v6_compat.write_resume_snapshot(tasks, self._run_options())
        except Exception as exc:  # noqa: BLE001 - 快照同步失败不影响收尾
            log.warning("同步续跑快照失败：%s", exc)

    def _lock_ui(self, locked: bool) -> None:
        self.device_panel.refresh_btn.setEnabled(not locked)
        self.device_panel.wifi_btn.setEnabled(not locked)
        self.device_panel.scan_btn.setEnabled(not locked)
        self.device_panel.ftp_add_btn.setEnabled(not locked)
        self.apk_panel.remove_btn.setEnabled(not locked)
        self.seg_adb.setEnabled(not locked)
        self.seg_ftp.setEnabled(not locked)
        self.seg_mixed.setEnabled(not locked)
        self.settings_btn.setEnabled(not locked)
        self.save_preset_btn.setEnabled(not locked)
        self.history_btn.setEnabled(not locked)

    def _on_cancel_clicked(self) -> None:
        self.cancelled = True
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("正在取消…")
        self.pause_btn.setEnabled(False)
        if self._install_runner is not None:
            self._install_runner.request_cancel()

    def _on_pause_clicked(self) -> None:
        """M10：暂停/继续。汇总写“已暂停：已完成 n 个，待继续 m 个”。"""
        runner = self._install_runner
        if runner is None or not self.running:
            return
        if not self._paused:
            supported = runner.request_pause()
            self._paused = True
            self.pause_btn.setText("继续")
            pending = self._total - self._completed
            self.progress_lbl.setText(
                f"已暂停：已完成 {self._completed} 个，待继续 {pending} 个")
            if not supported:
                # 假设接口未到位：引擎无 pause_event，暂停只在混合批次两段之间生效
                self.results_panel.add_log_line(
                    "已请求暂停：当前引擎暂不支持中途暂停（核心 M10 未落地），"
                    "在跑的任务会跑完当前这一个，下一阶段开始前停住。")
        else:
            runner.request_resume()
            self._paused = False
            self.pause_btn.setText("暂停")
            self._tick_progress()

    def _tick_progress(self) -> None:
        if not self.running or self._total == 0:
            return
        # M10：已暂停时进度行写“已暂停：已完成 n 个，待继续 m 个”
        if self._paused:
            pending = self._total - self._completed
            self.progress_lbl.setText(
                f"已暂停：已完成 {self._completed} 个，待继续 {pending} 个")
            return
        elapsed = time.time() - self._started_at
        remaining = self._total - self._completed
        eta = ""
        if self._durations and remaining:
            avg = sum(self._durations) / len(self._durations)
            eta = f" · 预计还剩约 {core.format_duration(avg * remaining)}"
        self.progress_lbl.setText(
            f"{self._completed}/{self._total} · 已用 {core.format_duration(elapsed)}{eta}")

    # ---- 引擎回调（UI 线程） ----
    def _on_task_event(self, ev: dict) -> None:
        if self._closed:
            return  # 窗口已关闭：滞后事件丢弃
        tid = ev.get("task_id", "")
        row = self._task_rows.get(tid)
        if row is None:
            return
        status = ev.get("status", "")
        prev = row.get("status")
        row["status"] = status
        row["message"] = ev.get("message", row.get("message", ""))
        if ev.get("progress") is not None and self.mode in ("ftp", "mixed"):
            pct = int(ev["progress"] * 100)
            sent = core.format_size(ev.get("bytes_sent", 0))
            total = core.format_size(ev.get("bytes_total", 0))
            row["progress_text"] = f"传输中… {pct}% · {sent} / {total}"
        if status in ("SUCCESS", "FAILED", "SKIPPED", "PUSHED", "UNVERIFIED") \
                and prev not in (
                "SUCCESS", "FAILED", "SKIPPED", "PUSHED", "UNVERIFIED"):
            self._completed += 1
            # 耗时从任务对象读（TaskEvent 本身不带 duration）
            task = next((t for t in self._run_tasks if t.id == tid), None)
            if task is not None:
                dur = task.duration
                row["duration"] = dur
                if dur:
                    self._durations.append(float(dur))
                # M1：核心引擎若已写 verification 标记，直接展示（不改状态）。
                # VerificationStatus 是 str Enum，取 .value（"VERIFIED" 等）；
                # UNCHECKED 表示引擎没核对，留给事后补核，不写标记。
                verify = getattr(task, "verification", None)
                ver_val = getattr(verify, "value", verify)
                if ver_val and str(ver_val).upper() != "UNCHECKED":
                    row["verify"] = str(ver_val).upper()
                    row["installed_version"] = str(
                        getattr(task, "installed_version_name", "") or "")
                # 详情与导出用的 adb 原文从任务对象读（TaskEvent 本身不带 raw）
                if getattr(task, "raw_output", ""):
                    row["raw"] = task.raw_output
                # M1：任务终态到达即更新快照（崩溃时正在跑的仍是未完成）。
                try:
                    v6_compat.update_resume_task_state(
                        task.id or "",
                        status, int(getattr(task, "attempts", 0) or 0))
                except Exception:
                    pass
            if status == "PUSHED" and task is not None:
                # F-S3：设备上位置只取路径（不带整句文案），供位置列 + 点击复制
                m = re.search(r"已推送到 (.+?)，请在", task.message or "")
                row["remote_path"] = m.group(1) if m else task.message
        self.total_bar.setValue(self._completed)
        self.results_panel.update_task(
            tid, **{k: v for k, v in row.items() if k != "task_id"})
        self._update_device_progress()
        self._tick_progress()

    def _update_device_progress(self) -> None:
        """单台进度：该台已完成/总数（结果行按 device_id 分组统计）。"""
        totals: dict[str, list[int]] = {}
        for row in self._task_rows.values():
            did = row.get("device_id", "")
            done, total = totals.get(did, [0, 0])
            total += 1
            if row.get("status") in ("SUCCESS", "FAILED", "SKIPPED", "PUSHED",
                                     "UNVERIFIED"):
                done += 1
            totals[did] = [done, total]
        for did, (done, total) in totals.items():
            self.device_panel.set_device_progress(did, done, total)

    def _on_log_event(self, text: str, level: str) -> None:
        self.results_panel.add_log_line(text)

    def _on_engine_event(self, ev: dict) -> None:
        if self._closed:
            return  # 窗口已关闭：滞后事件丢弃，不收尾、不记历史
        kind = ev.get("kind")
        summary = ev.get("summary") or {}
        if not self.running:
            # 滞后/重复的引擎事件：本轮已收尾（或窗口已关闭），不再重复收尾，
            # 否则同一批会记两条历史（实测：重试失败的 failed 事件滞后投递）。
            return
        if kind == "not_ready":
            self._finish_run()
            self.results_panel.set_summary(summary.get("message", "安装核心尚未就绪"), failed=True)
            self.results_panel.add_log_line("核心未就绪：" + str(core.CORE_STATUS))
            return
        if kind == "failed":
            self._finish_run()
            self.results_panel.set_summary(f"执行失败：{summary.get('message', '')}", failed=True)
            return
        if kind in ("finished", "cancelled"):
            self._finish_run(cancelled=(kind == "cancelled" or self.cancelled))

    def _finish_run(self, cancelled: bool = False) -> None:
        # 取消后仍为 PENDING 的任务标“已跳过”（UX M9：没有状态不明的行）
        if cancelled:
            for tid, row in self._task_rows.items():
                if row.get("status") in ("PENDING", "RUNNING"):
                    row["status"] = "SKIPPED"
                    row["message"] = "已取消"
                    self.results_panel.update_task(
                        tid, **{k: v for k, v in row.items()
                                if k != "task_id"})
        self._elapsed_timer.stop()
        self.running = False
        self._paused = False
        self.progress_row.hide()
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("取消")
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText("暂停")
        self._lock_ui(False)
        self._update_start_button()
        self._update_steps()
        ok = sum(1 for r in self._task_rows.values() if r["status"] == "SUCCESS")
        pushed = sum(1 for r in self._task_rows.values() if r["status"] == "PUSHED")
        failed = sum(1 for r in self._task_rows.values() if r["status"] == "FAILED")
        # P1-6：UNVERIFIED（传完无法校验）计入失败，不再“总数对不上”
        unverified = sum(1 for r in self._task_rows.values()
                         if r["status"] == "UNVERIFIED")
        failed += unverified
        skipped = sum(1 for r in self._task_rows.values() if r["status"] == "SKIPPED")
        elapsed = core.format_duration(time.time() - self._started_at)
        n_devices = len({r.get("device_id", "") for r in self._task_rows.values()})
        unverified_note = (f" 其中 {unverified} 个未校验（服务端不支持 SIZE，"
                           "传完无法确认）" if unverified else "")
        rich = False
        if self.mode == "mixed":
            # M3：汇总 SUCCESS 和 PUSHED 分开计、颜色区分（蓝/琥珀）
            text = (f"完成：<b style='color:#0969DA'>{ok} 成功</b> · "
                    f"<b style='color:#B45309'>{pushed} 已送达</b> · "
                    f"{failed} 失败"
                    + (f" · {skipped} 已跳过" if skipped else "")
                    + f"，用时 {elapsed}。" + unverified_note)
            if cancelled:
                text = f"已取消：已完成 {ok + pushed + failed} 个，跳过 {skipped} 个。" + text
            rich = True
        elif self.mode == "ftp":
            text = (f"已送达 {pushed} 个文件到 {n_devices} 台设备。"
                    f"请在设备上打开 MT 管理器安装。（用时 {elapsed}）"
                    + (f" 推送失败 {failed} 个。" if failed else "")
                    + (f" 已跳过 {skipped} 个。" if skipped else "")
                    + (unverified_note + "。" if unverified else ""))
        else:
            if failed == 0 and skipped == 0:
                text = f"全部完成：{self._total} 次安装全部成功，用时 {elapsed}。"
            else:
                text = (f"完成：{ok} 成功 · {failed} 失败"
                        + (f" · {skipped} 已跳过" if skipped else "")
                        + f"，用时 {elapsed}。"
                        + (" 失败的可以点‘仅重试失败项’。" if failed else "")
                        + (unverified_note + "。" if unverified else ""))
                if cancelled:
                    text = f"已取消：已完成 {ok + failed} 个，跳过 {skipped} 个。" + text
        self._last_summary_text = text
        self._last_summary_rich = rich
        self.results_panel.set_summary(text, failed=(failed > 0), rich=rich)
        # P1-11：跑完后补刷一次运行中攒下的插拔事件。
        self._flush_pending_refresh()
        # M1：跑完按终态同步快照（全完成则清掉，还有未完成则留着下次续跑）。
        self._sync_resume_snapshot()
        # M5：每次运行结束自动记一条历史（只存元数据，密码绝不进历史）
        self._record_history(elapsed, cancelled)
        # M1：ADB 成功任务事后核对版本（引擎未写 verification 标记时 Qt 补做；
        # 核对失败不改 SUCCESS，只追加验证标记）
        self._start_post_run_verify()

    def _record_history(self, elapsed_text: str = "",
                        cancelled: bool = False) -> None:
        if not self._run_tasks:
            return
        try:
            ok = sum(1 for r in self._task_rows.values() if r["status"] == "SUCCESS")
            pushed = sum(1 for r in self._task_rows.values() if r["status"] == "PUSHED")
            # P1-6：UNVERIFIED 计入失败（与汇总视图口径一致）
            failed = sum(1 for r in self._task_rows.values()
                         if r["status"] in ("FAILED", "UNVERIFIED"))
            skipped = sum(1 for r in self._task_rows.values() if r["status"] == "SKIPPED")

            def _ver_count(want: str) -> int:
                return sum(1 for t in self._run_tasks
                           if str(getattr(
                               getattr(t, "verification", None), "value", ""))
                           == want)
            # 核心 RunSummary.mode 只有 ADB/FTP；build_run_record 后再把
            # mode 改回 UI 的模式串（混合批次为 "mixed"，否则重跑会丢 FTP 组）
            mode = (core.InstallMode.FTP if self.mode == "ftp"
                    else core.InstallMode.ADB)
            summary = core.RunSummary(
                mode=mode, total=len(self._run_tasks),
                success=ok, pushed=pushed, failed=failed, skipped=skipped,
                verified=_ver_count("VERIFIED"), mismatch=_ver_count("MISMATCH"),
                unverified=_ver_count("UNVERIFIED"),
                started_at=self._started_at, ended_at=time.time(),
                cancelled=cancelled)
            record = core.build_run_record(summary, self._run_tasks)
            record["mode"] = self.mode
            core.record_history(record)
        except Exception as exc:  # noqa: BLE001 - 历史写失败不影响主流程，只记日志
            self.results_panel.add_log_line(f"写安装历史失败：{exc}")

    def _start_post_run_verify(self) -> None:
        """M1：对 ADB 成功任务逐台核对设备上版本（后台，不阻塞界面）。"""
        pairs = []
        seen: set[tuple[str, str]] = set()
        for t in self._run_tasks:
            if (t.device is None or t.apk is None
                    or str(getattr(t.mode, "value", t.mode)).upper() != "ADB"):
                continue
            row = self._task_rows.get(t.id, {})
            if row.get("status") != "SUCCESS" or row.get("verify"):
                continue
            key = (t.device.id, t.apk.package_name or "")
            if key[1] and key not in seen:
                seen.add(key)
                pairs.append(key)
        if not pairs:
            return
        self._verify_total = len(pairs)
        worker = InstalledVersionWorker(pairs)
        worker.one_result.connect(self._on_verify_result)
        worker.all_done.connect(lambda _r: self._update_verify_summary())
        self._verify_worker = worker
        self._verify_thread = run_in_thread(worker)

    def _on_verify_result(self, device_id: str, package: str,
                          ver_name, ver_code) -> None:
        for t in self._run_tasks:
            if t.device is None or t.apk is None:
                continue
            if t.device.id != device_id or t.apk.package_name != package:
                continue
            row = self._task_rows.get(t.id, {})
            if row.get("status") != "SUCCESS" or row.get("verify"):
                continue
            if ver_name is None and ver_code is None:
                verify, disp = "UNVERIFIED", ""
            else:
                disp = ver_name or (f"v{ver_code}" if ver_code is not None else "")
                want_code = getattr(t.apk, "version_code", None)
                if want_code is not None and ver_code is not None:
                    verify = "VERIFIED" if ver_code == want_code else "MISMATCH"
                elif getattr(t.apk, "version_name", None) and ver_name:
                    verify = ("VERIFIED" if ver_name == t.apk.version_name
                              else "MISMATCH")
                else:
                    verify, disp = "UNVERIFIED", disp
            self._verify_counts[verify] = self._verify_counts.get(verify, 0) + 1
            self.results_panel.set_verify(t.id, verify, disp)

    def _update_verify_summary(self) -> None:
        """M1：汇总条追加“其中 N 已验证版本一致 · M 无法验证”一类计数。"""
        if not self._verify_total:
            return
        v = self._verify_counts.get("VERIFIED", 0)
        m = self._verify_counts.get("MISMATCH", 0)
        u = self._verify_counts.get("UNVERIFIED", 0)
        extra = (f"其中 {v} 已验证版本一致"
                 + (f" · {m} 版本不符" if m else "")
                 + (f" · {u} 无法验证" if u else "") + "。")
        base = self._last_summary_text
        if self._last_summary_rich:
            self.results_panel.set_summary(base + "<br>" + extra, rich=True)
        else:
            self.results_panel.set_summary(base + " " + extra)

    # ---- 重试 / 转 FTP / 导出 ----
    def _on_retry_failed(self) -> None:
        failed = self.results_panel.failed_task_ids()
        if not failed:
            return
        self._retry_task_ids(failed)

    def _on_retry_one(self, task_id: str) -> None:
        if task_id:
            self._retry_task_ids([task_id])

    def _retry_task_ids(self, task_ids: list[str]) -> None:
        # 只重置失败任务，不重建全部；重试用当前选项（审计 B18：重读选项）
        keep = [t for t in self._run_tasks if t.id in task_ids]
        if not keep:
            return
        # 优先用核心引擎的 retry_failed（与核心同语义）；没有引擎时直接复位字段
        engine = self._install_runner.engine if self._install_runner else None
        if engine is not None and hasattr(engine, "retry_failed"):
            try:
                engine.retry_failed()
            except Exception:
                pass
        for t in keep:
            t.status = core.InstallStatus.PENDING
            t.message = ""
            t.raw_output = ""
            t.started_at = 0.0
            t.ended_at = 0.0
            t.progress = 0.0
            t.bytes_sent = 0
        self._run_tasks = keep
        for t in keep:
            row = self._task_rows[t.id]
            row["status"] = "PENDING"
            row["message"] = ""
            row["raw"] = ""
            row["duration"] = None
            row["verify"] = ""
            row["installed_version"] = ""
            self.results_panel.update_task(
                t.id, **{k: v for k, v in row.items() if k != "task_id"})
        # 无 adb 时 ADB 任务没法跑：直接停下，不要起一个注定失败的线程——
        # 它的 failed 事件会滞后投递到后面的窗口，污染历史（实测）。
        # adb_ok 为 None（检测还没跑完）时实查一次 find_adb() 再决定。
        if self.mode in ("adb", "mixed"):
            adb_missing = (self.adb_ok is False or
                           (self.adb_ok is None and core.find_adb() is None))
            if adb_missing and any(
                    str(getattr(t.mode, "value", t.mode)).upper() == "ADB"
                    for t in keep):
                self.results_panel.add_log_line("ADB 不可用，无法重试失败项。")
                return
        self._start_run()

    def _on_switch_to_ftp(self, task_id: str) -> None:
        row = self._task_rows.get(task_id)
        if row is None:
            return
        task = next((t for t in self._run_tasks if t.id == task_id), None)
        ip = ""
        dev_name = ""
        if task is not None and task.device is not None:
            ip = (getattr(task.device, "wifi_ip", "") or "").split(",")[0].strip()
            dev_name = core.device_display_name(task.device)
        self.set_mode("ftp")
        if not ip:
            self.results_panel.set_summary(
                "已切换到 FTP 推包：该设备没有已知的 IP，请手动添加 FTP 设备后点“开始传包”。")
            return
        # P1-6：切过去时先对该 IP 做轻量探测（复用扫描探针逻辑），探测到才填端口/auth
        self.results_panel.set_summary(f"已切换到 FTP 推包：正在探测 {ip} 上的 FTP 服务…")
        worker = FtpProbeWorker(ip)
        worker.done.connect(
            lambda res: self._on_ftp_probed(res, ip, dev_name, task))
        worker.error.connect(
            lambda e: self.results_panel.set_summary(
                f"已切换到 FTP 推包：探测 {ip} 失败（{e}），请手动填写端口和账号。"))
        self._threads.append(run_in_thread(worker))

    def _on_ftp_probed(self, res, ip: str, dev_name: str, task) -> None:
        if res is not None:
            ep = {"key": f"{ip}:{res['port']}", "host": ip, "port": res["port"],
                  "username": "anonymous", "password": "", "remote_dir": "",
                  "nickname": core.device_remark(task.device) if task and task.device else "",
                  "auth_required": bool(res.get("auth_required")), "selected": True,
                  "banner": res.get("banner", ""), "matched_name": dev_name}
            if all(d["key"] != ep["key"] for d in self.device_panel.ftp_devices):
                self.device_panel.set_ftp_devices(
                    self.device_panel.ftp_devices + [ep])
            auth_note = "需要账号密码" if ep["auth_required"] else "匿名可登录"
            self.results_panel.set_summary(
                f"已切换到 FTP 推包：探测到 {ip}:{res['port']}（{auth_note}），"
                "该 APK 与设备已带过来，确认设备已选后点“开始传包”。")
        else:
            # 探测不到：提示手动填，不硬编码 2121/anonymous
            QMessageBox.information(
                self, "未探测到 FTP 服务",
                f"在 {ip} 上没有探测到 FTP 服务（已试 2121/21 端口）。\n"
                "请确认手机 MT 管理器里的 FTP 服务已开启，再手动填写端口和账号。")
            dlg = FtpDeviceDialog(self, preset={"host": ip})
            dlg.accepted_endpoint.connect(self._add_ftp_endpoint)
            dlg.exec()
            self.results_panel.set_summary(
                "已切换到 FTP 推包：请确认 FTP 设备已选后点“开始传包”。")
        self._on_selection_changed()

    def _on_export(self) -> None:
        # P1-9：Qt 导出改调核心 core/export.py；TXT 详细日志补远程路径与 adb 原文
        default = f"adb-install-{time.strftime('%Y%m%d_%H%M%S')}.csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "导出日志", default,
            "CSV 文件 (*.csv);;HTML 报告 (*.html);;文本文件 (*.txt)")
        if not path:
            return
        try:
            # 导出前把行里的 remote_path/raw 同步回任务对象（核心导出读任务对象）
            for t in self._run_tasks:
                row = self._task_rows.get(t.id, {})
                status = str(getattr(t.status, "value", t.status))
                if row.get("remote_path") and status == "PUSHED":
                    t.message = (f"已推送到 {row['remote_path']}，"
                                 "请在 MT 管理器里手动安装")
                if row.get("raw"):
                    t.raw_output = row["raw"]
            if path.lower().endswith(".html"):
                # M6：HTML 汇总报告（单文件、内联样式，每台设备一行）。
                core.export_results_html(self._run_tasks, path)
            elif path.lower().endswith(".txt"):
                core.export_results_log(self._run_tasks, path)
            else:
                core.export_results_csv(self._run_tasks, path)
            self.results_panel.add_log_line(f"日志已导出：{path}")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    # ------------------------------------------------------------------ 预设 / 历史 / 已装版本 / 卸载重装
    def _refresh_preset_combo(self) -> None:
        try:
            names = [p.get("name", "") for p in core.list_presets()]
        except Exception:
            names = []
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem("预设 ▾", None)
        for n in names:
            if n:
                self.preset_combo.addItem(n, n)
        self.preset_combo.setCurrentIndex(0)
        self.preset_combo.blockSignals(False)

    def _on_save_preset(self) -> None:
        """M2：把当前选择存成预设（设备按序列号/IP/备注匹配，APK 按包名+版本码匹配）。"""
        if not self.device_panel.selected_count() and not self.apk_panel.selected_count():
            QMessageBox.information(self, "保存为预设", "请先选择设备和 APK，再保存为预设。")
            return
        name, ok = QInputDialog.getText(self, "保存为预设", "预设名称：")
        if not ok or not name.strip():
            return
        name = name.strip()
        # 核心 Preset 形状：设备 {device_id, wifi_ip, remark}，
        # APK {package_name, version_code, version_name, path}
        devices = []
        for d in self.device_panel.selected_adb_devices():
            devices.append({"device_id": d.id, "wifi_ip": d.wifi_ip or "",
                            "remark": core.device_display_name(d)})
        for d in self.device_panel.selected_ftp_devices():
            devices.append({"device_id": d["key"], "wifi_ip": d.get("host", ""),
                            "remark": d.get("nickname", "") or d.get("host", "")})
        apks = []
        for a in self.apk_panel.selected_apks():
            apks.append({"package_name": a.package_name,
                         "version_code": a.version_code,
                         "version_name": a.version_name, "path": a.path})
        try:
            core.save_preset({"name": name, "mode": self.mode,
                              "devices": devices, "apks": apks,
                              "options": self._run_options()})
        except Exception as exc:
            QMessageBox.warning(self, "保存预设失败", str(exc))
            return
        self._refresh_preset_combo()
        idx = self.preset_combo.findData(name)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        self.preset_status.setText(f"已保存预设“{name}”")

    def _on_delete_preset(self) -> None:
        name = self.preset_combo.currentData()
        if not name:
            return
        if QMessageBox.question(self, "删除预设", f"删除预设“{name}”吗？",
                                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            core.delete_preset(name)
        except Exception as exc:
            QMessageBox.warning(self, "删除预设失败", str(exc))
            return
        self._refresh_preset_combo()
        self.preset_status.setText(f"已删除预设“{name}”")

    def _on_preset_chosen(self, idx: int) -> None:
        if idx <= 0:
            return
        name = self.preset_combo.itemData(idx)
        self.preset_combo.setCurrentIndex(0)
        if not name:
            return
        preset = core.load_preset(name)
        if preset is None:
            self.preset_status.setText(f"预设“{name}”找不到了")
            return
        self._apply_preset(preset)

    def _apply_preset(self, preset: dict) -> None:
        """M2：打开预设。缺失项标红列出，可一键移除缺失项再跑；匹配不到不静默跳过。

        匹配走核心 PresetStore.resolve()（ADB 按序列号/IP/备注，APK 按
        包名+版本码）。FTP 设备不在 DeviceInfo 列表里，先按已保存端点 /
        面板 FTP 键分流；包名+版本码对不上、但保存路径文件还在的 APK 也算
        找到（文件还在就能装），其余缺失项进对话框确认。
        """
        mode = str(preset.get("mode", "adb")).lower()
        if mode not in ("adb", "ftp", "mixed"):
            mode = "adb"
        saved_eps = {}
        try:
            saved_eps = core.load_ftp_endpoints()
        except Exception:
            pass
        ftp_keys = {d["key"] for d in self.device_panel.ftp_devices}
        want_ftp_keys: list[str] = []
        adb_wants = []
        for d in preset.get("devices", []):
            did = d.get("device_id", "")
            if did in ftp_keys or did in saved_eps:
                want_ftp_keys.append(did)
            else:
                adb_wants.append(d)
        res = core.resolve_preset(
            {"name": preset.get("name", ""), "mode": mode,
             "devices": adb_wants, "apks": preset.get("apks", []),
             "options": preset.get("options", {})},
            self.device_panel.devices, self.apk_panel.all_apks())
        found_devices = [core.device_display_name(d) for d in res["devices"]]
        # v4 M4：分组条目缺失时显示分组名，而不是空白。
        missing_devices = [(f"分组“{d.group}”" if getattr(d, "group", "")
                            else (d.remark or d.device_id))
                           for d in res["missing_devices"]]
        found_apks: list[str] = []
        missing_apks: list[str] = []
        apk_paths_to_add: list[str] = []
        for a in res["apks"]:
            label = f"{a.package_name or a.path} {a.version_name or ''}".strip()
            found_apks.append(label)
            if a.path and Path(a.path).is_file():
                apk_paths_to_add.append(a.path)
        for a in res["missing_apks"]:
            label = f"{a.package_name or a.path} {a.version_name or ''}".strip()
            if a.path and Path(a.path).is_file():
                found_apks.append(label)
                apk_paths_to_add.append(a.path)
            else:
                missing_apks.append(label)
        # FTP：已在面板或已保存的算找到（保存过的要加回面板）
        ftp_to_add = []
        for key in want_ftp_keys:
            if key in ftp_keys:
                found_devices.append(next(
                    (d.get("nickname", "") or d.get("host", "")
                     for d in self.device_panel.ftp_devices
                     if d["key"] == key), key))
            else:
                ep = saved_eps[key]
                found_devices.append(ep.remark or key)
                ftp_to_add.append(key)
        if missing_devices or missing_apks:
            dlg = PresetApplyDialog(
                self, preset.get("name", ""), found_devices, missing_devices,
                found_apks, missing_apks)
            if not dlg.exec():
                self.preset_status.setText(
                    f"已取消打开预设“{preset.get('name', '')}”（有缺失项）")
                return
        if mode != self.mode:
            self.set_mode(mode)
        # 先把保存过的 FTP 端点加回面板，再一次性设定选中集（避免多次覆盖）
        new_ftp = []
        for key in ftp_to_add:
            ep = saved_eps[key]
            new_ftp.append({
                "key": key, "host": ep.host, "port": ep.port,
                "username": ep.username, "password": "",
                "remote_dir": ep.remote_dir, "nickname": ep.remark,
                "auth_required": ep.auth_required, "selected": True,
                "banner": "", "matched_name": ""})
        if new_ftp:
            self.device_panel.set_ftp_devices(
                self.device_panel.ftp_devices + new_ftp)
        self.device_panel.set_selected_keys(
            [d.id for d in res["devices"]] + want_ftp_keys)
        if apk_paths_to_add:
            self.apk_panel.add_paths(apk_paths_to_add)
        self.preset_status.setText(f"已打开预设“{preset.get('name', '')}”")
        self._on_selection_changed()

    def _on_export_presets(self) -> None:
        """新 P1-2：预设页导出预设（调核心 bundle.export_bundle）。"""
        path, _ = QFileDialog.getSaveFileName(
            self, "导出预设", "adb-installer-presets.json",
            "预设导出文件 (*.json)")
        if not path:
            return
        try:
            out = v6_compat.export_presets_bundle(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导出预设失败", f"导出预设失败：{exc}")
            return
        self.preset_status.setText(f"预设已导出：{out}")
        QMessageBox.information(self, "导出预设", f"预设已导出：\n{out}")

    def _on_import_presets(self) -> None:
        """新 P1-2：预设页导入预设。导入前用 preview_bundle 查将覆盖的
        同名预设，弹确认并打印被覆盖的预设名；全坏文件明确报错。"""
        path, _ = QFileDialog.getOpenFileName(
            self, "导入预设", "", "预设导出文件 (*.json)")
        if not path:
            return
        preview = v6_compat.preview_bundle(path)
        if preview.get("errors"):
            QMessageBox.warning(
                self, "导入预设失败",
                "导入文件损坏，无法导入：\n" + "\n".join(preview["errors"]))
            return
        try:
            existing = {p.get("name", "") for p in core.list_presets()}
        except Exception:
            existing = set()
        overwrite = [n for n in (preview.get("presets") or []) if n in existing]
        if overwrite:
            if QMessageBox.question(
                    self, "导入预设",
                    "导入会覆盖以下同名预设：\n" + "\n".join(f"• {n}" for n in overwrite)
                    + "\n\n确定要覆盖吗？",
                    QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
                return
        try:
            result = v6_compat.import_presets_bundle(path)
        except Exception as exc:  # noqa: BLE001 - 全坏文件明确报错
            QMessageBox.warning(self, "导入预设失败", f"导入失败：{exc}")
            return
        imported = int(result.get("presets_imported", 0)) + int(
            result.get("history_imported", 0))
        errors = result.get("errors") or []
        if imported == 0 and errors:
            QMessageBox.warning(
                self, "导入预设失败",
                "一个都没导进去：\n" + "\n".join(errors))
            return
        msg = (f"已导入预设 {result.get('presets_imported', 0)} 个、"
               f"历史 {result.get('history_imported', 0)} 条")
        if overwrite:
            msg += "\n被覆盖的预设：" + "、".join(overwrite)
        if errors:
            msg += "\n注意：\n" + "\n".join(errors)
        self._refresh_preset_combo()
        self.preset_status.setText(msg.split("\n")[0])
        QMessageBox.information(self, "导入预设", msg)

    def _open_dashboard(self) -> None:
        """M6：统计仪表盘（只读 history.json 做聚合）。"""
        dlg = DashboardDialog(self)
        dlg.exec()

    # -- M5：APK 组 -----------------------------------------------------------
    def _on_add_apk_group(self, group: str) -> None:
        """APK 列表旁“添加一组”：整组加进列表；组内文件挪走的标红行，
        状态栏写清找不着几个，不静默跳过。"""
        added, missing = self.apk_panel.add_group_paths(group)
        self.apk_panel.refresh_group_combo()
        msg = f"已添加组“{group}”：{added} 个 APK"
        if missing:
            msg += f"；{len(missing)} 个文件找不到了（已标红）："
            msg += "、".join(Path(p).name for p in missing)
        self.apk_panel.set_status(msg)
        self._on_selection_changed()

    def _open_apk_groups(self) -> None:
        """M5：组增删改弹窗（新建/改名/删除组，组内 APK 增删）。"""
        dlg = ApkGroupDialog(self)
        dlg.exec()
        self.apk_panel.refresh_group_combo()

    # -- M1：断网/断电续跑 -----------------------------------------------------
    def _check_resume_snapshot(self) -> None:
        """启动时若 resume_snapshot.json 里有未完成任务，弹提示
        “上次有 N 个任务没跑完，要不要继续？”；点“是”进续跑确认
        （设备不在标灰、APK 挪走标红，确认后才跑；只续跑没跑完的）。"""
        if self._closed or self.running:
            return
        try:
            snap = v6_compat.load_resume_snapshot()
        except Exception:
            return
        n = v6_compat.pending_count(snap)
        if not snap or n == 0:
            return
        self._resume_snapshot = snap
        if QMessageBox.question(
                self, "上次的任务没跑完",
                f"上次有 {n} 个任务没跑完，要不要继续？\n"
                "（只续跑没跑完的，已完成的不会重跑）",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        self._resume_from_snapshot(snap)

    def _resume_from_snapshot(self, snap: dict) -> None:
        """续跑确认：重新做设备匹配与预检，设备不在标灰、APK 挪走标红，
        确认后才跑；只续跑没跑完的。"""
        tasks = [t for t in (snap.get("tasks") or [])
                 if str((t or {}).get("state", "")).lower() == "pending"]
        adb_ids = {d.id for d in self.device_panel.devices}
        ftp_keys = {d["key"] for d in self.device_panel.ftp_devices}
        rows = []
        for t in tasks:
            did = str(t.get("device_id", ""))
            p = str(t.get("apk_path", ""))
            label = (f"{t.get('device_label') or did} × "
                     f"{t.get('package') or Path(p).name}")
            rows.append({
                "key": str(t.get("key") or ""),
                "device_id": did, "apk_path": p,
                "label": label,
                "device_label": t.get("device_label") or did,
                "apk_label": t.get("package") or Path(p).name,
                "device_ok": did in adb_ids or did in ftp_keys,
                "apk_ok": bool(p) and Path(p).is_file(),
            })
        dlg = ResumeDialog(self, pending=len(tasks), rows=rows)
        if not dlg.exec():
            return
        runnable = dlg.runnable_keys()
        if not runnable:
            QMessageBox.information(self, "续跑", "没有能续跑的任务（设备不在或 APK 已移走）。")
            return
        # 选中续跑任务涉及的设备与 APK，再走正常开始流程（only_keys 过滤）。
        by_key = {r["key"]: r for r in rows}
        want_devs = {by_key[k]["device_id"] for k in runnable if k in by_key}
        self.device_panel.set_selected_keys(
            [d.id for d in self.device_panel.devices if d.id in want_devs]
            + [k for k in self.device_panel.ftp_devices
               if k["key"] in want_devs])
        apk_paths = [by_key[k]["apk_path"] for k in runnable
                     if k in by_key and by_key[k]["apk_path"]
                     and Path(by_key[k]["apk_path"]).is_file()]
        if apk_paths:
            self.apk_panel.add_paths(apk_paths)
        self._on_selection_changed()
        only = {(by_key[k]["device_id"], by_key[k]["apk_path"])
                for k in runnable if k in by_key}
        devices = self._run_devices()
        apks = self.apk_panel.selected_apks()
        problems = self._preflight(devices, apks)
        if problems:
            self.start_reason.setText("；".join(problems))
            self.results_panel.set_summary(
                "续跑前检查未通过：" + "；".join(problems), failed=True)
            return
        self._begin_run(devices, apks, only_keys=only)

    def _open_history(self) -> None:
        """M5：安装历史页。"""
        dlg = HistoryDialog(self)
        dlg.rerun_requested.connect(self._rerun_history)
        dlg.exec()

    def _rerun_history(self, rec: dict, auto_start: bool = False) -> None:
        """M5：重跑这批。按设备 id / APK 包名+版本码匹配，缺失的列出来，不静默跳过。
        auto_start=True（S6“重跑上次”确认后）：有缺失项也只跑能找到的部分，
        不再弹缺失提示框（确认弹窗里已经列过缺失项）。
        S8：重跑时该条历史的备注跟着显示（状态栏 + 日志）。"""
        try:
            note = v6_compat.get_history_note(rec)
        except Exception:
            note = ""
        if note:
            self.preset_status.setText(f"重跑这批（备注：{note}）")
            self.results_panel.add_log_line(f"重跑这批，备注：{note}")
        mode = str(rec.get("mode", "adb")).lower()
        if mode not in ("adb", "ftp", "mixed"):
            mode = "adb"
        tasks = rec.get("tasks", []) or []
        # 核心历史记录的 mode 来自 RunSummary（只有 ADB/FTP）；混合批次以
        # 任务实际模式为准：ADB 与 FTP 任务都有即 mixed
        modes = {str(t.get("mode", "")).upper() for t in tasks}
        if "ADB" in modes and "FTP" in modes:
            mode = "mixed"
        if mode != self.mode:
            self.set_mode(mode)
        missing: list[str] = []
        adb_ids = {d.id for d in self.device_panel.devices}
        want_adb = sorted({t.get("device_id", "") for t in tasks
                           if t.get("mode") == "ADB" and t.get("device_id")})
        for did in want_adb:
            if did not in adb_ids:
                missing.append(f"设备 {did} 不在列表中")
        ftp_keys = {d["key"] for d in self.device_panel.ftp_devices}
        saved_eps = {}
        try:
            saved_eps = core.load_ftp_endpoints()
        except Exception:
            pass
        new_ftp = []
        want_ftp_keys = []
        for t in tasks:
            if t.get("mode") != "FTP":
                continue
            key = t.get("device_id", "")
            if not key or key in want_ftp_keys:
                continue
            want_ftp_keys.append(key)
            if key in ftp_keys:
                pass
            elif key in saved_eps:
                ep = saved_eps[key]
                new_ftp.append({
                    "key": key, "host": ep.host, "port": ep.port,
                    "username": ep.username, "password": "",
                    "remote_dir": ep.remote_dir, "nickname": ep.remark,
                    "auth_required": ep.auth_required, "selected": True,
                    "banner": "", "matched_name": ""})
            else:
                missing.append(f"FTP 设备 {key} 不在列表中")
        if new_ftp:
            self.device_panel.set_ftp_devices(
                self.device_panel.ftp_devices + new_ftp)
        # 一次性设定选中集（ADB id + FTP key 都在同一个 _selected 集里）
        self.device_panel.set_selected_keys(
            [did for did in want_adb if did in adb_ids]
            + [k for k in want_ftp_keys
               if k in ftp_keys or k in saved_eps])
        apk_paths: list[str] = []
        for t in tasks:
            p = t.get("apk_path", "")
            if p and Path(p).is_file():
                apk_paths.append(p)
            else:
                hit = next((info for info in self.apk_panel.all_apks()
                            if info.package_name == t.get("package")
                            and info.version_code == t.get("version_code")), None)
                if hit is None:
                    missing.append(
                        f"APK {t.get('package') or t.get('apk', '')} 找不到文件")
        if apk_paths:
            self.apk_panel.add_paths(apk_paths)
        self._on_selection_changed()
        if missing:
            if auto_start:
                self.results_panel.set_summary(
                    "重跑：以下内容找不到了，已跳过，只跑能找到的部分："
                    + "；".join(missing))
            else:
                QMessageBox.information(
                    self, "重跑这批（有缺失项）",
                    "以下内容找不到了，已跳过，只跑能找到的部分：\n" + "\n".join(missing))
                return
        self._on_start_clicked()

    def _on_rerun_last(self) -> None:
        """S6：首页“重跑上次”——读最新一条历史记录，设备+APK+选项原样恢复；
        设备不在了 / APK 文件挪走了在确认弹窗里标红列出（复用
        PresetApplyDialog：缺失项红色、不静默跳过），确认后直接跑。"""
        rec = core.latest_history()
        if rec is None:
            QMessageBox.information(self, "重跑上次", "还没有安装历史，先跑一批再回来。")
            return
        tasks = rec.get("tasks", []) or []
        adb_ids = {d.id for d in self.device_panel.devices}
        ftp_keys = {d["key"] for d in self.device_panel.ftp_devices}
        saved_eps = {}
        try:
            saved_eps = core.load_ftp_endpoints()
        except Exception:
            pass
        found_devices, missing_devices = [], []
        seen_dev: set[str] = set()
        for t in tasks:
            did = t.get("device_id", "")
            if not did or did in seen_dev:
                continue
            seen_dev.add(did)
            label = t.get("device_name") or did
            if t.get("mode") == "FTP":
                (found_devices if did in ftp_keys or did in saved_eps
                 else missing_devices).append(label)
            else:
                (found_devices if did in adb_ids
                 else missing_devices).append(label)
        found_apks, missing_apks = [], []
        seen_apk: set[str] = set()
        for t in tasks:
            p = t.get("apk_path", "")
            label = f"{t.get('package') or p} {t.get('version_name') or ''}".strip()
            if label in seen_apk:
                continue
            seen_apk.add(label)
            if p and Path(p).is_file():
                found_apks.append(label)
            elif next((info for info in self.apk_panel.all_apks()
                       if info.package_name == t.get("package")
                       and info.version_code == t.get("version_code")), None):
                found_apks.append(label)
            else:
                missing_apks.append(label)
        dlg = PresetApplyDialog(self, "上次运行", found_devices, missing_devices,
                                found_apks, missing_apks)
        dlg.setWindowTitle("重跑上次运行")
        if not dlg.exec():
            return
        self._rerun_history(rec, auto_start=True)

    # -- P1-4：单任务取消（结果行右键“跳过这一项”）------------------------
    def _on_skip_task(self, task_id: str) -> None:
        """在跑的调引擎 cancel_task（杀进程后引擎发 SKIPPED 事件），
        排队的直接标 SKIPPED；行状态立即更新，引擎事件到达时不再重复计数。"""
        row = self._task_rows.get(task_id)
        if row is None or row.get("status") not in ("PENDING", "RUNNING"):
            return
        ok = False
        runner = self._install_runner
        if runner is not None and self.running:
            try:
                ok = bool(runner.cancel_task(task_id))
            except Exception:
                ok = False
        if not ok and runner is None:
            # 未在跑：没有引擎可取消，但行还在等待队列里，直接标跳过
            ok = True
        if not ok:
            self.results_panel.add_log_line(f"跳过 {task_id} 失败：引擎里没有这个任务")
            return
        prev = row.get("status")
        row["status"] = "SKIPPED"
        row["message"] = "已跳过（手动跳过这一项）"
        self.results_panel.update_task(
            task_id, **{k: v for k, v in row.items() if k != "task_id"})
        if self.running and prev not in ("SUCCESS", "FAILED", "SKIPPED",
                                         "PUSHED", "UNVERIFIED"):
            self._completed += 1
            self.total_bar.setValue(self._completed)
        self._update_device_progress()
        self._tick_progress()

    # -- P2-13：失败行一键动作 ---------------------------------------------
    def _on_failure_action(self, task_id: str, action: str) -> None:
        """按 errors.py 的 action 执行：改选项后重跑 / 卸载重装 / 转 FTP 等。
        危险动作（卸载重装）仍走原有的二次确认；其余只是改选项+重试。"""
        if action == "retry_downgrade":
            core.settings.set("allow_downgrade", True)
            core.settings.save()
            self.results_panel.add_log_line("已勾选“允许降级”，正在重跑这一行…")
            self._on_retry_one(task_id)
        elif action == "retry_replace":
            core.settings.set("install_replace", True)
            core.settings.save()
            self.results_panel.add_log_line("已勾选“覆盖安装”，正在重跑这一行…")
            self._on_retry_one(task_id)
        elif action == "retry_test_only":
            core.settings.set("allow_test_packages", True)
            core.settings.save()
            self.results_panel.add_log_line("已勾选“允许安装测试包”，正在重跑这一行…")
            self._on_retry_one(task_id)
        elif action == "uninstall_reinstall":
            self._on_uninstall_reinstall(task_id)
        elif action == "switch_ftp":
            self._on_switch_to_ftp(task_id)
        elif action == "free_space":
            task = next((t for t in self._run_tasks if t.id == task_id), None)
            free = None
            if task is not None and task.device is not None:
                free = core.get_free_space(task.device.id)
            if free is not None:
                QMessageBox.information(
                    self, "剩余空间",
                    f"设备剩余空间：{core.format_size(free)}。\n"
                    "请到设备上清理存储空间（删不用的应用/视频/缓存）后再重试。")
            else:
                QMessageBox.information(
                    self, "剩余空间",
                    "查不到设备剩余空间（设备可能已断开）。\n"
                    "请到设备上清理存储空间后再重试。")
        elif action == "reconnect":
            self.results_panel.add_log_line("正在重新连接设备…")
            self._refresh_devices()
        elif action == "authorize":
            QMessageBox.information(
                self, "去手机上点允许",
                "请在手机弹窗上点“允许 USB 调试”（或在设置里开启“USB 安装”权限），"
                "然后点“刷新设备”再重试。")
        elif action == "replace_apk":
            QMessageBox.information(
                self, "换一个安装包",
                "这个 APK 文件损坏 / 架构 / 系统版本不匹配，请换一个安装包后重新添加。")
            self._add_apk_files()
        elif action == "retry":
            self._on_retry_one(task_id)

    # -- M4：设备上已装版本对比 -------------------------------------------
    def _schedule_installed_fetch(self) -> None:
        """选中变化后防抖 600ms 再查已装版本（避免每次点选都刷一轮 dumpsys）。"""
        if self._installed_fetch_timer is not None:
            self._installed_fetch_timer.stop()
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(self._fetch_installed_versions)
        timer.start(600)
        self._installed_fetch_timer = timer

    def _fetch_installed_versions(self) -> None:
        if self.running or self.mode == "ftp":
            return
        devices = self.device_panel.selected_adb_devices()
        apks = [a for a in self.apk_panel.selected_apks() if a.package_name]
        if not devices or not apks:
            return
        pairs = [(d.id, a.package_name) for d in devices for a in apks][:120]
        if self._installed_thread is not None and self._installed_thread.isRunning():
            return
        worker = InstalledVersionWorker(pairs)
        worker.one_result.connect(self._on_installed_result)
        self._installed_worker = worker
        self._installed_thread = run_in_thread(worker)

    def _on_installed_result(self, device_id: str, package: str,
                             ver_name, ver_code) -> None:
        self._installed_map.setdefault(package, {})[device_id] = (ver_name, ver_code)
        names = {d.id: core.device_display_name(d)
                 for d in self.device_panel.devices}
        ids = [d.id for d in self.device_panel.selected_adb_devices()]
        self.apk_panel.set_installed_versions(self._installed_map, names, ids)

    def _on_skip_up_to_date(self, package: str, version_code) -> None:
        """M4：相同版本一键“跳过已是最新”——只跳过该包在已是该版本设备上的任务。"""
        added = 0
        per_device = self._installed_map.get(package, {})
        for did, (vn, vc) in per_device.items():
            if vc is not None and version_code is not None and vc == version_code:
                for a in self.apk_panel.selected_apks():
                    if a.package_name == package and a.version_code == version_code:
                        if (did, a.path) not in self._skip_pairs:
                            self._skip_pairs.add((did, a.path))
                            added += 1
        if added:
            self.apk_panel.set_skip_count(len(self._skip_pairs))
            self.apk_panel.set_status(f"已跳过 {added} 个已是最新版本的安装")
            self._update_start_button()

    def _on_clear_skips(self) -> None:
        self._skip_pairs.clear()
        self.apk_panel.set_skip_count(0)
        self.apk_panel.set_status("")
        self._update_start_button()

    # -- M6：卸载旧版再装 ---------------------------------------------------
    def _on_uninstall_reinstall(self, task_id: str) -> None:
        """M6：失败行“卸载旧版再装”。二次确认（明写会丢失应用数据），只对这一行生效。"""
        task = next((t for t in self._run_tasks if t.id == task_id), None)
        if task is None or task.device is None or task.apk is None:
            return
        package = task.apk.package_name or ""
        if not package:
            QMessageBox.information(self, "卸载旧版再装", "该 APK 没有包名，无法卸载旧版。")
            return
        dev_name = core.device_display_name(task.device)
        if QMessageBox.question(
                self, "卸载旧版再装",
                f"将先在 {dev_name} 上卸载 {package}，再重新安装。\n\n"
                "⚠ 卸载会丢失该应用在设备上的数据（聊天记录、存档、登录状态等），"
                "且无法恢复。\n\n只对这一行生效，不会影响其它任务。确定继续吗？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        self.results_panel.add_log_line(f"正在卸载 {dev_name} 上的 {package}…")
        ok, raw = core.uninstall_app(task.device.id, package)
        if not ok:
            QMessageBox.warning(
                self, "卸载失败",
                f"卸载 {package} 失败，未重新安装。\n{raw[:300]}")
            self.results_panel.add_log_line(f"卸载失败：{raw[:300]}")
            return
        self.results_panel.add_log_line(f"已卸载 {package}，正在重新安装…")
        self._retry_task_ids([task_id])

    # ------------------------------------------------------------------ 设置/撤销
    def _open_settings(self) -> None:
        dlg = SettingsDialog(self)
        if dlg.exec():
            # v4 M4：设置弹窗里改了分组（增删改名）后，设备映射可能已变，
            # 重新回填并刷新设备区（改名/删组即时生效）。
            core.apply_device_groups(self.device_panel.devices)
            self.device_panel.set_devices(self.device_panel.devices)
            self._update_start_button()
            # v4 M9/M10：主题模式与插拔监听可能改了，立即生效。
            self._apply_effective_theme()
            self._sync_device_watcher()
            # v5 M10：WiFi 自动重连开关可能改了，立即生效。
            self._sync_wifi_reconnect()

    def _show_undo(self, message: str, payload) -> None:
        self._undo_payload = payload
        self.undo_lbl.setText(f"{message}，5 秒内可撤销")
        self.undo_row.show()
        if self._undo_timer is not None:
            self._undo_timer.stop()
        self._undo_timer = QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.timeout.connect(self.undo_row.hide)
        self._undo_timer.start(5000)

    def _on_undo(self) -> None:
        if self._undo_payload is not None:
            self.apk_panel.restore_removed(self._undo_payload)
            self._undo_payload = None
        self.undo_row.hide()
        self._on_selection_changed()

    # ------------------------------------------------------------------ 拖拽/键盘
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.drop_overlay.setGeometry(self.rect().adjusted(10, 10, -10, -10))
            self.drop_overlay.show()
            self.drop_overlay.raise_()

    def dragLeaveEvent(self, event) -> None:
        self.drop_overlay.hide()

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop_overlay.hide()
        urls = event.mimeData().urls()
        files, folders = [], []
        for u in urls:
            p = u.toLocalFile()
            if not p:
                continue
            if Path(p).is_dir():
                folders.append(p)
            elif p.lower().endswith(".apk"):
                files.append(p)
        if files:
            self._add_apk_paths(files)
        for folder in folders:
            self._add_apk_folder_path(folder)
        event.acceptProposedAction()

    def _add_apk_folder_path(self, folder: str) -> None:
        worker = FolderScanWorker(folder)
        worker.found.connect(lambda paths: self._on_folder_found(folder, paths))
        self._threads.append(run_in_thread(worker))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key_Escape:
            self.drop_overlay.hide()
            return
        mods = event.modifiers()
        focus = QApplication.focusWidget()
        if mods & Qt.ControlModifier and event.key() == Qt.Key_F:
            if focus is self.apk_panel.search_edit or self.apk_panel.list.hasFocus():
                self.apk_panel.search_edit.setFocus()
            else:
                self.device_panel.search_edit.setFocus()
            return
        if mods & Qt.ControlModifier and event.key() == Qt.Key_A:
            if self.device_panel.list.hasFocus():
                self.device_panel._set_all(True)
                return
            if self.apk_panel.list.hasFocus():
                self.apk_panel.select_all(True)
                return
            if self.results_panel.table.hasFocus():
                self.results_panel.table.selectAll()
                return
        if event.key() == Qt.Key_Delete and self.results_panel.table.hasFocus():
            # P1-10：结果表 Delete 键明确不处理——结果行是运行记录，
            # 不是可删除的列表项；按 Delete 不删行、不报错、不弹框。
            return
        if event.key() == Qt.Key_Delete and self.apk_panel.list.hasFocus():
            self.apk_panel.delete_selected_rows()
            self._on_selection_changed()
            return
        if event.key() == Qt.Key_Space and (
                self.device_panel.list.hasFocus() or self.apk_panel.list.hasFocus()):
            if self.apk_panel.list.hasFocus():
                self.apk_panel.toggle_focused()
            else:
                item = self.device_panel.list.currentItem()
                if item is not None:
                    self.device_panel._on_item_clicked(item)
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if focus is self.start_btn and self.start_btn.isEnabled():
                self._on_start_clicked()
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "drop_overlay") and self.drop_overlay.isVisible():
            self.drop_overlay.setGeometry(self.rect().adjusted(10, 10, -10, -10))

    def closeEvent(self, event) -> None:
        # M8：强制关闭已确认时直接关，不再等线程。
        if self._force_close:
            if self._close_timer is not None:
                self._close_timer.stop()
            self._closed = True
            super().closeEvent(event)
            return
        # M10：先停 WiFi 自动重连（正在等的重连定时器不再触发）。
        if self._wifi_reconnect is not None:
            try:
                self._wifi_reconnect.stop()
            except Exception:
                pass
        # M9：先停插拔监听（后台线程），再走原有关闭流程。
        if self._device_watcher is not None:
            try:
                self._device_watcher.stop()
            except Exception:
                pass
            self._device_watcher = None
        # 先停掉防抖定时器：窗口只是隐藏未析构，定时器稍后触发会再起 worker
        # 线程，进程退出时线程还在跑就会 "QThread: Destroyed while running"。
        if self._installed_fetch_timer is not None:
            self._installed_fetch_timer.stop()
        try:
            core.settings.set("window_width", self.width())
            core.settings.set("window_height", self.height())
            core.settings.save()
        except Exception:
            pass
        core.settings.cancel_pending_save()
        # 取消刷新/扫描 worker
        for worker in (self._refresh_worker, self._scan_worker,
                       self._installed_worker, self._verify_worker):
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:
                    pass
        # P0-4：关闭时安装引擎必须真正停下来。InstallRunner 只调 worker.cancel()
        # 是不够的（引擎自有 cancel_event），必须调 request_cancel()，等引擎线程
        # 真正结束再关闭；超时后不析构仍在运行的线程，拒绝关闭并提示“正在停止…”。
        runner = self._install_runner
        thread = self._install_thread
        if runner is not None and _thread_running(thread):
            try:
                runner.request_cancel()
            except Exception:
                pass
            self._defer_close(event, [thread])
            return
        pending = [t for t in list(self._threads) if _thread_running(t)]
        for t in (self._refresh_thread, self._scan_thread,
                  self._installed_thread, self._verify_thread):
            if _thread_running(t) and t not in pending:
                pending.append(t)
        if pending:
            for t in pending:
                try:
                    t.quit()
                except Exception:
                    pass
            self._defer_close(event, pending)
            return
        # 关闭真正被接受：此后到达的滞后引擎/任务事件一律丢弃（实测：已关闭
        # 窗口的 failed 事件会在后面的测试/窗口里投递，污染历史）。
        self._closed = True
        super().closeEvent(event)

    def _defer_close(self, event, threads) -> None:
        """线程还在跑：先拒绝关闭，等线程结束时再关（finished -> close）。

        M8/P2-1：超过 30 秒还不结束，弹二次确认“仍要关闭（可能残留进程）”，
        用户确认后强制关并记 warning；正常关闭行为不变。"""
        if self._close_pending:
            self.statusBar().showMessage("正在停止…请稍候再关闭")
            event.ignore()
            return
        self._close_pending = True
        self.statusBar().showMessage("正在停止…")
        for t in threads:
            try:
                t.finished.connect(self.close)
            except Exception:
                pass
        # 30 秒后还没关掉：二次确认强制关闭（只弹一次，见 _on_close_wait_timeout）。
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.setInterval(30000)
        self._close_timer.timeout.connect(self._on_close_wait_timeout)
        self._close_timer.start()
        event.ignore()

    def _should_prompt_force_close(self) -> bool:
        """M8：offscreen（测试）环境不弹模态框；测试可 monkeypatch 本方法
        走确认分支。"""
        app = QApplication.instance()
        return app is None or app.platformName() != "offscreen"

    def _on_close_wait_timeout(self) -> None:
        """M8：_defer_close 等待超 30 秒后的强制关闭出口。"""
        if not self._close_pending or self._closed:
            return
        # offscreen（测试）环境不弹模态框：只记 warning，不替用户做决定。
        if not self._should_prompt_force_close():
            log.warning("关闭等待超 30 秒（offscreen 环境，不弹强制关闭确认）")
            return
        if QMessageBox.question(
                self, "仍要关闭吗？",
                "安装 / 后台线程 30 秒还没停下来。\n\n"
                "点“是”会强制关闭窗口，可能残留后台进程（adb / 安装线程）；"
                "点“否”继续等它停下来。",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        log.warning("用户确认强制关闭：后台线程 30 秒未结束，可能残留进程")
        self._force_close = True
        self.close()


def _thread_running(t) -> bool:
    """QThread 可能已被 Shiboken 删掉（finished 后 deleteLater），直接调
    isRunning() 会抛 RuntimeError；这里一律安全判断。"""
    try:
        return t is not None and bool(t.isRunning())
    except RuntimeError:
        return False


def main() -> int:
    import sys
    app = QApplication(sys.argv)
    app.setApplicationName("ADB 批量安装工具")
    try:
        win = MainWindow()
    except RuntimeError as exc:
        # P1-7：核心缺失即大声失败（启动弹框说明缺哪个模块并退出）
        QMessageBox.critical(None, "核心缺失，无法启动", str(exc))
        return 2
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
