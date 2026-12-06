"""弹窗：WiFi 连接/配对/mDNS（三合一）、高级设置、FTP 手动添加、FTP 首次提示。

- WiFi 弹窗（UX §4.2）：手动 IP:端口 + 配对（地址+6 位码）+ 局域网发现列表，
  点一行填入对应输入框；原版“双击填入”改为明按钮。
- 设置弹窗：默认值单一来源 core_adapter.settings / DEFAULTS；危险项写清后果。
- FTP 密码默认不保存（UX §5.4 / 架构 §8.5）。
"""
from __future__ import annotations

import sys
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


class AboutDialog(QDialog):
    """P1-9 / S10：“关于”弹窗——版本号 + GitHub 地址 + MIT 声明，
    外加启动自检（逐项打勾/打叉并给修复入口）与更新检查（有新版只提示，
    不下载、不自动安装）。菜单与设置里的入口都进这里。"""

    GITHUB_URL = "https://github.com/aWorlding1/adb-batch-installer"

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("关于 ADB 批量安装工具")
        self.setMinimumWidth(520)
        try:
            from .. import __version__ as _ver
        except Exception:
            _ver = "未知"
        self._version = _ver
        root = QVBoxLayout(self)

        title = QLabel(f"ADB 批量安装工具  v{_ver}")
        title.setStyleSheet("font-size: 16px; font-weight: bold;")
        root.addWidget(title)
        link = QLabel(f"项目地址：<a href=\"{self.GITHUB_URL}\">{self.GITHUB_URL}</a>")
        link.setTextFormat(Qt.RichText)
        link.setOpenExternalLinks(True)
        link.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
        root.addWidget(link)
        lic = QLabel("本工具以 MIT 许可证开源（MIT License）。")
        lic.setWordWrap(True)
        root.addWidget(lic)

        # S10：启动自检——逐项检查并给修复入口
        g = QGroupBox("启动自检")
        v = QVBoxLayout(g)
        self.check_rows = QVBoxLayout()
        v.addLayout(self.check_rows)
        self._check_widgets: list[QWidget] = []
        fix_row = QHBoxLayout()
        self.fix_adb_btn = QPushButton("选择 adb 路径…")
        self.fix_adb_btn.clicked.connect(self._fix_adb_path)
        self.fix_adb_btn.hide()
        fix_row.addWidget(self.fix_adb_btn)
        # 新 P2-16：CI 状态项的修复入口（CI 不在仓库里 / 版本三处不一致时可见，
        # 点开 GitHub Actions 看最近一次运行）。
        self.fix_ci_btn = QPushButton("查看 CI（GitHub Actions）")
        self.fix_ci_btn.clicked.connect(self._open_ci_page)
        self.fix_ci_btn.hide()
        fix_row.addWidget(self.fix_ci_btn)
        fix_row.addStretch()
        v.addLayout(fix_row)
        root.addWidget(g)
        self._run_self_checks()

        # S10：更新检查——启动时查 GitHub Releases，有新版只提示不下载
        g2 = QGroupBox("更新检查")
        v2 = QVBoxLayout(g2)
        self.update_lbl = QLabel("正在检查更新…")
        self.update_lbl.setWordWrap(True)
        self.update_lbl.setTextFormat(Qt.RichText)
        self.update_lbl.setOpenExternalLinks(True)
        v2.addWidget(self.update_lbl)
        upd_row = QHBoxLayout()
        self.update_btn = QPushButton("检查更新")
        self.update_btn.clicked.connect(self._check_update)
        upd_row.addWidget(self.update_btn)
        upd_row.addStretch()
        v2.addLayout(upd_row)
        root.addWidget(g2)

        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.reject)
        root.addWidget(close_btn)
        self._update_worker = None
        self._update_thread = None
        self._check_update()

    # -- 自检 ----------------------------------------------------------------
    def _run_self_checks(self) -> list[dict]:
        """逐项检查：adb 是否找到、Python/Qt 版本、设置文件是否损坏、
        CI 状态（工作流在不在仓库里、版本号三处一致否）。
        返回 [{"name", "ok", "detail"}]，供界面与测试用。"""
        checks: list[dict] = []
        adb_path = core.find_adb()
        checks.append({
            "name": "adb",
            "ok": adb_path is not None,
            "detail": f"已找到：{adb_path}" if adb_path else
                      "未找到 adb：请安装 Android platform-tools，"
                      "或点下面按钮手动选择 adb",
        })
        py = sys.version.split()[0]
        checks.append({
            "name": "Python",
            "ok": sys.version_info >= (3, 9),
            "detail": f"Python {py}",
        })
        try:
            import PySide6
            qt_ver = getattr(PySide6, "__version__", "?")
            checks.append({"name": "Qt", "ok": True,
                           "detail": f"PySide6 {qt_ver}"})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": "Qt", "ok": False,
                           "detail": f"PySide6 不可用：{exc}"})
        corrupt = getattr(core.settings, "corrupt_file", None)
        overlay_corrupt = getattr(core.settings, "overlay_corrupt_file", None)
        bad = corrupt or overlay_corrupt
        checks.append({
            "name": "设置文件",
            "ok": bad is None,
            "detail": "正常" if bad is None else
                      f"已损坏，已恢复默认，旧文件在 {bad}",
        })
        # 新 P2-16：自检补“CI 状态”项——CI 工作流文件在不在仓库里、
        # 版本号三处一致否（__init__.py / assets/version_info.txt /
        # adb_installer.spec）。只做本地静态检查，离线也可用。
        try:
            from . import v6_compat as _v6
            ci = _v6.ci_status()
            checks.append({
                "name": "CI 状态",
                "ok": bool(ci["ci_workflow_exists"] and ci["consistent"]),
                "detail": ci["detail"],
            })
        except Exception as exc:  # noqa: BLE001 - 自检本身不许崩
            checks.append({"name": "CI 状态", "ok": False,
                           "detail": f"检查失败：{exc}"})
        for w in self._check_widgets:
            w.deleteLater()
        self._check_widgets = []
        for c in checks:
            mark = "✓" if c["ok"] else "✗"
            lbl = QLabel(f"{mark} {c['name']}：{c['detail']}")
            lbl.setWordWrap(True)
            lbl.setStyleSheet("" if c["ok"] else "color: #D1242F;")
            self.check_rows.addWidget(lbl)
            self._check_widgets.append(lbl)
        self.fix_adb_btn.setVisible(not checks[0]["ok"])
        ci_ok = checks[-1]["ok"] if checks and checks[-1]["name"] == "CI 状态" else True
        self.fix_ci_btn.setVisible(not ci_ok)
        return checks

    def _open_ci_page(self) -> None:
        """新 P2-16：CI 状态项的修复入口——打开 GitHub Actions 看运行状态；
        版本三处不一致时去跑 scripts/bump_version.py --check 看差在哪。"""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl(
            "https://github.com/aWorlding1/adb-batch-installer/actions"))
        QMessageBox.information(
            self, "CI 状态",
            "已在浏览器打开 GitHub Actions。\n"
            "版本号三处不一致时，在仓库根目录跑：\n"
            "python scripts/bump_version.py --check")

    def _fix_adb_path(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb", "", "adb 可执行文件 (adb adb.exe);;所有文件 (*)")
        if not path:
            return
        core.settings.set("adb_path", path)
        core.settings.save()
        self._run_self_checks()

    # -- 更新检查 ------------------------------------------------------------
    def _check_update(self) -> None:
        from .workers import UpdateCheckWorker, run_in_thread
        self.update_lbl.setText("正在检查更新…")
        self.update_btn.setEnabled(False)
        worker = UpdateCheckWorker(self._version)
        worker.done.connect(self._on_update_checked)
        worker.finished.connect(lambda: self.update_btn.setEnabled(True))
        self._update_worker = worker
        self._update_thread = run_in_thread(worker)

    def _on_update_checked(self, has_update: bool, tag: str, info: str) -> None:
        if not tag:
            self.update_lbl.setText(info or "检查更新失败（网络不通时可忽略）。")
        elif has_update:
            self.update_lbl.setText(
                f"有新版 {tag}，去下载：<a href=\"{info}\">GitHub Releases</a>"
                "（只提示，不自动下载安装）。")
        else:
            self.update_lbl.setText(f"已是最新版（当前 v{self._version}，最新 {tag}）。")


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
        # v5 M4：失败自动重跑一次（仅超时/瞬断类；签名冲突、空间不足、
        # 降级拒绝永不自动重跑），默认开。
        self.auto_retry_cb = QCheckBox(
            "失败自动重跑一次（仅超时 / 设备瞬断类失败；签名冲突、空间不足、"
            "降级拒绝不重跑）")
        self.auto_retry_cb.setChecked(bool(s.get("auto_retry_failed", True)))
        f.addRow(self.auto_retry_cb)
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
        # v5 M5：超时倍率（0.5×–2×，默认 1×；大包 / WiFi 慢时调大，
        # 小包失败时调小可早点报超时）。
        from PySide6.QtWidgets import QDoubleSpinBox
        self.timeout_mult_spin = QDoubleSpinBox()
        self.timeout_mult_spin.setRange(0.5, 2.0)
        self.timeout_mult_spin.setSingleStep(0.1)
        self.timeout_mult_spin.setDecimals(1)
        try:
            self.timeout_mult_spin.setValue(
                float(s.get("timeout_multiplier", 1.0) or 1.0))
        except (TypeError, ValueError):
            self.timeout_mult_spin.setValue(1.0)
        f2.addRow("超时倍率（0.5×–2×，默认 1×）", self.timeout_mult_spin)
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
        # v5 M6：FTP 扫描端口列表（逗号分隔，1–65535 校验；默认 2121, 21）。
        self.ftp_ports_edit = QLineEdit(core.scan_ports_text())
        self.ftp_ports_edit.setPlaceholderText("如 2121, 21, 2122")
        self.ftp_ports_edit.setToolTip(
            "扫描局域网 FTP 设备时一起扫的端口，逗号分隔，每项 1–65535。"
            "MT 管理器版本不同端口可能不同，扫不到就等于设备不存在。")
        f3.addRow("FTP 扫描端口", self.ftp_ports_edit)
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
        # v5 M10：WiFi 断线自动重连（默认开；掉线后按 30/60/120 秒退避重试，
        # 最多 5 次；手动断开的不追）。
        self.wifi_reconnect_cb = QCheckBox(
            "WiFi 断线自动重连（掉线后自动重连，连上恢复在线并提示；"
            "手动断开的不追；默认开启）")
        self.wifi_reconnect_cb.setChecked(
            bool(s.get("wifi_reconnect_enabled", True)))
        f5.addRow(self.wifi_reconnect_cb)
        root.addWidget(g5)

        # v6：更新与预检（新 P2-16 / S2 / M8）。
        g6 = QGroupBox("更新与预检")
        f6 = QFormLayout(g6)
        # 新 P2-16：启动时检查更新开关（默认开；离线环境不再每次启动等
        # 8 秒超时后台请求——关掉后启动时不查）。
        self.check_update_cb = QCheckBox(
            "启动时检查更新（关掉后启动时不再联网查 GitHub Releases，"
            "离线环境启动更快）")
        self.check_update_cb.setChecked(bool(s.get("check_update_on_startup", True)))
        f6.addRow(self.check_update_cb)
        # S2：空间不足时“拦截/只提示”（默认只提示，避免误拦）。
        self.space_mode_combo = QComboBox()
        self.space_mode_combo.addItems(["只提示", "拦截"])
        self.space_mode_combo.setCurrentText(
            str(s.get("space_precheck_mode", "提示") or "提示"))
        f6.addRow("空间不足时", self.space_mode_combo)
        # M8：并发自动/手动（默认手动；自动模式下每次调整的原因写进日志）。
        self.concurrency_combo = QComboBox()
        self.concurrency_combo.addItems(["手动", "自动"])
        self.concurrency_combo.setCurrentText(
            str(s.get("concurrency_mode", "手动") or "手动"))
        self.concurrency_combo.setToolTip(
            "自动：按在线设备数和历史平均耗时小步调并发（每次 ±1，永不超过"
            "全局并发上限），调整原因写进日志；手动：并发保持设置值不变。")
        f6.addRow("并发模式", self.concurrency_combo)
        root.addWidget(g6)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        about_btn = buttons.addButton("关于…", QDialogButtonBox.HelpRole)
        about_btn.clicked.connect(self._open_about)
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _open_about(self) -> None:
        """P1-9：设置里的“关于”入口（与菜单里的入口进同一个弹窗）。"""
        dlg = AboutDialog(self)
        dlg.exec()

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

    def _save_and_accept(self) -> bool:
        """保存设置并关闭；扫描端口填错时弹提示并不关闭（返回 False）。"""
        ports = core.parse_scan_ports(self.ftp_ports_edit.text())
        if ports is None:
            QMessageBox.warning(
                self, "扫描端口不对",
                "FTP 扫描端口请填 1–65535 的数字，用逗号分隔，"
                "如 2121, 21, 2122。")
            return False
        core.settings.update(
            install_replace=self.replace_cb.isChecked(),
            grant_permissions=self.grant_cb.isChecked(),
            allow_downgrade=self.downgrade_cb.isChecked(),
            allow_test_packages=self.test_cb.isChecked(),
            launch_after_install=self.launch_cb.isChecked(),
            auto_retry_failed=self.auto_retry_cb.isChecked(),
            timeout_multiplier=float(self.timeout_mult_spin.value()),
            ftp_scan_ports=ports,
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
            wifi_reconnect_enabled=self.wifi_reconnect_cb.isChecked(),
            check_update_on_startup=self.check_update_cb.isChecked(),
            space_precheck_mode=self.space_mode_combo.currentText(),
            concurrency_mode=self.concurrency_combo.currentText(),
        )
        core.settings.save()
        self.accept()
        return True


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

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["时间", "模式", "设备", "APK", "成功", "已送达", "失败", "备注"])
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
        # S8：每条历史写一句备注（重跑时备注跟着显示，备注可搜索）。
        self.note_btn = QPushButton("写备注")
        self.note_btn.clicked.connect(self._on_write_note)
        btns.addWidget(self.note_btn)
        # 新 P1-2：预设页与历史页各加“导出预设/导入预设”按钮（调核心 bundle）。
        self.export_presets_btn = QPushButton("导出预设")
        self.export_presets_btn.clicked.connect(self._on_export_presets)
        btns.addWidget(self.export_presets_btn)
        self.import_presets_btn = QPushButton("导入预设")
        self.import_presets_btn.clicked.connect(self._on_import_presets)
        btns.addWidget(self.import_presets_btn)
        # M6：统计仪表盘入口。
        self.dashboard_btn = QPushButton("统计仪表盘")
        self.dashboard_btn.clicked.connect(self._on_dashboard)
        btns.addWidget(self.dashboard_btn)
        # M9：历史页“打包失败日志”（选中记录无失败任务时置灰）。
        self.pack_log_btn = QPushButton("打包失败日志")
        self.pack_log_btn.setToolTip("把选中这批的失败任务原文 + 设备/APK 信息打成一个 zip")
        self.pack_log_btn.clicked.connect(self._on_pack_log)
        btns.addWidget(self.pack_log_btn)
        self.delete_btn = QPushButton("删除选中")
        self.delete_btn.clicked.connect(self._on_delete)
        btns.addWidget(self.delete_btn)
        btns.addStretch()
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        root.addLayout(btns)
        self.table.currentCellChanged.connect(lambda *a: self._update_pack_button())
        self._reload()

    def _update_pack_button(self) -> None:
        """M9：选中记录有 FAILED/UNVERIFIED 任务时才可打包，否则置灰。"""
        rec = self._selected_record()
        has_failed = bool(rec) and any(
            str((t or {}).get("status", "")).upper() in ("FAILED", "UNVERIFIED")
            for t in (rec.get("tasks") or []))
        self.pack_log_btn.setEnabled(has_failed)

    def _on_pack_log(self) -> None:
        """M9：历史页打包失败日志（调核心 build_failure_log_zip）。"""
        from pathlib import Path as _Path
        rec = self._selected_record()
        if rec is None:
            return
        failed = [t for t in (rec.get("tasks") or [])
                  if str((t or {}).get("status", "")).upper()
                  in ("FAILED", "UNVERIFIED")]
        if not failed:
            QMessageBox.information(self, "打包失败日志", "选中的这批没有失败任务，无需打包。")
            return
        out_dir = _Path.home() / "Downloads"
        if not out_dir.exists():
            out_dir = _Path.cwd()
        snapshot = {"record_started_at": rec.get("started_at", ""),
                    "mode": rec.get("mode", ""),
                    "total": rec.get("total", 0),
                    "failed": rec.get("failed", 0)}
        try:
            path = core.build_failure_log_zip(
                failed, [], snapshot, "", str(out_dir))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "打包失败", f"打包失败日志失败：{exc}")
            return
        QMessageBox.information(
            self, "打包失败日志",
            f"失败日志已打包：\n{path}\n\n可把这个 zip 发给别人定位问题。")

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
        # S8：备注可搜索——设备/包名框里的关键词命中备注也算命中。
        try:
            from . import v6_compat as _v6
            note = _v6.get_history_note(r).lower()
        except Exception:
            note = ""
        if dev_q:
            dev_hit = any(dev_q in str(d).lower()
                          for d in self._record_devices(r))
            if not dev_hit and dev_q not in note:
                return False
        if pkg_q:
            pkg_hit = any(pkg_q in str(a).lower()
                          for a in self._record_apks(r))
            if not pkg_hit and pkg_q not in note:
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
            try:
                from . import v6_compat as _v6
                note = _v6.get_history_note(r)
            except Exception:
                note = ""
            cells = [
                self._fmt_time(r.get("started_at", "")),
                {"adb": "ADB 安装", "ftp": "FTP 推包", "mixed": "混合"}.get(
                    str(r.get("mode", "")).lower(), str(r.get("mode", ""))),
                "、".join(self._record_devices(r)),
                "、".join(self._record_apks(r)),
                str(r.get("success", 0)),
                str(r.get("pushed", 0)),
                str(r.get("failed", 0)),
                note,
            ]
            for c, v in enumerate(cells):
                self.table.setItem(i, c, QTableWidgetItem(v))
        self._update_pack_button()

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

    def _on_write_note(self) -> None:
        """S8：给选中历史写一句备注（重跑时备注跟着显示，见主窗口 _rerun_history）。"""
        from . import v6_compat as _v6
        rec = self._selected_record()
        if rec is None:
            QMessageBox.information(self, "写备注", "请先在列表里选一条历史记录。")
            return
        cur = _v6.get_history_note(rec)
        note, ok = QInputDialog.getText(
            self, "历史备注", "给这批写一句备注（如“周三门店那批，有 2 台 WiFi 掉线”）：",
            text=cur)
        if not ok:
            return
        _v6.set_history_note(rec, note)
        self._rebuild()

    def _on_export_presets(self) -> None:
        """新 P1-2：历史页导出预设（调核心 bundle.export_bundle）。"""
        from . import v6_compat as _v6
        path, _ = QFileDialog.getSaveFileName(
            self, "导出预设", "adb-installer-presets.json",
            "预设导出文件 (*.json)")
        if not path:
            return
        try:
            out = _v6.export_presets_bundle(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导出预设失败", f"导出预设失败：{exc}")
            return
        QMessageBox.information(self, "导出预设", f"预设已导出：\n{out}")

    def _on_import_presets(self) -> None:
        """新 P1-2：历史页导入预设。导入前用 preview_bundle 查将覆盖的
        同名预设，弹确认并打印被覆盖的预设名；全坏文件明确报错。"""
        from . import v6_compat as _v6
        path, _ = QFileDialog.getOpenFileName(
            self, "导入预设", "", "预设导出文件 (*.json)")
        if not path:
            return
        preview = _v6.preview_bundle(path)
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
            result = _v6.import_presets_bundle(path)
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
        QMessageBox.information(self, "导入预设", msg)
        self._reload()

    def _on_dashboard(self) -> None:
        """M6：统计仪表盘（只读 history.json 做聚合）。"""
        dlg = DashboardDialog(self)
        dlg.exec()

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
        # S10：详情弹窗加文件 SHA-256 与渠道。文件 SHA-256 是对文件本身算的
        # （与“签名 SHA-256”不同：签名是对证书算的，文件是对整个 APK 算的，
        # 传错文件时靠文件 SHA-256 对上号）；渠道优先用核心解析结果的
        # channel 字段，没有时从文件名推断，推断不出写“未知渠道”，不猜。
        if apk is not None:
            from . import v6_compat as _v6
            file_sha = _v6.file_sha256(apk.path) if apk.path else None
            self._file_sha = file_sha or ""
            sha_lbl = QLabel(file_sha or "文件不存在，算不出来")
            sha_lbl.setWordWrap(True)
            sha_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            form.addRow("文件 SHA-256", sha_lbl)
            ch_lbl = QLabel(_v6.infer_channel(apk.path, apk))
            ch_lbl.setWordWrap(True)
            form.addRow("渠道", ch_lbl)
        root.addLayout(form)
        if apk is not None and apk.is_split:
            # P2-7：分包提示里的 bundletool 下载链接做成可点的。
            hint = QLabel("这是分包文件：安装需用 bundletool；本机没有 bundletool 时"
                          "安装任务会直接失败并给出下载链接，不会假装装上。"
                          "<a href=\"https://github.com/google/bundletool/releases\">"
                          "下载 bundletool</a>")
            hint.setWordWrap(True)
            hint.setTextFormat(Qt.RichText)
            hint.setOpenExternalLinks(True)
            hint.setObjectName("hintLabel")
            root.addWidget(hint)
        btns = QHBoxLayout()
        self.copy_pkg_btn = QPushButton("复制包名")
        self.copy_pkg_btn.clicked.connect(self._copy_package)
        btns.addWidget(self.copy_pkg_btn)
        self.copy_sig_btn = QPushButton("复制签名")
        self.copy_sig_btn.clicked.connect(self._copy_signature)
        btns.addWidget(self.copy_sig_btn)
        self.copy_sha_btn = QPushButton("复制文件 SHA-256")
        self.copy_sha_btn.clicked.connect(
            lambda: self._copy(getattr(self, "_file_sha", ""), "文件 SHA-256"))
        btns.addWidget(self.copy_sha_btn)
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


class DashboardDialog(QDialog):
    """M6：统计仪表盘。只读 history.json 做聚合：累计安装次数、成功率、
    常用 APK/设备排行、近 30 天曲线（表格呈现）；空历史显示“暂无数据”
    不报错、不画空图。"""

    def __init__(self, parent=None, runs: list | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("统计仪表盘")
        self.resize(640, 480)
        root = QVBoxLayout(self)
        if runs is None:
            try:
                runs = core.list_history(limit=1000)
            except Exception:
                runs = []
        from . import v6_compat as _v6
        self.stats = _v6.compute_stats(runs or [])
        if not (runs or []) or self.stats.get("total_installs", 0) == 0:
            lbl = QLabel("暂无数据：还没有安装历史，先跑一批再回来。")
            lbl.setWordWrap(True)
            root.addWidget(lbl)
        else:
            total = self.stats["total_installs"]
            rate = self.stats["success_rate"]
            head = QLabel(f"累计安装 {total} 次 · 成功率 {rate * 100:.1f}%")
            head.setStyleSheet("font-size: 15px; font-weight: bold;")
            root.addWidget(head)
            self._add_rank(root, "常用 APK 排行", self.stats.get("top_apks") or [],
                           ("package", "count"), ("APK（包名）", "次数"))
            self._add_rank(root, "常用设备排行", self.stats.get("top_devices") or [],
                           ("device", "count"), ("设备", "次数"))
            self._add_rank(root, "近 30 天（日期 / 总数 / 成功）",
                           self.stats.get("daily_30d") or [],
                           ("date", "total", "success"),
                           ("日期", "总数", "成功"))
        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.reject)
        root.addWidget(close_btn)

    @staticmethod
    def _add_rank(root, title: str, rows: list, keys: tuple, headers: tuple) -> None:
        root.addWidget(QLabel(title))
        table = QTableWidget(len(rows), len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.horizontalHeader().setStretchLastSection(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        for i, r in enumerate(rows):
            for c, k in enumerate(keys):
                table.setItem(i, c, QTableWidgetItem(str(r.get(k, ""))))
        root.addWidget(table)


class ApkGroupDialog(QDialog):
    """M5：APK 组管理。组增删改 + 组内 APK 增删（组存在预设旁的
    apk_groups.json，复用预设的存储与损坏隔离口径）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("管理 APK 组")
        self.resize(560, 420)
        root = QVBoxLayout(self)
        root.addWidget(QLabel("组（一键加一组时整组加进 APK 列表）："))
        self.group_list = QListWidget()
        self.group_list.currentTextChanged.connect(self._refresh_members)
        root.addWidget(self.group_list, 1)
        row = QHBoxLayout()
        self.new_edit = QLineEdit()
        self.new_edit.setPlaceholderText("新组名，如“门店标配 6 件套”")
        row.addWidget(self.new_edit, 1)
        new_btn = QPushButton("新建组")
        new_btn.clicked.connect(self._create_group)
        row.addWidget(new_btn)
        rename_btn = QPushButton("改名")
        rename_btn.clicked.connect(self._rename_group)
        row.addWidget(rename_btn)
        del_btn = QPushButton("删除组")
        del_btn.clicked.connect(self._delete_group)
        row.addWidget(del_btn)
        root.addLayout(row)
        root.addWidget(QLabel("组内 APK："))
        self.member_list = QListWidget()
        root.addWidget(self.member_list, 1)
        mrow = QHBoxLayout()
        add_btn = QPushButton("添加 APK…")
        add_btn.clicked.connect(self._add_member)
        mrow.addWidget(add_btn)
        rm_btn = QPushButton("从组里移除")
        rm_btn.clicked.connect(self._remove_member)
        mrow.addWidget(rm_btn)
        mrow.addStretch()
        root.addLayout(mrow)
        self._refresh_groups()
        close_btn = QDialogButtonBox(QDialogButtonBox.Close)
        close_btn.rejected.connect(self.reject)
        root.addWidget(close_btn)

    def _refresh_groups(self) -> None:
        from . import v6_compat as _v6
        cur = self._selected_group()
        self.group_list.clear()
        for n in _v6.list_apk_groups():
            self.group_list.addItem(n)
        if cur:
            items = self.group_list.findItems(cur, Qt.MatchExactly)
            if items:
                self.group_list.setCurrentItem(items[0])
        elif self.group_list.count():
            self.group_list.setCurrentRow(0)
        self._refresh_members()

    def _selected_group(self) -> str:
        item = self.group_list.currentItem()
        return item.text() if item is not None else ""

    def _refresh_members(self) -> None:
        from . import v6_compat as _v6
        self.member_list.clear()
        group = self._selected_group()
        if not group:
            return
        for r in _v6.resolve_group_files(group):
            mark = "" if r.get("found") else " ⚠ 文件已移走"
            item = QListWidgetItem(r["path"] + mark)
            if not r.get("found"):
                item.setForeground(Qt.red)
            self.member_list.addItem(item)

    def _create_group(self) -> None:
        from . import v6_compat as _v6
        name = self.new_edit.text().strip()
        if not name:
            return
        if not _v6.create_apk_group(name):
            QMessageBox.information(self, "新建组", f"组“{name}”已存在。")
            return
        self.new_edit.clear()
        self._refresh_groups()

    def _rename_group(self) -> None:
        from . import v6_compat as _v6
        old = self._selected_group()
        if not old:
            return
        new, ok = QInputDialog.getText(self, "组改名", f"把“{old}”改成：", text=old)
        if not ok or not new.strip():
            return
        if not _v6.rename_apk_group(old, new.strip()):
            QMessageBox.information(self, "改名", "改名失败：新名为空或已被占用。")
            return
        self._refresh_groups()

    def _delete_group(self) -> None:
        from . import v6_compat as _v6
        name = self._selected_group()
        if not name:
            return
        if QMessageBox.question(
                self, "删除组", f"删除组“{name}”吗？组内 APK 文件不会被删除。",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        _v6.delete_apk_group(name)
        self._refresh_groups()

    def _add_member(self) -> None:
        from . import v6_compat as _v6
        group = self._selected_group()
        if not group:
            QMessageBox.information(self, "添加 APK", "请先选一个组。")
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加 APK 到组", "", "APK 文件 (*.apk *.apks *.xapk *.apkm)")
        for p in paths:
            _v6.add_apk_to_group(group, p)
        self._refresh_members()

    def _remove_member(self) -> None:
        from . import v6_compat as _v6
        group = self._selected_group()
        item = self.member_list.currentItem()
        if not group or item is None:
            return
        path = item.text().split(" ⚠ ")[0]
        _v6.remove_apk_from_group(group, path)
        self._refresh_members()


class ResumeDialog(QDialog):
    """M1：断网续跑确认。续跑前重新做设备匹配与预检：设备不在标灰、
    APK 挪走标红，确认后才跑；只续跑没跑完的（已完成的 0 重跑）。

    rows: [{"key","label","device_ok","apk_ok"}]；label 如“小米 14 × 微信 8.0.55”。
    runnable_keys() 返回可续跑任务的 key 列表。
    """

    def __init__(self, parent=None, pending: int = 0,
                 rows: list | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("上次的任务没跑完")
        self.setMinimumWidth(560)
        self._rows = list(rows or [])
        root = QVBoxLayout(self)
        runnable = sum(1 for r in self._rows
                       if r.get("device_ok") and r.get("apk_ok"))
        lbl = QLabel(f"上次有 {pending} 个任务没跑完，要不要继续？"
                     f"其中 {runnable} 个现在能跑（设备在、APK 在），"
                     "其余的设备不在或 APK 已移走，这次不跑。")
        lbl.setWordWrap(True)
        root.addWidget(lbl)
        table = QTableWidget(len(self._rows), 3)
        table.setHorizontalHeaderLabels(["任务", "设备", "APK"])
        table.horizontalHeader().setStretchLastSection(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        for i, r in enumerate(self._rows):
            dev = QLabel(r.get("device_label", ""))
            apk = QLabel(r.get("apk_label", ""))
            if not r.get("device_ok"):
                dev.setText(dev.text() + "（设备不在）")
                dev.setStyleSheet("color: #8A8A8A;")
            if not r.get("apk_ok"):
                apk.setText(apk.text() + "（APK 已移走）")
                apk.setStyleSheet("color: #D1242F;")
            table.setCellWidget(i, 0, QLabel(r.get("label", "")))
            table.setCellWidget(i, 1, dev)
            table.setCellWidget(i, 2, apk)
        root.addWidget(table)
        buttons = QDialogButtonBox()
        self.resume_btn = buttons.addButton(
            f"续跑可跑的 {runnable} 个", QDialogButtonBox.AcceptRole)
        self.resume_btn.clicked.connect(self.accept)
        self.resume_btn.setEnabled(runnable > 0)
        cancel_btn = buttons.addButton("这次不跑", QDialogButtonBox.RejectRole)
        cancel_btn.clicked.connect(self.reject)
        root.addWidget(buttons)

    def runnable_keys(self) -> list[str]:
        return [r["key"] for r in self._rows
                if r.get("device_ok") and r.get("apk_ok")]
