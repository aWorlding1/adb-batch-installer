"""弹窗：WiFi 连接/配对/mDNS（三合一）、高级设置、FTP 手动添加、FTP 首次提示。

- WiFi 弹窗（UX §4.2）：手动 IP:端口 + 配对（地址+6 位码）+ 局域网发现列表，
  点一行填入对应输入框；原版“双击填入”改为明按钮。
- 设置弹窗：默认值单一来源 core_adapter.settings / DEFAULTS；危险项写清后果。
- FTP 密码默认不保存（UX §5.4 / 架构 §8.5）。
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..apk.details import detail_rows
from . import core_adapter as core


class WifiDialog(QDialog):
    """WiFi 连接 / 配对 / 局域网发现，三段合一。"""

    connect_requested = Signal(str)        # ip:port
    pair_requested = Signal(str, str)      # pair_host, code

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("连接 WiFi 设备")
        self.setMinimumWidth(520)
        root = QVBoxLayout(self)

        # ① 手动连接
        g1 = QGroupBox("① 手动输入 IP:端口")
        f1 = QFormLayout(g1)
        self.addr_edit = QLineEdit()
        self.addr_edit.setPlaceholderText("IP:端口（如 192.168.1.10:5555，没写端口自动补 :5555）")
        self.addr_edit.textChanged.connect(self._validate_addr)
        self.addr_hint = QLabel("")
        self.addr_hint.setObjectName("hintLabel")
        f1.addRow("连接地址", self.addr_edit)
        f1.addRow("", self.addr_hint)
        connect_btn = QPushButton("连接")
        connect_btn.clicked.connect(self._on_connect)
        f1.addRow("", connect_btn)
        root.addWidget(g1)

        # ② 配对
        g2 = QGroupBox("② 无线配对（首次连接某台手机时用一次）")
        f2 = QFormLayout(g2)
        self.pair_host_edit = QLineEdit()
        self.pair_host_edit.setPlaceholderText("IP:配对端口（如 192.168.1.10:37123）")
        self.pair_code_edit = QLineEdit()
        self.pair_code_edit.setPlaceholderText("6 位数字配对码")
        self.pair_code_edit.setMaxLength(6)
        self.pair_code_edit.setInputMask("999999")
        f2.addRow("配对地址", self.pair_host_edit)
        f2.addRow("配对码", self.pair_code_edit)
        self.pair_status = QLabel("配对成功后会自动尝试连接，连接地址会填到上面。")
        self.pair_status.setObjectName("hintLabel")
        self.pair_status.setWordWrap(True)
        f2.addRow("", self.pair_status)
        pair_btn = QPushButton("开始配对")
        pair_btn.clicked.connect(self._on_pair)
        f2.addRow("", pair_btn)
        root.addWidget(g2)

        # ③ 局域网发现
        g3 = QGroupBox("③ 局域网发现（adb mDNS）")
        v3 = QVBoxLayout(g3)
        scan_row = QHBoxLayout()
        self.mdns_btn = QPushButton("扫描局域网设备")
        self.mdns_btn.clicked.connect(self._on_scan_mdns)
        scan_row.addWidget(self.mdns_btn)
        scan_row.addStretch()
        v3.addLayout(scan_row)
        self.mdns_list = QListWidget()
        self.mdns_list.itemClicked.connect(self._on_mdns_clicked)
        self.mdns_list.setMinimumHeight(90)
        v3.addWidget(self.mdns_list)
        self.mdns_hint = QLabel("点一行：配对服务填入配对地址，连接服务填入连接地址。")
        self.mdns_hint.setObjectName("hintLabel")
        v3.addWidget(self.mdns_hint)
        root.addWidget(g3)

        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.reject)
        root.addWidget(close_btn)
        self._mdns_worker = None
        self._mdns_thread = None
        self._pair_worker = None
        self._pair_thread = None

    # -- 校验 ---------------------------------------------------------------
    def _validate_addr(self) -> None:
        text = self.addr_edit.text().strip()
        if not text:
            self.addr_hint.setText("")
            self.addr_edit.setProperty("error", "false")
            return
        ok = core.validate_ip_port(text) is not None
        self.addr_edit.setProperty("error", "false" if ok else "true")
        self.addr_edit.style().unpolish(self.addr_edit)
        self.addr_edit.style().polish(self.addr_edit)
        self.addr_hint.setText("" if ok else "格式应为 IP:端口，如 192.168.1.10:5555")

    def _on_connect(self) -> None:
        parsed = core.validate_ip_port(self.addr_edit.text())
        if parsed is None:
            self._validate_addr()
            return
        self.connect_requested.emit(f"{parsed[0]}:{parsed[1]}")

    def _on_pair(self) -> None:
        host = self.pair_host_edit.text().strip()
        code = self.pair_code_edit.text().strip()
        if not host:
            self.pair_status.setText("请先填配对地址（在手机“无线调试”页面或下面扫描结果里找）。")
            return
        if len(code) != 6 or not code.isdigit():
            self.pair_status.setText("请输入手机上显示的 6 位数字配对码。")
            return
        self.pair_status.setText("配对中…")
        self.pair_requested.emit(host, code)

    def set_pair_status(self, text: str) -> None:
        self.pair_status.setText(text)

    # -- mDNS ----------------------------------------------------------------
    def _on_scan_mdns(self) -> None:
        from .workers import MdnsWorker, run_in_thread
        self.mdns_btn.setEnabled(False)
        self.mdns_btn.setText("扫描中…")
        self.mdns_list.clear()
        worker = MdnsWorker()
        worker.found.connect(self._on_mdns_found)
        worker.finished.connect(self._on_mdns_finished)
        self._mdns_worker = worker
        self._mdns_thread = run_in_thread(worker)

    def _on_mdns_found(self, devices: list) -> None:
        self.mdns_list.clear()
        if not devices:
            self.mdns_list.addItem("没有发现设备：请确认手机无线调试已开启、与电脑在同一 WiFi。")
            return
        for d in devices:
            if d.get("pair"):
                item = QListWidgetItem(f"[配对] {d.get('name') or d['ip']}  {d['pair']}")
                item.setData(Qt.UserRole, ("pair", d["pair"]))
                self.mdns_list.addItem(item)
            if d.get("connect"):
                item = QListWidgetItem(f"[连接] {d.get('name') or d['ip']}  {d['connect']}")
                item.setData(Qt.UserRole, ("connect", d["connect"]))
                self.mdns_list.addItem(item)

    def _on_mdns_finished(self) -> None:
        self.mdns_btn.setEnabled(True)
        self.mdns_btn.setText("扫描局域网设备")
        self._mdns_thread = None

    def _on_mdns_clicked(self, item: QListWidgetItem) -> None:
        data = item.data(Qt.UserRole)
        if not data:
            return
        kind, addr = data
        if kind == "pair":
            self.pair_host_edit.setText(addr)
            self.pair_code_edit.setFocus()
        else:
            self.addr_edit.setText(addr)
            self._validate_addr()


class SettingsDialog(QDialog):
    """高级设置：人话标签 + 后果说明；默认值只从 core_adapter.DEFAULTS 读。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("高级设置")
        self.setMinimumWidth(480)
        root = QVBoxLayout(self)
        s = core.settings

        g = QGroupBox("安装选项")
        f = QFormLayout(g)
        self.replace_cb = QCheckBox("覆盖安装（已装同包名时直接覆盖，不丢数据）")
        self.replace_cb.setChecked(bool(s.get("install_replace")))
        f.addRow(self.replace_cb)
        self.grant_cb = QCheckBox("安装时授予全部权限")
        self.grant_cb.setChecked(bool(s.get("grant_permissions")))
        f.addRow(self.grant_cb)
        self.downgrade_cb = QCheckBox("允许降级（可能丢失应用数据）")
        self.downgrade_cb.setChecked(bool(s.get("allow_downgrade")))
        f.addRow(self.downgrade_cb)
        self.test_cb = QCheckBox("允许安装测试包（仅测试包）")
        self.test_cb.setChecked(bool(s.get("allow_test_packages")))
        f.addRow(self.test_cb)
        self.launch_cb = QCheckBox("安装后启动应用（多台设备会同时打开应用）")
        self.launch_cb.setChecked(bool(s.get("launch_after_install")))
        f.addRow(self.launch_cb)
        root.addWidget(g)

        g2 = QGroupBox("并发")
        f2 = QFormLayout(g2)
        self.usb_spin = QSpinBox()
        self.usb_spin.setRange(1, 16)
        self.usb_spin.setValue(int(s.get("usb_concurrency", 4)))
        f2.addRow("USB 并发（每台设备同时装几个包）", self.usb_spin)
        self.wifi_spin = QSpinBox()
        self.wifi_spin.setRange(1, 8)
        self.wifi_spin.setValue(int(s.get("wifi_concurrency", 2)))
        f2.addRow("WiFi 并发（每台设备同时装几个包）", self.wifi_spin)
        self.ftp_spin = QSpinBox()
        self.ftp_spin.setRange(1, 4)
        self.ftp_spin.setValue(int(s.get("ftp_concurrency", 3)))
        f2.addRow("FTP 并行数（同时向几台设备传包，建议 ≤3）", self.ftp_spin)
        # P1-8：global_concurrency 进设置弹窗（核心 Settings 有字段，Qt 不再写死 8）
        self.global_spin = QSpinBox()
        self.global_spin.setRange(1, 16)
        self.global_spin.setValue(int(s.get("global_concurrency", 8)))
        f2.addRow("全局并发（所有设备加起来同时跑几个任务）", self.global_spin)
        root.addWidget(g2)

        g3 = QGroupBox("ADB / FTP")
        f3 = QFormLayout(g3)
        self.adb_edit = QLineEdit(s.get("adb_path") or "")
        self.adb_edit.setPlaceholderText("自动查找（留空）")
        browse = QPushButton("选择 adb…")
        browse.clicked.connect(self._browse_adb)
        row = QHBoxLayout()
        row.addWidget(self.adb_edit, 1)
        row.addWidget(browse)
        f3.addRow("ADB 路径", row)
        self.ftp_port_spin = QSpinBox()
        self.ftp_port_spin.setRange(1, 65535)
        self.ftp_port_spin.setValue(int(s.get("ftp_port", 2121)))
        f3.addRow("FTP 默认端口", self.ftp_port_spin)
        self.ftp_dir_edit = QLineEdit(s.get("ftp_remote_dir") or "")
        self.ftp_dir_edit.setPlaceholderText("留空为服务器根目录，如 /Download")
        f3.addRow("FTP 远程目录", self.ftp_dir_edit)
        # P2-12：FTP 限速（MB/s，0=不限），保存后经 core_adapter.make_ftp_engine
        # 传给 FtpPushEngine（speed_limit_mbps）。
        self.ftp_speed_spin = QSpinBox()
        self.ftp_speed_spin.setRange(0, 1000)
        self.ftp_speed_spin.setSuffix(" MB/s（0=不限）")
        try:
            self.ftp_speed_spin.setValue(int(float(s.get("ftp_speed_limit_mbps", 0) or 0)))
        except (TypeError, ValueError):
            self.ftp_speed_spin.setValue(0)
        f3.addRow("FTP 限速（每设备）", self.ftp_speed_spin)
        root.addWidget(g3)

        # v4 M4：设备分组管理入口（选了“设置弹窗”，而非设备区右键菜单）。
        # 改名时设备映射同步改名；删除分组只脱组，不删设备。
        g4 = QGroupBox("设备分组（一台设备可进多个组；分组内设备增减后，"
                       "按分组的预设复跑不用改）")
        v4 = QVBoxLayout(g4)
        self.group_list = QListWidget()
        self.group_list.setMinimumHeight(80)
        v4.addWidget(self.group_list)
        self._refresh_group_list()
        add_row = QHBoxLayout()
        self.group_new_edit = QLineEdit()
        self.group_new_edit.setPlaceholderText("新分组名，如“柜台组”")
        add_row.addWidget(self.group_new_edit, 1)
        add_btn = QPushButton("新增分组")
        add_btn.clicked.connect(self._add_group)
        add_row.addWidget(add_btn)
        v4.addLayout(add_row)
        mgmt_row = QHBoxLayout()
        rename_btn = QPushButton("改名（设备映射同步改名）")
        rename_btn.clicked.connect(self._rename_group)
        mgmt_row.addWidget(rename_btn)
        delete_btn = QPushButton("删除分组（设备只脱组，不删除）")
        delete_btn.clicked.connect(self._delete_group)
        mgmt_row.addWidget(delete_btn)
        mgmt_row.addStretch()
        v4.addLayout(mgmt_row)
        root.addWidget(g4)

        # v4 M9/M10：外观与设备（跟随系统主题 + USB 插拔自动刷新）。
        g5 = QGroupBox("外观与设备")
        f5 = QFormLayout(g5)
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("跟随系统", "follow_system")
        self.theme_combo.addItem("浅色", "light")
        self.theme_combo.addItem("深色", "dark")
        cur_mode = str(s.get("theme_mode", "light") or "light").strip().lower()
        idx = self.theme_combo.findData(cur_mode)
        self.theme_combo.setCurrentIndex(idx if idx >= 0 else 1)
        f5.addRow("主题", self.theme_combo)
        self.track_cb = QCheckBox("USB 插拔自动刷新（插上线就自动刷新设备列表；默认关闭）")
        self.track_cb.setChecked(bool(s.get("track_devices_enabled", False)))
        f5.addRow(self.track_cb)
        root.addWidget(g5)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _browse_adb(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb", "", "adb 可执行文件 (adb adb.exe);;所有文件 (*)")
        if path:
            self.adb_edit.setText(path)

    # -- v4 M4：分组管理（即时生效并保存，不等点“确定”）-------------------
    def _refresh_group_list(self) -> None:
        self.group_list.clear()
        for g in core.list_device_groups():
            self.group_list.addItem(g)

    def _selected_group(self) -> str:
        item = self.group_list.currentItem()
        return item.text() if item is not None else ""

    def _add_group(self) -> None:
        name = self.group_new_edit.text().strip()
        if not name:
            return
        if not core.add_device_group(name):
            QMessageBox.information(self, "新增分组", f"分组“{name}”已存在。")
            return
        self.group_new_edit.clear()
        self._refresh_group_list()

    def _rename_group(self) -> None:
        old = self._selected_group()
        if not old:
            QMessageBox.information(self, "改名", "请先在列表里选一个分组。")
            return
        new, ok = QInputDialog.getText(self, "分组改名", f"把“{old}”改成：",
                                       text=old)
        if not ok or not new.strip():
            return
        if not core.rename_device_group(old, new.strip()):
            QMessageBox.information(
                self, "改名", f"改名失败：新名为空或已被“{new.strip()}”占用。")
            return
        self._refresh_group_list()

    def _delete_group(self) -> None:
        name = self._selected_group()
        if not name:
            QMessageBox.information(self, "删除分组", "请先在列表里选一个分组。")
            return
        if QMessageBox.question(
                self, "删除分组",
                f"删除分组“{name}”吗？组内设备只脱组，不会被删除。",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        core.delete_device_group(name)
        self._refresh_group_list()

    def _save_and_accept(self) -> None:
        core.settings.update(
            install_replace=self.replace_cb.isChecked(),
            grant_permissions=self.grant_cb.isChecked(),
            allow_downgrade=self.downgrade_cb.isChecked(),
            allow_test_packages=self.test_cb.isChecked(),
            launch_after_install=self.launch_cb.isChecked(),
            usb_concurrency=self.usb_spin.value(),
            wifi_concurrency=self.wifi_spin.value(),
            ftp_concurrency=self.ftp_spin.value(),
            global_concurrency=self.global_spin.value(),
            adb_path=self.adb_edit.text().strip() or None,
            ftp_port=self.ftp_port_spin.value(),
            ftp_remote_dir=self.ftp_dir_edit.text().strip(),
            ftp_speed_limit_mbps=float(self.ftp_speed_spin.value()),
            theme_mode=self.theme_combo.currentData(),
            track_devices_enabled=self.track_cb.isChecked(),
        )
        core.settings.save()
        self.accept()


class FtpDeviceDialog(QDialog):
    """手动添加 FTP 设备 + 测试连接（UX §5.4）。密码默认不保存。"""

    accepted_endpoint = Signal(dict)

    def __init__(self, parent=None, preset: dict | None = None,
                 apk_names: list | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("手动添加 FTP 设备")
        self.setMinimumWidth(440)
        # S2：本次要传的 APK 文件名（浏览远程目录时提示同名覆盖）
        self._apk_names = list(apk_names or [])
        preset = preset or {}
        root = QVBoxLayout(self)
        f = QFormLayout()
        self.host_edit = QLineEdit(preset.get("host", ""))
        self.host_edit.setPlaceholderText("如 192.168.101.23")
        f.addRow("IP 地址", self.host_edit)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(preset.get("port", core.settings.get("ftp_port", 2121))))
        f.addRow("端口", self.port_spin)
        self.user_edit = QLineEdit(preset.get("username", "anonymous"))
        f.addRow("用户名", self.user_edit)
        self.pass_edit = QLineEdit(preset.get("password", ""))
        self.pass_edit.setEchoMode(QLineEdit.Password)
        f.addRow("密码", self.pass_edit)
        self.remember_cb = QCheckBox("记住密码（密码将以明文保存在本机设置文件中，仅本机可用）")
        self.remember_cb.setChecked(False)
        f.addRow("", self.remember_cb)
        self.dir_edit = QLineEdit(preset.get("remote_dir", core.settings.get("ftp_remote_dir", "")))
        self.dir_edit.setPlaceholderText("留空为服务器根目录")
        # S2：传包前“浏览”远程目录（核心 list_remote_dir），选文件夹当目标
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._on_browse_remote)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse_btn)
        f.addRow("远程目录", dir_row)
        self.nick_edit = QLineEdit(preset.get("nickname", ""))
        self.nick_edit.setPlaceholderText("如“柜台 1 号”，可不填")
        f.addRow("备注名", self.nick_edit)
        root.addLayout(f)
        self.test_lbl = QLabel("")
        self.test_lbl.setObjectName("hintLabel")
        self.test_lbl.setWordWrap(True)
        root.addWidget(self.test_lbl)
        row = QHBoxLayout()
        self.test_btn = QPushButton("测试连接")
        self.test_btn.clicked.connect(self._on_test)
        row.addWidget(self.test_btn)
        row.addStretch()
        root.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._test_worker = None
        self._test_thread = None

    def _endpoint(self) -> dict:
        host = self.host_edit.text().strip()
        return {
            "key": f"{host}:{self.port_spin.value()}",
            "host": host,
            "port": self.port_spin.value(),
            "username": self.user_edit.text().strip() or "anonymous",
            "password": self.pass_edit.text() if self.remember_cb.isChecked() else "",
            "remote_dir": self.dir_edit.text().strip(),
            "nickname": self.nick_edit.text().strip(),
            "remark": self.nick_edit.text().strip(),
            "auth_required": bool(self.pass_edit.text()),
            "selected": True,
            "banner": "",
        }

    def _on_test(self) -> None:
        from .workers import FtpTestWorker, run_in_thread
        ep = self._endpoint()
        if not ep["host"]:
            self.test_lbl.setText("请先填 IP 地址。")
            return
        self.test_btn.setEnabled(False)
        self.test_lbl.setText("测试连接中…")
        worker = FtpTestWorker(ep["host"], ep["port"], ep["username"],
                               self.pass_edit.text(), ep["remote_dir"])
        worker.done.connect(self._on_test_done)
        worker.finished.connect(lambda: self.test_btn.setEnabled(True))
        self._test_worker = worker
        self._test_thread = run_in_thread(worker)

    def _on_test_done(self, ok: bool, msg: str) -> None:
        self.test_lbl.setText(("✓ " if ok else "✗ ") + msg)

    def _on_browse_remote(self) -> None:
        """S2：浏览设备 FTP 远程目录，选中的文件夹填回“远程目录”。"""
        ep = self._endpoint()
        if not ep["host"]:
            self.test_lbl.setText("请先填 IP 地址。")
            return
        dlg = FtpBrowseDialog(self, endpoint=ep,
                              apk_names=self._apk_names,
                              start_dir=self.dir_edit.text().strip())
        if dlg.exec():
            self.dir_edit.setText(dlg.chosen_dir)

    def _on_ok(self) -> None:
        ep = self._endpoint()
        if not ep["host"] or not core.validate_ip_port(ep["host"]):
            self.test_lbl.setText("IP 格式不对，如 192.168.101.23。")
            return
        self.accepted_endpoint.emit(ep)
        self.accept()


class FtpBrowseDialog(QDialog):
    """S2：FTP 远程目录浏览。调核心 FtpConnection.list_remote_dir（MLSD ->
    NLST 回落）列出设备 FTP 目录，双击文件夹进入，选中的文件夹当传包目标；
    目标目录里已有同名 APK 时提示覆盖；LIST 解析失败时不卡住，
    报错后仍可在输入框里手动填写目录后点“确定”。

    chosen_dir：用户确认的目标目录（"" 表示服务器根目录）。
    """

    def __init__(self, parent=None, endpoint: dict | None = None,
                 apk_names: list | None = None, start_dir: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("浏览远程目录")
        self.setMinimumWidth(520)
        self.endpoint = endpoint or {}
        self.apk_names = list(apk_names or [])
        self.chosen_dir = start_dir or (self.endpoint.get("remote_dir") or "")
        self._entries: list[dict] = []
        self._worker = None
        self._thread = None
        root = QVBoxLayout(self)
        root.addWidget(QLabel(
            f"设备 {self.endpoint.get('host', '')}:{self.endpoint.get('port', '')} "
            "的 FTP 目录（双击文件夹进入）："))
        self.path_edit = QLineEdit(self.chosen_dir)
        self.path_edit.setPlaceholderText("/（服务器根目录）")
        self.path_edit.returnPressed.connect(self._on_path_entered)
        root.addWidget(self.path_edit)
        self.list_widget = QListWidget()
        self.list_widget.setMinimumHeight(220)
        self.list_widget.itemDoubleClicked.connect(self._on_item_double_clicked)
        root.addWidget(self.list_widget)
        up_row = QHBoxLayout()
        self.up_btn = QPushButton("上一级")
        self.up_btn.clicked.connect(self._on_up)
        up_row.addWidget(self.up_btn)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(lambda: self._load(self.path_edit.text().strip()))
        up_row.addWidget(self.refresh_btn)
        up_row.addStretch()
        root.addLayout(up_row)
        self.status_lbl = QLabel("正在列出目录…")
        self.status_lbl.setObjectName("hintLabel")
        self.status_lbl.setWordWrap(True)
        root.addWidget(self.status_lbl)
        self.overwrite_lbl = QLabel("")
        self.overwrite_lbl.setWordWrap(True)
        root.addWidget(self.overwrite_lbl)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("选择此目录")
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._load(self.chosen_dir)

    # -- 内部 ----------------------------------------------------------------
    def _load(self, remote_dir: str) -> None:
        from .workers import FtpListWorker, run_in_thread
        self.status_lbl.setText("正在列出目录…")
        self.overwrite_lbl.setText("")
        self.list_widget.clear()
        self._worker = FtpListWorker(self.endpoint, remote_dir)
        self._worker.done.connect(self._on_listed)
        self._worker.failed.connect(self._on_list_failed)
        self._thread = run_in_thread(self._worker)

    def _on_listed(self, entries: list, remote_dir: str) -> None:
        self._entries = entries
        self.path_edit.setText(remote_dir)
        self.list_widget.clear()
        dirs = [e for e in entries if e.get("is_dir")]
        files = [e for e in entries if not e.get("is_dir")]
        for e in dirs + files:
            prefix = "[目录] " if e.get("is_dir") else ""
            item = QListWidgetItem(f"{prefix}{e.get('name', '')}")
            item.setData(Qt.UserRole, e)
            self.list_widget.addItem(item)
        if not entries:
            self.status_lbl.setText("该目录是空的。")
        else:
            self.status_lbl.setText(f"共 {len(entries)} 项。")
        # 同名 APK 提示覆盖
        names = {str(e.get("name", "")) for e in files}
        clash = [n for n in self.apk_names if n in names]
        if clash:
            self.overwrite_lbl.setText(
                "⚠ 该目录里已有同名 APK：" + "、".join(clash) + "，传包会覆盖它。")
            self.overwrite_lbl.setStyleSheet("color: #B45309;")
        else:
            self.overwrite_lbl.setText("")

    def _on_list_failed(self, msg: str) -> None:
        # LIST 解析失败回落手填：报错、不卡住，输入框仍可手动填目录后点确定
        self.status_lbl.setText(f"列不出远程目录：{msg}\n请在上方输入框手动填写目录后点“选择此目录”。")
        self.list_widget.clear()

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        e = item.data(Qt.UserRole) or {}
        if not e.get("is_dir"):
            return
        cur = self.path_edit.text().strip().strip("/")
        nxt = f"{cur}/{e['name']}" if cur else str(e["name"])
        self.path_edit.setText(f"/{nxt}")
        self._load(f"/{nxt}")

    def _on_up(self) -> None:
        cur = self.path_edit.text().strip().strip("/")
        if not cur:
            return
        parent = cur.rsplit("/", 1)[0]
        nxt = f"/{parent}" if parent else ""
        self.path_edit.setText(nxt)
        self._load(nxt)

    def _on_path_entered(self) -> None:
        self._load(self.path_edit.text().strip())

    def _on_ok(self) -> None:
        self.chosen_dir = self.path_edit.text().strip()
        self.accept()


class FtpFirstUseDialog(QDialog):
    """首次切 FTP：明文传输提示（架构 §8.5），可勾“不再提示”。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("FTP 模式提示")
        root = QVBoxLayout(self)
        lbl = QLabel(
            "FTP 是明文传输，仅限家庭 / 公司局域网使用；\n"
            "不要在公共 WiFi 上用，不要把 FTP 端口映射到外网；\n"
            "账号密码以明文传输，密码默认不保存在本机。")
        lbl.setWordWrap(True)
        root.addWidget(lbl)
        self.dont_show_cb = QCheckBox("不再提示")
        root.addWidget(self.dont_show_cb)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok)
        buttons.accepted.connect(self.accept)
        root.addWidget(buttons)


class RenameDialog(QDialog):
    """设备备注名（按序列号/IP 持久化）。"""

    def __init__(self, parent=None, current: str = "", title: str = "备注名") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        root = QVBoxLayout(self)
        self.edit = QLineEdit(current)
        self.edit.setPlaceholderText("如“柜台 1 号”“测试-小米 14”")
        root.addWidget(self.edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def name(self) -> str:
        return self.edit.text().strip()


class GroupAssignDialog(QDialog):
    """v4 M4：给一台设备分配分组（多选 + 可当场新建分组）。"""

    def __init__(self, parent=None, device_name: str = "",
                 all_groups: list | None = None,
                 current: list | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"设备分组：{device_name}")
        self.setMinimumWidth(360)
        root = QVBoxLayout(self)
        root.addWidget(QLabel("勾选该设备所属的分组（可多选）："))
        self._boxes: list[tuple[str, QCheckBox]] = []
        for g in (all_groups or []):
            cb = QCheckBox(g)
            cb.setChecked(g in (current or []))
            self._boxes.append((g, cb))
            root.addWidget(cb)
        if not all_groups:
            root.addWidget(QLabel("还没有分组，在下面输入新分组名即可新建。"))
        new_row = QHBoxLayout()
        new_row.addWidget(QLabel("新建分组"))
        self.new_edit = QLineEdit()
        self.new_edit.setPlaceholderText("如“柜台组”，留空则不新建")
        new_row.addWidget(self.new_edit, 1)
        root.addLayout(new_row)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def groups(self) -> list[str]:
        out = [g for g, cb in self._boxes if cb.isChecked()]
        new = self.new_edit.text().strip()
        if new and new not in out:
            out.append(new)
        return out


class PresetApplyDialog(QDialog):
    """M2：打开预设时缺失项确认。缺失的设备/APK 标红列出，不静默跳过。

    点“移除缺失项并应用”：只应用能找到的项；点“取消”：什么都不改。
    """

    def __init__(self, parent=None, preset_name: str = "",
                 found_devices: list | None = None,
                 missing_devices: list | None = None,
                 found_apks: list | None = None,
                 missing_apks: list | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"打开预设：{preset_name}")
        self.setMinimumWidth(520)
        root = QVBoxLayout(self)
        lines = []
        if found_devices:
            lines.append(f"✓ 能找到的设备（{len(found_devices)}）："
                         + "、".join(found_devices))
        if found_apks:
            lines.append(f"✓ 能找到的 APK（{len(found_apks)}）："
                         + "、".join(found_apks))
        if missing_devices:
            lines.append(f"✗ 找不到的设备（{len(missing_devices)}）："
                         + "、".join(missing_devices))
        if missing_apks:
            lines.append(f"✗ 找不到的 APK（{len(missing_apks)}）："
                         + "、".join(missing_apks))
        lbl = QLabel("\n".join(lines) if lines else "预设是空的。")
        lbl.setWordWrap(True)
        if missing_devices or missing_apks:
            lbl.setStyleSheet("color: #D1242F;")
        root.addWidget(lbl)
        hint = QLabel("缺失项不会静默跳过：点“移除缺失项并应用”只跑能找到的部分，"
                      "或点“取消”先把设备/APK 找回来再打开预设。")
        hint.setWordWrap(True)
        hint.setObjectName("hintLabel")
        root.addWidget(hint)
        buttons = QDialogButtonBox()
        self.apply_btn = buttons.addButton("移除缺失项并应用",
                                           QDialogButtonBox.AcceptRole)
        self.apply_btn.clicked.connect(self.accept)
        cancel_btn = buttons.addButton("取消", QDialogButtonBox.RejectRole)
        cancel_btn.clicked.connect(self.reject)
        root.addWidget(buttons)


class HistoryDialog(QDialog):
    """M5：安装历史页。列表 + 筛选（按设备/包名/结果）+ “重跑这批”+ 导出。

    记录由主窗口每次运行结束自动写（core_adapter.record_history），
    只存元数据不存 APK 文件，FTP 密码绝不进历史。
    """

    rerun_requested = Signal(dict)  # 选中的一条历史记录

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("安装历史")
        self.resize(760, 460)
        self._records: list[dict] = []
        root = QVBoxLayout(self)

        filt = QHBoxLayout()
        filt.addWidget(QLabel("设备"))
        self.device_edit = QLineEdit()
        self.device_edit.setPlaceholderText("按设备名/序列号筛选")
        self.device_edit.textChanged.connect(self._rebuild)
        filt.addWidget(self.device_edit, 1)
        filt.addWidget(QLabel("包名"))
        self.package_edit = QLineEdit()
        self.package_edit.setPlaceholderText("按包名筛选")
        self.package_edit.textChanged.connect(self._rebuild)
        filt.addWidget(self.package_edit, 1)
        filt.addWidget(QLabel("结果"))
        self.result_combo = QComboBox()
        self.result_combo.addItems(["全部", "全部成功", "有失败", "有已送达"])
        self.result_combo.currentTextChanged.connect(self._rebuild)
        filt.addWidget(self.result_combo)
        root.addLayout(filt)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["时间", "模式", "设备", "APK", "成功", "已送达", "失败"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        root.addWidget(self.table, 1)

        btns = QHBoxLayout()
        self.rerun_btn = QPushButton("重跑这批")
        self.rerun_btn.clicked.connect(self._on_rerun)
        btns.addWidget(self.rerun_btn)
        self.export_btn = QPushButton("导出历史")
        self.export_btn.clicked.connect(self._on_export)
        btns.addWidget(self.export_btn)
        self.delete_btn = QPushButton("删除选中")
        self.delete_btn.clicked.connect(self._on_delete)
        btns.addWidget(self.delete_btn)
        btns.addStretch()
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        root.addLayout(btns)
        self._reload()

    # -- 内部 ----------------------------------------------------------------
    @staticmethod
    def _record_devices(r: dict) -> list[str]:
        """核心历史记录没有 devices 列表时，从 tasks 行派生设备名。"""
        if r.get("devices"):
            return [str(d) for d in r["devices"]]
        return sorted({str(t.get("device_name") or t.get("device_id", ""))
                       for t in (r.get("tasks") or [])
                       if t.get("device_name") or t.get("device_id")})

    @staticmethod
    def _record_apks(r: dict) -> list[str]:
        """核心历史记录没有 apks 列表时，从 tasks 行派生包名/版本。"""
        if r.get("apks"):
            return [str(a) for a in r["apks"]]
        out: list[str] = []
        for t in (r.get("tasks") or []):
            label = str(t.get("package") or "")
            if t.get("version_name"):
                label = f"{label} {t['version_name']}".strip()
            if not label:
                label = Path(str(t.get("apk_path", ""))).name
            if label and label not in out:
                out.append(label)
        return out

    @staticmethod
    def _fmt_time(v) -> str:
        """核心 started_at 是时间戳 float；旧记录可能是字符串，直接显示。"""
        if isinstance(v, (int, float)) and v:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
        return str(v or "")

    def _reload(self) -> None:
        self._records = core.list_history(limit=200)
        self._rebuild()

    def _matches(self, r: dict) -> bool:
        dev_q = self.device_edit.text().strip().lower()
        pkg_q = self.package_edit.text().strip().lower()
        if dev_q and not any(dev_q in str(d).lower()
                             for d in self._record_devices(r)):
            return False
        if pkg_q and not any(pkg_q in str(a).lower()
                             for a in self._record_apks(r)):
            return False
        res = self.result_combo.currentText()
        if res == "全部成功" and r.get("failed", 0) > 0:
            return False
        if res == "有失败" and r.get("failed", 0) == 0:
            return False
        if res == "有已送达" and r.get("pushed", 0) == 0:
            return False
        return True

    def _rebuild(self) -> None:
        rows = [r for r in self._records if self._matches(r)]
        self._visible = rows
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            cells = [
                self._fmt_time(r.get("started_at", "")),
                {"adb": "ADB 安装", "ftp": "FTP 推包", "mixed": "混合"}.get(
                    str(r.get("mode", "")).lower(), str(r.get("mode", ""))),
                "、".join(self._record_devices(r)),
                "、".join(self._record_apks(r)),
                str(r.get("success", 0)),
                str(r.get("pushed", 0)),
                str(r.get("failed", 0)),
            ]
            for c, v in enumerate(cells):
                self.table.setItem(i, c, QTableWidgetItem(v))

    def _selected_record(self) -> dict | None:
        row = self.table.currentRow()
        if row < 0 or row >= len(getattr(self, "_visible", [])):
            return None
        return self._visible[row]

    def _on_rerun(self) -> None:
        rec = self._selected_record()
        if rec is not None:
            self.rerun_requested.emit(rec)
            self.accept()

    def _on_export(self) -> None:
        import csv
        path, _ = QFileDialog.getSaveFileName(
            self, "导出历史", "install_history.csv", "CSV 文件 (*.csv)")
        if not path:
            return
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["时间", "模式", "设备", "APK", "成功", "已送达", "失败", "耗时（秒）"])
            for r in self._visible:
                w.writerow([self._fmt_time(r.get("started_at", "")),
                            r.get("mode", ""),
                            "；".join(self._record_devices(r)),
                            "；".join(self._record_apks(r)),
                            r.get("success", 0), r.get("pushed", 0),
                            r.get("failed", 0), f"{r.get('duration', 0) or 0:.1f}"])

    def _on_delete(self) -> None:
        rec = self._selected_record()
        if rec is None:
            return
        if core.delete_history_entry(rec):
            self._reload()


class ApkDetailsDialog(QDialog):
    """M7：APK 详情弹窗。8 项齐全（包名、版本、版本码、最低/目标 SDK、
    大小、签名 SHA-256、权限前 10、架构），分包多一行分包信息；
    “复制包名 / 复制签名”按钮把对应值写进剪贴板。"""

    def __init__(self, parent=None, apk=None) -> None:
        super().__init__(parent)
        self.apk = apk
        self.setWindowTitle(f"APK 详情：{apk.file_name if apk else ''}")
        self.setMinimumWidth(560)
        root = QVBoxLayout(self)
        form = QFormLayout()
        self._copy_feedback = QLabel("")
        self._copy_feedback.setObjectName("hintLabel")
        for label, value in detail_rows(apk):
            val_lbl = QLabel(value)
            val_lbl.setWordWrap(True)
            val_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            form.addRow(label, val_lbl)
        root.addLayout(form)
        if apk is not None and apk.is_split:
            hint = QLabel("这是分包文件：安装需用 bundletool；本机没有 bundletool 时"
                          "安装任务会直接失败并给出下载链接，不会假装装上。")
            hint.setWordWrap(True)
            hint.setObjectName("hintLabel")
            root.addWidget(hint)
        btns = QHBoxLayout()
        self.copy_pkg_btn = QPushButton("复制包名")
        self.copy_pkg_btn.clicked.connect(self._copy_package)
        btns.addWidget(self.copy_pkg_btn)
        self.copy_sig_btn = QPushButton("复制签名")
        self.copy_sig_btn.clicked.connect(self._copy_signature)
        btns.addWidget(self.copy_sig_btn)
        btns.addStretch()
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        root.addLayout(btns)
        root.addWidget(self._copy_feedback)

    def _copy(self, text: str, what: str) -> None:
        if not text:
            self._copy_feedback.setText(f"没有可复制的{what}。")
            return
        QApplication.clipboard().setText(text)
        self._copy_feedback.setText(f"已复制{what}。")

    def _copy_package(self) -> None:
        self._copy(self.apk.package_name or "", "包名")

    def _copy_signature(self) -> None:
        self._copy(self.apk.signature_sha256 or "", "签名 SHA-256")
