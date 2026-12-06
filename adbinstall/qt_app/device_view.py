"""设备区：卡片式设备行（UX §4.1 / M2 / M3）+ FTP 设备区与扫描（UX §5/§6）。

- 整行可点、复选框 >=20px（QSS 控制）、状态点、USB/WiFi 徽标、型号+序列号/IP 分层。
- 备注名可改、按序列号/IP 持久化（core_adapter.settings.device_names）。
- 刷新显示“正在刷新…（n/m）”可取消；WiFi 连接/配对/mDNS 合并进 dialogs.WifiDialog。
- FTP 模式：扫描条（网段/端口/扫描/取消/实时进度）+ 发现列表 + MT 引导卡片。
"""
from __future__ import annotations

import time
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from . import core_adapter as core

STATUS_DOT = {
    "ONLINE": ("●", "#2EA043", "在线"),
    "OFFLINE": ("●", "#8A8A8A", "离线"),
    "UNAUTHORIZED": ("●", "#E8590C", "未授权"),
    "RUNNING": ("●", "#0969DA", "安装中"),
    "CONNECTING": ("●", "#0969DA", "连接中"),
    "PAIRING": ("●", "#0969DA", "配对中"),
    "UNKNOWN": ("●", "#8A8A8A", "未知"),
}

EMPTY_ADB = ("还没有设备。① 用 USB 线连上手机，在手机上点‘允许 USB 调试’；"
             "② 或点右上角‘＋ WiFi’连接无线调试；③ 然后点‘刷新设备’。")
EMPTY_FTP = "还没有 FTP 设备。先在手机上开启 MT 管理器 FTP 服务，再点“扫描局域网 FTP 设备”。"
MT_GUIDE_TEXT = (
    "在手机上开启 FTP 服务（只需做一次）：\n"
    "  1. 打开 MT 管理器\n"
    "  2. 找到“FTP 服务”/“远程管理”并打开\n"
    "  3. 点“开启服务”，记下屏幕上显示的地址、端口、账号密码\n"
    "     （一般是 ftp://192.168.x.x:2121，多数情况下账号密码为空）\n"
    "  4. 回到电脑上点“扫描局域网 FTP 设备”，找到这台手机，点一下就能传了\n"
    "\n注意：手机和电脑必须连同一个 WiFi；传完后记得在 MT 管理器里关掉 FTP 服务。"
)


class _Card(QWidget):
    """一行设备卡片（QListWidget 的 itemWidget）。"""

    rename_requested = Signal(str)       # device key
    disconnect_requested = Signal(str)   # device key
    groups_requested = Signal(str)       # v4 M4：设备分组按钮（device key）

    def __init__(self, key: str, title: str, sub: str, status: str,
                 badge: str, checked: bool, progress_text: str = "",
                 is_wifi: bool = False, parent=None,
                 show_groups: bool = False, extras_html: str = "") -> None:
        super().__init__(parent)
        self.key = key
        dot, color, tip = STATUS_DOT.get(status, STATUS_DOT["UNKNOWN"])
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)
        self.checkbox = QCheckBox()
        self.checkbox.setChecked(checked)
        self.checkbox.setMinimumSize(22, 22)
        layout.addWidget(self.checkbox, 0, Qt.AlignTop)
        dot_lbl = QLabel(dot)
        dot_lbl.setObjectName("statusDot")
        dot_lbl.setStyleSheet(f"color: {color};")
        dot_lbl.setToolTip(tip)
        layout.addWidget(dot_lbl, 0, Qt.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(1)
        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        name_lbl = QLabel(title)
        name_lbl.setStyleSheet("font-weight: bold;")
        title_row.addWidget(name_lbl)
        badge_lbl = QLabel(f"[{badge}]")
        badge_lbl.setStyleSheet("color: #0969DA; font-size: 11px;")
        title_row.addWidget(badge_lbl)
        title_row.addStretch()
        text.addLayout(title_row)
        sub_lbl = QLabel(sub)
        sub_lbl.setObjectName("subLabel")
        sub_lbl.setWordWrap(True)
        text.addWidget(sub_lbl)
        # M3：电量/剩余空间行（第二行后追加）：如“🔋 82% · 剩余 12.3 GB”；
        # 查不到的项不显示；低电量/空间不足时对应片段着色（富文本）。
        self.extras_lbl = QLabel(extras_html)
        self.extras_lbl.setObjectName("extrasLabel")
        self.extras_lbl.setTextFormat(Qt.RichText)
        self.extras_lbl.setWordWrap(True)
        self.extras_lbl.setVisible(bool(extras_html))
        text.addWidget(self.extras_lbl)
        # P1-14：进度行常驻（空时隐藏），行级更新只改这一行，不重建列表
        self.prog_lbl = QLabel(progress_text)
        self.prog_lbl.setStyleSheet("color: #0969DA; font-size: 12px;")
        self.prog_lbl.setVisible(bool(progress_text))
        text.addWidget(self.prog_lbl)
        layout.addLayout(text, 1)
        side = QVBoxLayout()
        side.setSpacing(2)
        rename_btn = QPushButton("✎ 备注")
        rename_btn.setObjectName("smallButton")
        rename_btn.clicked.connect(lambda: self.rename_requested.emit(self.key))
        side.addWidget(rename_btn)
        if show_groups:
            # v4 M4：给这台设备分配分组（多选；主窗口接线后弹 GroupAssignDialog）
            grp_btn = QPushButton("分组")
            grp_btn.setObjectName("smallButton")
            grp_btn.clicked.connect(lambda: self.groups_requested.emit(self.key))
            side.addWidget(grp_btn)
        if is_wifi:
            disc_btn = QPushButton("断开")
            disc_btn.setObjectName("smallButton")
            disc_btn.clicked.connect(lambda: self.disconnect_requested.emit(self.key))
            side.addWidget(disc_btn)
        side.addStretch()
        layout.addLayout(side)

    def set_progress_text(self, text: str) -> None:
        """P1-14：只改本卡片的进度行，不重建列表。"""
        self.prog_lbl.setText(text)
        self.prog_lbl.setVisible(bool(text))


class _GroupHeader(QWidget):
    """v4 M4：分组折叠头（一行）：展开/折叠 + 该组全选/全不选。"""

    toggle_requested = Signal(str)          # 分组名（未分组为 ""）
    select_requested = Signal(str, bool)    # (分组名, 全选/全不选)

    def __init__(self, name: str, total: int, selected: int,
                 collapsed: bool, parent=None) -> None:
        super().__init__(parent)
        self.name = name
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(6)
        label = name if name else "未分组"
        self.toggle_btn = QPushButton(
            f"{'▶' if collapsed else '▼'} {label}（{total}台，已选 {selected}台）")
        self.toggle_btn.setObjectName("smallButton")
        self.toggle_btn.clicked.connect(lambda: self.toggle_requested.emit(name))
        layout.addWidget(self.toggle_btn)
        layout.addStretch()
        all_btn = QPushButton("全选")
        all_btn.setObjectName("smallButton")
        all_btn.clicked.connect(lambda: self.select_requested.emit(name, True))
        layout.addWidget(all_btn)
        none_btn = QPushButton("全不选")
        none_btn.setObjectName("smallButton")
        none_btn.clicked.connect(lambda: self.select_requested.emit(name, False))
        layout.addWidget(none_btn)


class DevicePanel(QFrame):
    """步骤 ①：设备区。ADB 模式与 FTP 模式共用一个列表，内容随模式切换。"""

    selection_changed = Signal()
    refresh_requested = Signal()
    refresh_cancel_requested = Signal()
    wifi_dialog_requested = Signal()
    scan_requested = Signal(str, object)  # (subnet_text, ports: list[int])
    scan_cancel_requested = Signal()
    ftp_add_requested = Signal()
    guide_scan_requested = Signal()
    rename_device = Signal(str, str)    # (key, current_name)
    disconnect_requested = Signal(str)  # P0-3：WiFi 设备卡片“断开”按钮（主窗口接线）
    # v4 M4：卡片“分组”按钮（key, 当前分组列表），主窗口接线后弹 GroupAssignDialog
    assign_groups_requested = Signal(str, list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        self.mode = "adb"
        self.devices: list = []          # DeviceInfo（ADB 模式）
        self.ftp_devices: list[dict] = []  # FtpEndpoint dict（FTP 模式）
        self._selected: set[str] = set()
        self._refreshing = False
        self._scanning = False
        self._cards: dict[str, _Card] = {}  # key -> 当前显示的卡片（行级更新用）
        # v4 M4：折叠状态（分组名 -> 已折叠；未分组用 ""）。只藏卡片，不动
        # _selected，所以折叠/展开不丢选中；_rebuild 全程复用这份状态。
        self._collapsed: set[str] = set()
        # P1-14 / P2-5：进度字典是实例属性，不再是类属性（多实例不再共享）
        self._device_progress: dict[str, tuple[int, int] | None] = {}
        # M3：已选 APK 总大小（字节，主窗口随选中变化同步进来），用于卡片
        # 上“剩余空间装不下已选 APK”时标红；0 表示还没选 APK，不标红。
        self._apk_total_size: int = 0
        # M6/P1-13：本次扫描用的端口列表（默认读设置 ftp_scan_ports）。
        self._scan_ports: list[int] = list(core.get_scan_ports())

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        self.title_lbl = QLabel("① 设备")
        self.title_lbl.setObjectName("stepLabel")
        self.title_lbl.setProperty("state", "current")
        head.addWidget(self.title_lbl)
        head.addStretch()
        self.count_lbl = QLabel("已选 0 / 共 0 台")
        self.count_lbl.setObjectName("countLabel")
        head.addWidget(self.count_lbl)
        root.addLayout(head)

        sub = QLabel("插上 USB 或连上 WiFi，设备出现在这里才算连上")
        sub.setObjectName("subLabel")
        root.addWidget(sub)

        toolbar = QHBoxLayout()
        self.refresh_btn = QPushButton("刷新设备")
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        toolbar.addWidget(self.refresh_btn)
        self.wifi_btn = QPushButton("＋ WiFi")
        self.wifi_btn.clicked.connect(self.wifi_dialog_requested.emit)
        toolbar.addWidget(self.wifi_btn)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setObjectName("smallButton")
        self.select_all_btn.clicked.connect(lambda: self._set_all(True))
        toolbar.addWidget(self.select_all_btn)
        self.invert_btn = QPushButton("反选")
        self.invert_btn.setObjectName("smallButton")
        self.invert_btn.clicked.connect(lambda: self._set_all(None))
        toolbar.addWidget(self.invert_btn)
        toolbar.addStretch()
        root.addLayout(toolbar)

        self.refresh_lbl = QLabel("")
        self.refresh_lbl.setObjectName("hintLabel")
        self.refresh_lbl.hide()
        root.addWidget(self.refresh_lbl)
        self.refresh_cancel_btn = QPushButton("取消刷新")
        self.refresh_cancel_btn.setObjectName("smallButton")
        self.refresh_cancel_btn.clicked.connect(self.refresh_cancel_requested.emit)
        self.refresh_cancel_btn.hide()
        root.addWidget(self.refresh_cancel_btn)

        # ---- FTP 扫描条（仅 FTP 模式可见）----
        self.scan_bar = QFrame()
        scan_layout = QVBoxLayout(self.scan_bar)
        scan_layout.setContentsMargins(0, 0, 0, 0)
        scan_layout.setSpacing(6)
        row = QHBoxLayout()
        row.addWidget(QLabel("网段"))
        # P1-13：网段下拉（可手填）：本机各网卡的网段（调核心
        # list_local_subnets），多网卡/VPN 环境可切换；lineEdit 沿用
        # subnet_edit 这个名字，旧调用方（主窗口/测试）不用改。
        self.subnet_combo = QComboBox()
        self.subnet_combo.setEditable(True)
        self.subnet_combo.setMinimumWidth(170)
        self.subnet_combo.setToolTip("本机网卡网段（多网卡可切换）；也可直接手填")
        current_subnet = core.settings.get("last_scan_subnet") or core.local_subnet()
        for s in core.list_local_subnets():
            if s and self.subnet_combo.findText(s) < 0:
                self.subnet_combo.addItem(s)
        if current_subnet and self.subnet_combo.findText(current_subnet) < 0:
            self.subnet_combo.insertItem(0, current_subnet)
        self.subnet_combo.setCurrentText(current_subnet or "")
        self.subnet_edit = self.subnet_combo.lineEdit()
        self.subnet_edit.setPlaceholderText("如 192.168.101.0/24")
        row.addWidget(self.subnet_combo, 1)
        # M6：扫描端口来自设置里的 ftp_scan_ports 列表，这里只展示，
        # 改端口去“高级设置 → FTP 扫描端口”。
        self.scan_ports_lbl = QLabel(f"端口：{core.scan_ports_text()}")
        self.scan_ports_lbl.setObjectName("hintLabel")
        self.scan_ports_lbl.setToolTip("扫描时用的端口列表，在“高级设置 → FTP 扫描端口”里改")
        row.addWidget(self.scan_ports_lbl)
        self.scan_btn = QPushButton("🔍 扫描局域网 FTP 设备")
        self.scan_btn.clicked.connect(self._on_scan_clicked)
        row.addWidget(self.scan_btn)
        scan_layout.addLayout(row)
        self.scan_progress_lbl = QLabel("")
        self.scan_progress_lbl.setObjectName("hintLabel")
        self.scan_progress_lbl.hide()
        scan_layout.addWidget(self.scan_progress_lbl)
        self.scan_cancel_btn = QPushButton("取消扫描")
        self.scan_cancel_btn.setObjectName("smallButton")
        self.scan_cancel_btn.clicked.connect(self.scan_cancel_requested.emit)
        self.scan_cancel_btn.hide()
        scan_layout.addWidget(self.scan_cancel_btn)
        ftp_row = QHBoxLayout()
        self.ftp_add_btn = QPushButton("＋ 手动添加 FTP 设备")
        self.ftp_add_btn.clicked.connect(self.ftp_add_requested.emit)
        ftp_row.addWidget(self.ftp_add_btn)
        ftp_row.addStretch()
        scan_layout.addLayout(ftp_row)
        self.scan_bar.hide()
        root.addWidget(self.scan_bar)

        # ---- MT 管理器引导卡片（FTP 模式、设备为空时显示）----
        self.guide_card = QFrame()
        self.guide_card.setObjectName("guideCard")
        g = QVBoxLayout(self.guide_card)
        g.setContentsMargins(10, 10, 10, 10)
        g.setSpacing(6)
        g_title = QLabel("在手机上开启 FTP 服务（只需做一次）")
        g_title.setObjectName("cardTitle")
        g.addWidget(g_title)
        g_body = QLabel(MT_GUIDE_TEXT)
        g_body.setWordWrap(True)
        g_body.setObjectName("cardSub")
        g.addWidget(g_body)
        g_btns = QHBoxLayout()
        self.guide_scan_btn = QPushButton("我已开启，去扫描")
        self.guide_scan_btn.clicked.connect(self.guide_scan_requested.emit)
        g_btns.addWidget(self.guide_scan_btn)
        self.guide_copy_btn = QPushButton("复制步骤")
        self.guide_copy_btn.clicked.connect(self._copy_guide)
        g_btns.addWidget(self.guide_copy_btn)
        g_btns.addStretch()
        g.addLayout(g_btns)
        self.guide_card.hide()
        root.addWidget(self.guide_card)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索设备…（Ctrl+F）")
        self.search_edit.textChanged.connect(self._apply_filter)
        root.addWidget(self.search_edit)

        self.list = QListWidget()
        self.list.itemClicked.connect(self._on_item_clicked)
        root.addWidget(self.list, 1)

        self.empty_lbl = QLabel(EMPTY_ADB)
        self.empty_lbl.setObjectName("emptyLabel")
        self.empty_lbl.setWordWrap(True)
        root.addWidget(self.empty_lbl)

    # -- 对外接口 ------------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        self.mode = mode
        is_ftp = mode == "ftp"
        is_mixed = mode == "mixed"
        # M3 混合模式：ADB 区（刷新/WiFi）与 FTP 区（扫描条）同时可见
        self.scan_bar.setVisible(is_ftp or is_mixed)
        self.wifi_btn.setVisible(not is_ftp)
        self.refresh_btn.setVisible(not is_ftp)
        self.title_lbl.setText(
            "① FTP 设备" if is_ftp else "① 设备（混合）" if is_mixed else "① 设备")
        self._rebuild()

    def set_devices(self, devices: list) -> None:
        # S5：缓存里的已知设备置顶（标“上次扫到”），新扫到的排后面。
        # 已知集取自上次刷新前（本次新出现的这次不标，下次才标）。
        try:
            from . import v6_compat as _v6
            known = _v6.known_device_ids()
        except Exception:
            known = set()
        devices = sorted(devices,
                         key=lambda d: (getattr(d, "id", "") not in known,
                                        str(getattr(d, "id", "") or "")))
        self.devices = devices
        for d in devices:
            if d.is_selected:
                self._selected.add(d.id)
            elif d.id in self._selected and not d.is_selected:
                self._selected.discard(d.id)
        self._rebuild()
        try:
            _v6.record_known_devices(devices)
        except Exception:
            pass

    def set_ftp_devices(self, ftp_devices: list[dict]) -> None:
        self.ftp_devices = ftp_devices
        for d in ftp_devices:
            if d.get("selected"):
                self._selected.add(d["key"])
        self._rebuild()

    def set_selected_keys(self, keys: list[str]) -> None:
        """把选中集设为给定 key（预设/历史重跑用），并同步回模型。"""
        self._selected = set(keys) & {self._key_of(i) for i in self._current_items()}
        self._sync_models()
        self._rebuild()
        self.selection_changed.emit()

    def selected_adb_devices(self) -> list:
        return [d for d in self.devices if d.id in self._selected and d.status == "ONLINE"]

    def selected_ftp_devices(self) -> list[dict]:
        return [d for d in self.ftp_devices if d["key"] in self._selected]

    def selected_count(self) -> int:
        return len(self._selected & {self._key_of(d) for d in self._current_items()})

    def total_count(self) -> int:
        return len(self._current_items())

    def set_refreshing(self, refreshing: bool, done: int = 0, total: int = 0) -> None:
        self._refreshing = refreshing
        self.refresh_btn.setEnabled(not refreshing)
        self.refresh_lbl.setVisible(refreshing)
        self.refresh_cancel_btn.setVisible(refreshing)
        if refreshing:
            self.refresh_lbl.setText(f"正在刷新…（{done}/{total}）")

    def set_refresh_progress(self, done: int, total: int) -> None:
        if self._refreshing:
            self.refresh_lbl.setText(f"正在刷新…（{done}/{total}）")

    def set_scanning(self, scanning: bool) -> None:
        self._scanning = scanning
        self.scan_btn.setEnabled(not scanning)
        self.scan_btn.setText("取消扫描" if scanning else "🔍 扫描局域网 FTP 设备")
        self.subnet_combo.setEnabled(not scanning)
        self.scan_cancel_btn.setVisible(scanning)
        self.scan_progress_lbl.setVisible(scanning)

    def set_scan_ports(self, ports) -> None:
        """M6：记下本次扫描用的端口列表，并刷新扫描框的端口展示。"""
        try:
            self._scan_ports = [int(p) for p in (ports or [])]
        except (TypeError, ValueError):
            self._scan_ports = list(core.get_scan_ports())
        if not self._scan_ports:
            self._scan_ports = list(core.get_scan_ports())
        self.scan_ports_lbl.setText(
            "端口：" + ", ".join(str(p) for p in self._scan_ports))

    def set_scan_progress(self, scanned: int, total: int, found: int, elapsed: float) -> None:
        ports = ", ".join(str(p) for p in self._scan_ports)
        self.scan_progress_lbl.setText(
            f"正在扫端口：{ports} · 已扫 {scanned}/{total} · 已发现 {found} 台 · 用时 {elapsed:.0f} 秒")
        if elapsed > 30:
            self.scan_progress_lbl.setText(
                self.scan_progress_lbl.text() + "（网络较慢，仍在扫描…）")

    def set_scan_finished_text(self, text: str) -> None:
        self.scan_progress_lbl.setVisible(True)
        self.scan_progress_lbl.setText(text)

    def set_apk_total_size(self, total_bytes: int) -> None:
        """M3：主窗口随 APK 选中变化同步已选总大小；变了才重建卡片
        （空间不足标红要实时跟上已选 APK）。"""
        try:
            total_bytes = int(total_bytes or 0)
        except (TypeError, ValueError):
            total_bytes = 0
        if total_bytes != self._apk_total_size:
            self._apk_total_size = total_bytes
            self._rebuild()

    def set_device_progress(self, device_id: str, done: int, total: int) -> None:
        """P1-14 单台进度：只改该卡片的进度行，不重建列表。"""
        self._device_progress[device_id] = (done, total) if total else None
        card = self._cards.get(device_id)
        if card is not None:
            card.set_progress_text(f"该台 {done}/{total}" if total else "")

    # -- v4 M4：分组 ---------------------------------------------------------
    def _defined_groups(self) -> list[str]:
        try:
            return list(core.settings.get("device_groups") or [])
        except Exception:
            return []

    @staticmethod
    def _primary_group(device, order: list[str]) -> str:
        """设备的主分组：定义顺序里它所属的第一个分组；多分组的设备只在
        主分组下出现一次（其余分组在卡片副行以标签展示），避免同一设备
        在列表里出现多行、计数翻倍。无分组 -> ""（“未分组”）。"""
        gs = list(getattr(device, "groups", None) or [])
        for g in order:
            if g in gs:
                return g
        return gs[0] if gs else ""

    def _group_sections(self) -> list[tuple[str, list]]:
        """ADB 设备按主分组分段：定义顺序在先，未定义的分组按首次出现顺序
        补在后面，“未分组”最后。返回 [(分组名, [设备...]), ...]。"""
        order = self._defined_groups()
        sections: dict[str, list] = {}
        for d in self.devices:
            g = self._primary_group(d, order)
            if g and g not in order:
                order.append(g)
            sections.setdefault(g, []).append(d)
        out = [(g, sections[g]) for g in order if g in sections]
        if "" in sections:
            out.append(("", sections[""]))
        return out

    def set_group_collapsed(self, name: str, collapsed: bool) -> None:
        if collapsed:
            self._collapsed.add(name)
        else:
            self._collapsed.discard(name)
        self._rebuild()

    def is_group_collapsed(self, name: str) -> bool:
        return name in self._collapsed

    def select_group(self, name: str, select: bool) -> None:
        """P1-12：按组全选/全不选按 name in d.groups 判定（多分组设备的
        次分组也能选中它），不只比主分组；折叠起来的组也能选，因为选中
        存在 _selected 集合里，不依赖卡片是否显示。"""
        for d in self.devices:
            if name in (getattr(d, "groups", None) or []):
                if select:
                    self._selected.add(d.id)
                else:
                    self._selected.discard(d.id)
        self._sync_models()
        self._rebuild()
        self.selection_changed.emit()

    def _on_group_toggle(self, name: str) -> None:
        self.set_group_collapsed(name, name not in self._collapsed)

    def _on_group_select(self, name: str, select: bool) -> None:
        self.select_group(name, select)

    # -- 内部 ----------------------------------------------------------------
    def _current_items(self) -> list:
        if self.mode == "ftp":
            return self.ftp_devices
        if self.mode == "mixed":
            return list(self.devices) + list(self.ftp_devices)
        return self.devices

    @staticmethod
    def _key_of(item) -> str:
        return item["key"] if isinstance(item, dict) else item.id

    def _on_scan_clicked(self) -> None:
        if self._scanning:
            self.scan_cancel_requested.emit()
            return
        subnet = self.subnet_edit.text().strip()
        # M6：扫描端口用设置里的 ftp_scan_ports 列表（默认 2121, 21），
        # 不再只扫扫描框里的单个端口。
        ports = core.get_scan_ports()
        self.set_scan_ports(ports)
        self.scan_requested.emit(subnet, ports)

    def _copy_guide(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(MT_GUIDE_TEXT)

    def _set_all(self, value: bool | None) -> None:
        items = self._current_items()
        if value is None:  # 反选
            for it in items:
                k = self._key_of(it)
                if k in self._selected:
                    self._selected.discard(k)
                else:
                    self._selected.add(k)
        elif value:
            self._selected.update(self._key_of(it) for it in items)
        else:
            self._selected.clear()
        self._sync_models()
        self._rebuild()
        self.selection_changed.emit()

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        widget = self.list.itemWidget(item)
        if widget is None:
            return
        if isinstance(widget, _GroupHeader):
            # v4 M4：点分组头行 -> 折叠/展开该分组（分组头不是设备卡片，没有 key；
            # 空格键同样走这里，行为一致）。绝不能按卡片取 .key，否则抛 AttributeError。
            self._on_group_toggle(widget.name)
            return
        if not isinstance(widget, _Card):
            return
        key = widget.key
        if key in self._selected:
            self._selected.discard(key)
        else:
            self._selected.add(key)
        widget.checkbox.setChecked(key in self._selected)
        self._sync_models()
        self._update_count()
        self.selection_changed.emit()

    def _on_checkbox(self, key: str, checked: bool) -> None:
        if checked:
            self._selected.add(key)
        else:
            self._selected.discard(key)
        self._sync_models()
        self._update_count()
        self.selection_changed.emit()

    def _sync_models(self) -> None:
        for d in self.devices:
            d.is_selected = d.id in self._selected
        for d in self.ftp_devices:
            d["selected"] = d["key"] in self._selected

    def _apply_filter(self) -> None:
        self._rebuild()

    def _update_count(self) -> None:
        keys = {self._key_of(i) for i in self._current_items()}
        sel = len(self._selected & keys)
        self.count_lbl.setText(f"已选 {sel} / 共 {len(keys)} 台")

    def _add_item_card(self, item, query: str) -> bool:
        """给一个设备加一行卡片（搜索不命中返回 False，不加行）。"""
        if self.mode == "ftp" or isinstance(item, dict):
            card = self._ftp_card(item)
            hay = f"{item.get('nickname','')} {item['host']} {item.get('banner','')}".lower()
        else:
            card = self._adb_card(item)
            hay = (f"{core.device_display_name(item)} {item.model} {item.id} "
                   f"{item.wifi_ip} {' '.join(getattr(item, 'groups', None) or [])}").lower()
        if query and query not in hay:
            return False
        li = QListWidgetItem(self.list)
        li.setData(Qt.UserRole, self._key_of(item))
        li.setSizeHint(card.sizeHint())
        self.list.addItem(li)
        self.list.setItemWidget(li, card)
        self._cards[self._key_of(item)] = card
        card.checkbox.stateChanged.connect(
            lambda _s, k=self._key_of(item): self._on_checkbox(k, _s == 2))
        card.rename_requested.connect(
            lambda k: self.rename_device.emit(k, self._name_of(k)))
        card.groups_requested.connect(
            lambda k: self.assign_groups_requested.emit(
                k, list(self._groups_of(k))))
        # P0-3：卡片“断开”按钮转发给主窗口（DeviceManager.disconnect）
        card.disconnect_requested.connect(self.disconnect_requested.emit)
        return True

    def _groups_of(self, key: str) -> list[str]:
        for d in self.devices:
            if d.id == key:
                return list(getattr(d, "groups", None) or [])
        return []

    def _rebuild(self) -> None:
        scroll = self.list.verticalScrollBar().value()
        query = self.search_edit.text().strip().lower()
        self.list.clear()
        self._cards = {}
        visible = 0
        if self.mode == "ftp":
            # FTP 设备无分组：保持原来的平铺列表
            for item in self.ftp_devices:
                if self._add_item_card(item, query):
                    visible += 1
        else:
            # v4 M4：ADB 设备按分组折叠显示；搜索时忽略折叠（只看命中行），
            # 分组头只在该组有可见设备时出现。折叠只藏卡片，不动 _selected。
            for name, members in self._group_sections():
                group_visible = [d for d in members
                                 if not query or query in
                                 (f"{core.device_display_name(d)} {d.model} {d.id} "
                                  f"{d.wifi_ip} {' '.join(getattr(d, 'groups', None) or [])}").lower()]
                if not group_visible:
                    continue
                collapsed = name in self._collapsed and not query
                selected_n = sum(1 for d in members if d.id in self._selected)
                header = _GroupHeader(name, len(members), selected_n, collapsed)
                header.toggle_requested.connect(self._on_group_toggle)
                header.select_requested.connect(self._on_group_select)
                li = QListWidgetItem(self.list)
                li.setSizeHint(header.sizeHint())
                self.list.addItem(li)
                self.list.setItemWidget(li, header)
                if collapsed:
                    continue
                for d in group_visible:
                    if self._add_item_card(d, query):
                        visible += 1
            if self.mode == "mixed":
                # 混合模式：FTP 设备平铺在分组区之后
                for item in self.ftp_devices:
                    if self._add_item_card(item, query):
                        visible += 1
        self.empty_lbl.setVisible(visible == 0)
        if visible == 0:
            self.empty_lbl.setText(EMPTY_FTP if self.mode == "ftp" else EMPTY_ADB)
        self.guide_card.setVisible(self.mode == "ftp" and visible == 0)
        self._update_count()
        self.list.verticalScrollBar().setValue(scroll)

    def _name_of(self, key: str) -> str:
        for d in self.devices:
            if d.id == key:
                return core.device_display_name(d)
        for d in self.ftp_devices:
            if d["key"] == key:
                return d.get("nickname", "") or key
        return key

    def _extras_html(self, d) -> str:
        """M3：设备卡片电量/剩余空间行，如“🔋 82% · 剩余 12.3 GB”。

        - 电量 <15% 黄字、<5% 红字；查不到电量不显示该段；
        - 剩余空间装不下已选 APK 总大小时红字；查不到空间不显示该段。
        返回富文本（空字符串表示两项都查不到，不占行）。"""
        bits: list[str] = []
        battery = getattr(d, "battery_level", None)
        if battery is not None:
            try:
                b = int(battery)
            except (TypeError, ValueError):
                b = None
            if b is not None:
                if b < 5:
                    bits.append(f"<span style='color:#D1242F'>🔋 {b}%</span>")
                elif b < 15:
                    bits.append(f"<span style='color:#B45309'>🔋 {b}%</span>")
                else:
                    bits.append(f"🔋 {b}%")
        free = getattr(d, "free_space_bytes", None)
        if free is not None:
            try:
                free_n = int(free)
            except (TypeError, ValueError):
                free_n = None
            if free_n is not None:
                text = f"剩余 {core.format_size(free_n)}"
                if self._apk_total_size > 0 and free_n < self._apk_total_size:
                    bits.append(f"<span style='color:#D1242F'>{text}</span>")
                else:
                    bits.append(text)
        return " · ".join(bits)

    def _adb_card(self, d) -> _Card:
        title = core.device_display_name(d) or "未知设备"
        serial = core.short_serial(d.id) if ":" not in d.id else d.id
        sub = (f"Android {d.android_version or '?'} · API {d.sdk_level or '?'} · "
               f"{serial}" + (f" · WiFi {d.wifi_ip}" if d.wifi_ip else ""))
        # v4 M4：卡片副行展示该设备的全部分组（多分组的设备只在主分组下
        # 出现一次，其余分组以标签形式出现在这里）。
        groups = list(getattr(d, "groups", None) or [])
        if groups:
            sub += " · 分组：" + "、".join(groups)
        # S5：缓存里的已知设备标“上次扫到”（set_devices 已把已知设备置顶）。
        try:
            from . import v6_compat as _v6
            if d.id in _v6.known_device_ids():
                sub += " · 上次扫到"
            # S4：总掉线的设备标“连接不稳定”（is_unstable：最近 10 次里掉线 ≥4 次）。
            unstable = _v6.is_unstable(d.id)
            events = _v6.recent_events(d.id, limit=10)
        except Exception:
            unstable, events = False, []
        if unstable:
            sub += " · 连接不稳定"
        prog = ""
        p = self._device_progress.get(d.id)
        if p:
            prog = f"该台 {p[0]}/{p[1]}"
        status = d.status
        card = _Card(d.id, title, sub, status,
                     "WiFi" if d.connection_type == "WIFI" else "USB",
                     d.id in self._selected, prog,
                     is_wifi=d.connection_type == "WIFI", show_groups=True,
                     extras_html=self._extras_html(d))
        # S4：卡片悬停看最近 10 次上下线（设备卡片悬停/详情）。
        if events:
            def _event_line(e):
                # 核心格式 {"event": "online"/"offline", "at": epoch 秒}；
                # 兼容旧格式 {"online": bool, "at": str}。
                if "event" in e:
                    online = e.get("event") == "online"
                else:
                    online = bool(e.get("online"))
                at = e.get("at", "")
                if isinstance(at, (int, float)) and at:
                    at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))
                return ("上线 " if online else "掉线 ") + str(at)
            lines = [_event_line(e) for e in events]
            tip = "最近上下线：\n" + "\n".join(lines)
            if unstable:
                tip += "\n连接不稳定：最近 10 次里掉线 4 次以上，重连会更保守。"
            card.setToolTip(tip)
        return card

    def _ftp_card(self, d: dict) -> _Card:
        title = d.get("nickname") or "未识别设备"
        matched = d.get("matched_name")
        sub = f"{d['host']}:{d['port']}"
        # M7：合并后的行两个 IP 都可见（ips 来自 merge_scan_results）。
        ips = [str(x) for x in (d.get("ips") or []) if str(x)]
        if len(ips) > 1:
            sub += " · IP：" + "、".join(ips)
        # P1-14：只在核心真的给了 rtt_ms 时才显示响应时间，否则去掉该字段
        if d.get("rtt_ms") is not None:
            sub += f" · 响应 {d['rtt_ms']}ms"
        if matched:
            sub += f" · ↔ 与 ADB 设备‘{matched}’是同一台"
        elif d.get("last_seen_note"):
            sub += f" · {d['last_seen_note']}"
        if d.get("auth_required"):
            sub += " · 需要账号密码"
        return _Card(d["key"], title, sub, "ONLINE", "FTP",
                     d["key"] in self._selected)
