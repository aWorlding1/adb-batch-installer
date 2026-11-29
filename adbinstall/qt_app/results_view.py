"""结果区：结果表 + 失败行展开详情 + 汇总 + 仅重试失败项 + 导出日志。

- 列：设备 / APK / 模式 / 状态 / 耗时 / 设备上位置 / 原因（F-S3 位置列可点复制）。
- FTP 完成态只写“已送达，待手动安装”（琥珀色），绝不写“安装成功”。
- 失败行展开：人话原因 + 下一步 + adb 原文折叠 + “重试这一行”“改用 FTP 传包”
  + “卸载旧版再装”（M6，失败行）。
- 成功行展开：装后验证标记（M1：已验证 / 版本不符 / 无法验证）。
- P1-14：update_task 只改变化的单元格，不全量重建；筛选/换视图时才重建。
- M8：结果区顶部“按任务列表 / 按设备汇总”切换；汇总视图每台设备一行，
  失败设备排前面标红，列出缺了哪个包。
- 筛选“成功”包含 SUCCESS 与 PUSHED（P1-14：不藏起已送达行）。
- 导出：CSV 走核心 core/export.py（P1-9），主窗口调 core_adapter 完成。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from .error_translation import failure_action, failure_code, translate

STATUS_TEXT = {
    "PENDING": ("等待中", "#8A8A8A"),
    "RUNNING": ("安装中…", "#0969DA"),
    "SUCCESS": ("✓ 已安装", "#2EA043"),
    "FAILED": ("✗ 失败", "#D1242F"),
    "SKIPPED": ("已跳过", "#8A8A8A"),
    "PUSHED": ("✓ 已送达，待手动安装", "#B45309"),
    # P1-6：FTP 服务端不支持 SIZE -> UNVERIFIED（“未校验”，绝不写“已送达”）
    "UNVERIFIED": ("⚠ 未校验", "#B45309"),
}
# M1：装后验证标记（只追加，不改 SUCCESS）
VERIFY_TEXT = {
    "VERIFIED": (" · 已验证", "#2EA043"),
    "MISMATCH": (" · 版本不符", "#D1242F"),
    "UNVERIFIED": (" · 无法验证", "#8A8A8A"),
}
# FTP 进行中状态文案覆盖
FTP_RUNNING = "传输中…"
# 列号（设备上位置列 = 5）
COL_REMOTE = 5


class _ClickableLabel(QLabel):
    """可点复制的标签（点一下复制文本到剪贴板）。"""

    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.clicked.emit()
        super().mousePressEvent(event)


class ResultsPanel(QFrame):
    retry_failed_requested = Signal()
    retry_one_requested = Signal(str)        # task_id
    switch_to_ftp_requested = Signal(str)    # task_id
    uninstall_reinstall_requested = Signal(str)  # M6：task_id
    export_requested = Signal()
    # P1-4：结果行右键菜单“跳过这一项” -> 主窗口调引擎 cancel_task
    skip_one_requested = Signal(str)         # task_id
    # P2-13：失败行详情里的一键动作（errors.py 的 action）
    action_requested = Signal(str, str)      # (task_id, action)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        self.tasks: dict[str, dict] = {}  # task_id -> row dict
        self._order: list[str] = []
        self._filter = "全部"
        self._search = ""  # S7：结果表搜索关键词（设备/APK/包名/状态）
        self._log_search = ""  # S7：日志抽屉搜索关键词
        self._log_lines: list[str] = []  # 日志全量行（搜索时重建显示）
        self._view = "tasks"  # M8：tasks | summary
        self._row_index: dict[str, int] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("安装结果")
        title.setObjectName("stepLabel")
        title.setProperty("state", "todo")
        head.addWidget(title)
        head.addStretch()
        # M8：按任务列表 / 按设备汇总切换
        self.view_tasks_btn = QPushButton("按任务列表")
        self.view_tasks_btn.setObjectName("smallButton")
        self.view_tasks_btn.setCheckable(True)
        self.view_tasks_btn.setChecked(True)
        self.view_tasks_btn.clicked.connect(lambda: self.set_view("tasks"))
        head.addWidget(self.view_tasks_btn)
        self.view_summary_btn = QPushButton("按设备汇总")
        self.view_summary_btn.setObjectName("smallButton")
        self.view_summary_btn.setCheckable(True)
        self.view_summary_btn.clicked.connect(lambda: self.set_view("summary"))
        head.addWidget(self.view_summary_btn)
        self.filter_combo = QComboBox()
        # P1-6：筛选加“未校验”一项（UNVERIFIED 单独可见，不藏进“失败”）
        self.filter_combo.addItems(["全部", "成功", "失败", "未校验", "跳过", "已送达"])
        self.filter_combo.currentTextChanged.connect(self._on_filter)
        head.addWidget(self.filter_combo)
        # S7：结果表搜索框（按设备/APK/包名/状态关键词过滤）
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索结果…（设备 / APK / 包名 / 状态）")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search)
        head.addWidget(self.search_edit, 1)
        self.retry_failed_btn = QPushButton("仅重试失败项")
        self.retry_failed_btn.setEnabled(False)
        self.retry_failed_btn.clicked.connect(self.retry_failed_requested.emit)
        head.addWidget(self.retry_failed_btn)
        export_btn = QPushButton("导出日志")
        export_btn.clicked.connect(self.export_requested.emit)
        head.addWidget(export_btn)
        self.log_toggle = QPushButton("日志 ▸")
        self.log_toggle.setObjectName("smallButton")
        self.log_toggle.setCheckable(True)
        self.log_toggle.toggled.connect(self._on_log_toggle)
        head.addWidget(self.log_toggle)
        root.addLayout(head)

        # S7：日志抽屉搜索框（按设备/APK/关键词过滤日志行）
        self.log_search_edit = QLineEdit()
        self.log_search_edit.setPlaceholderText("搜索日志…（设备 / APK / 关键词）")
        self.log_search_edit.setClearButtonEnabled(True)
        self.log_search_edit.textChanged.connect(self._on_log_search)
        self.log_search_edit.hide()
        root.addWidget(self.log_search_edit)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(110)
        self.log_view.hide()
        root.addWidget(self.log_view)

        self.summary_lbl = QLabel("选好设备和 APK 后，点下面的‘开始安装’，结果会出现在这里。")
        self.summary_lbl.setObjectName("summaryLabel")
        self.summary_lbl.setWordWrap(True)
        root.addWidget(self.summary_lbl)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["设备", "APK", "模式", "状态", "耗时", "设备上位置", "原因 / 下一步"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 150)
        self.table.setColumnWidth(1, 180)
        self.table.setColumnWidth(2, 70)
        self.table.setColumnWidth(3, 160)
        self.table.setColumnWidth(4, 60)
        self.table.setColumnWidth(5, 200)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.cellClicked.connect(self._on_row_clicked)
        # P1-4：结果行右键菜单（方案：右键菜单，不是行按钮——行里已有 7 列，
        # 再加按钮列太挤；右键只对 PENDING/RUNNING 行启用“跳过这一项”）
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_row_context_menu)
        root.addWidget(self.table, 1)

        # M8：按设备汇总表（每台设备一行：装了几个/成功几个/失败几个/缺了哪个包）
        self.summary_table = QTableWidget(0, 5)
        self.summary_table.setHorizontalHeaderLabels(
            ["设备", "成功", "失败", "已送达", "缺了哪个包"])
        self.summary_table.horizontalHeader().setStretchLastSection(True)
        self.summary_table.setColumnWidth(0, 170)
        self.summary_table.setColumnWidth(1, 60)
        self.summary_table.setColumnWidth(2, 60)
        self.summary_table.setColumnWidth(3, 70)
        self.summary_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.summary_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.summary_table.hide()
        root.addWidget(self.summary_table, 1)

        # ---- 失败行展开详情 ----
        self.detail = QFrame()
        self.detail.setObjectName("detailPanel")
        d = QVBoxLayout(self.detail)
        d.setContentsMargins(10, 10, 10, 10)
        d.setSpacing(6)
        self.detail_reason = QLabel("")
        self.detail_reason.setObjectName("detailReason")
        self.detail_reason.setWordWrap(True)
        d.addWidget(self.detail_reason)
        self.detail_next = QLabel("")
        self.detail_next.setObjectName("subLabel")
        self.detail_next.setWordWrap(True)
        d.addWidget(self.detail_next)
        # M1：验证行（成功行显示“已验证/版本不符/无法验证 + 设备上版本”）
        self.detail_verify = QLabel("")
        self.detail_verify.setObjectName("subLabel")
        self.detail_verify.setWordWrap(True)
        d.addWidget(self.detail_verify)
        self.detail_remote = _ClickableLabel("")
        self.detail_remote.setObjectName("subLabel")
        self.detail_remote.setWordWrap(True)
        self.detail_remote.setCursor(Qt.PointingHandCursor)
        self.detail_remote.clicked.connect(self._copy_remote_path)
        d.addWidget(self.detail_remote)
        self.detail_code = QLabel("")
        self.detail_code.setObjectName("subLabel")
        d.addWidget(self.detail_code)
        raw_row = QHBoxLayout()
        self.raw_toggle = QPushButton("查看 adb 原文 ▸")
        self.raw_toggle.setObjectName("smallButton")
        self.raw_toggle.setCheckable(True)
        self.raw_toggle.toggled.connect(self._on_raw_toggle)
        raw_row.addWidget(self.raw_toggle)
        raw_row.addStretch()
        d.addLayout(raw_row)
        self.raw_text = QTextEdit()
        self.raw_text.setReadOnly(True)
        self.raw_text.setMaximumHeight(120)
        self.raw_text.hide()
        d.addWidget(self.raw_text)
        btn_row = QHBoxLayout()
        self.retry_one_btn = QPushButton("重试这一行")
        self.retry_one_btn.clicked.connect(
            lambda: self.retry_one_requested.emit(self._detail_task_id or ""))
        btn_row.addWidget(self.retry_one_btn)
        self.switch_ftp_btn = QPushButton("改用 FTP 传包")
        self.switch_ftp_btn.clicked.connect(
            lambda: self.switch_to_ftp_requested.emit(self._detail_task_id or ""))
        btn_row.addWidget(self.switch_ftp_btn)
        # M6：卸载旧版再装（只对用户点的这一行生效，执行前主窗口二次确认）
        self.uninstall_btn = QPushButton("卸载旧版再装")
        self.uninstall_btn.setObjectName("dangerButton")
        self.uninstall_btn.clicked.connect(
            lambda: self.uninstall_reinstall_requested.emit(self._detail_task_id or ""))
        btn_row.addWidget(self.uninstall_btn)
        # P2-13：失败行一键动作按钮（文案与动作来自 errors.py 的
        # action/action_label，有哪类给哪类；无推荐动作时隐藏）
        self.action_btn = QPushButton("")
        self.action_btn.clicked.connect(self._on_action_clicked)
        btn_row.addWidget(self.action_btn)
        self._detail_action = ""
        btn_row.addStretch()
        d.addLayout(btn_row)
        self.detail.hide()
        root.addWidget(self.detail)
        self._detail_task_id: str | None = None

    # -- 对外接口 ------------------------------------------------------------
    def set_tasks(self, tasks: list[dict]) -> None:
        """tasks: [{task_id, device, apk, mode, status, message, raw, duration,
        remote_path, progress_text, verify, installed_version}] —— 全量重建。"""
        self.tasks = {t["task_id"]: t for t in tasks}
        self._order = [t["task_id"] for t in tasks]
        self._rebuild_table()
        self._rebuild_summary_view()
        self._update_retry_button()

    def update_task(self, task_id: str, **fields) -> None:
        """P1-14：只改变化的单元格；状态进出筛选可见范围时才重建。"""
        fields.pop("task_id", None)  # 调用方常把整行 dict 展开传进来
        if task_id not in self.tasks:
            return
        old_visible = self._visible(self.tasks[task_id])
        self.tasks[task_id].update(fields)
        new_visible = self._visible(self.tasks[task_id])
        if old_visible != new_visible:
            self._rebuild_table()
        elif task_id in self._row_index:
            self._fill_row_cells(self._row_index[task_id], self.tasks[task_id])
        self._update_retry_button()
        # 终态变化时刷新汇总视图（只在有终态任务更新时算，不逐进度事件算）
        if fields.get("status") in ("SUCCESS", "FAILED", "SKIPPED", "PUSHED",
                                    "UNVERIFIED"):
            self._rebuild_summary_view()

    def set_verify(self, task_id: str, verify: str,
                   installed_version: str = "") -> None:
        """M1：给一行写验证标记（不改状态）。"""
        if task_id not in self.tasks:
            return
        self.tasks[task_id]["verify"] = verify
        self.tasks[task_id]["installed_version"] = installed_version
        if task_id in self._row_index:
            self._fill_row_cells(self._row_index[task_id], self.tasks[task_id])
        if self._detail_task_id == task_id and self.detail.isVisible():
            self._show_detail(task_id)

    def failed_task_ids(self) -> list[str]:
        return [tid for tid in self._order if self.tasks[tid].get("status") == "FAILED"]

    def set_summary(self, text: str, failed: bool = False, rich: bool = False) -> None:
        self.summary_lbl.setTextFormat(Qt.RichText if rich else Qt.PlainText)
        self.summary_lbl.setText(text)
        self.summary_lbl.setStyleSheet(
            "" if rich else ("color: #D1242F;" if failed else ""))

    def set_view(self, view: str) -> None:
        """M8：按任务列表 / 按设备汇总切换。"""
        self._view = view
        self.view_tasks_btn.setChecked(view == "tasks")
        self.view_summary_btn.setChecked(view == "summary")
        self.table.setVisible(view == "tasks")
        self.summary_table.setVisible(view == "summary")
        if view == "summary":
            self._rebuild_summary_view()

    def summary_rows(self) -> list[dict]:
        """M8：按设备聚合（供汇总视图与测试用）。失败设备排前面。"""
        agg: dict[str, dict] = {}
        for tid in self._order:
            t = self.tasks[tid]
            key = t.get("device_id") or t.get("device", "")
            row = agg.setdefault(key, {
                "device": t.get("device", ""), "device_id": key,
                "total": 0, "success": 0, "failed": 0, "pushed": 0,
                "skipped": 0, "missing": []})
            row["total"] += 1
            s = t.get("status")
            if s == "SUCCESS":
                row["success"] += 1
            elif s == "FAILED":
                row["failed"] += 1
                row["missing"].append(t.get("apk", ""))
            elif s == "UNVERIFIED":
                # P1-6：未校验计入失败并进缺包（设备行不再“总数 5、成功 4
                # 却看不出第 5 个去哪了”）
                row["failed"] += 1
                row["missing"].append(t.get("apk", ""))
            elif s == "PUSHED":
                row["pushed"] += 1
            elif s == "SKIPPED":
                row["skipped"] += 1
                row["missing"].append(t.get("apk", ""))
        rows = list(agg.values())
        # 失败设备排前面标红；其次按失败数、缺包数排
        rows.sort(key=lambda r: (r["failed"] == 0, -r["failed"], -len(r["missing"])))
        return rows

    # -- 内部 ----------------------------------------------------------------
    def _matches_search(self, t: dict) -> bool:
        """S7：搜索关键词匹配设备/APK/包名/状态/原因（大小写不敏感）。"""
        q = self._search
        if not q:
            return True
        status_text = STATUS_TEXT.get(t.get("status", ""), ("", ""))[0]
        hay = " ".join([
            str(t.get("device", "")), str(t.get("device_id", "")),
            str(t.get("apk", "")), str(t.get("package", "")),
            str(t.get("mode", "")), status_text,
            str(t.get("message", "")), str(t.get("raw", "")),
        ]).lower()
        return q in hay

    def _visible(self, t: dict) -> bool:
        f = self._filter
        s = t.get("status")
        ok = {"全部": True,
              # P1-14：筛选“成功”不藏起 PUSHED 行
              "成功": s in ("SUCCESS", "PUSHED"),
              "失败": s == "FAILED",
              # P1-6：新增“未校验”筛选（UNVERIFIED 不再只在“全部”里可见）
              "未校验": s == "UNVERIFIED",
              "跳过": s == "SKIPPED",
              "已送达": s == "PUSHED"}.get(f, True)
        return ok and self._matches_search(t)

    def _on_filter(self, text: str) -> None:
        self._filter = text
        self._rebuild_table()

    def _on_search(self, text: str) -> None:
        self._search = text.strip().lower()
        self._rebuild_table()

    def _on_log_toggle(self, checked: bool) -> None:
        self.log_view.setVisible(checked)
        self.log_search_edit.setVisible(checked)
        self.log_toggle.setText("日志 ▾" if checked else "日志 ▸")

    def _on_log_search(self, text: str) -> None:
        self._log_search = text.strip().lower()
        self._apply_log_filter()

    def _apply_log_filter(self) -> None:
        """S7：日志搜索——只显示含关键词的行（全量行存在 _log_lines 里）。"""
        q = self._log_search
        lines = self._log_lines if not q else [
            ln for ln in self._log_lines if q in ln.lower()]
        self.log_view.setPlainText("\n".join(lines))

    def add_log_line(self, text: str) -> None:
        self._log_lines.append(text)
        if not self._log_search:
            self.log_view.append(text)
        elif self._log_search in text.lower():
            self._apply_log_filter()

    def _update_retry_button(self) -> None:
        n = len(self.failed_task_ids())
        self.retry_failed_btn.setEnabled(n > 0)
        self.retry_failed_btn.setText(
            f"仅重试失败项（{n}）" if n else "仅重试失败项（暂无失败项）")

    def _status_text(self, t: dict) -> tuple[str, str]:
        status, color = STATUS_TEXT.get(t.get("status", "PENDING"), ("", "#8A8A8A"))
        if t.get("mode") == "FTP" and t.get("status") == "RUNNING":
            status = t.get("progress_text") or FTP_RUNNING
        verify = t.get("verify")
        if verify in VERIFY_TEXT:
            suffix, vcolor = VERIFY_TEXT[verify]
            status = status + suffix
            if t.get("status") == "SUCCESS":
                color = vcolor if verify == "MISMATCH" else color
        return status, color

    def _fill_row_cells(self, r: int, t: dict) -> None:
        """P1-14：只写本行的 7 个单元格（已有 item 只改文本，不重建）。"""
        values = [
            str(t.get("device", "")),
            str(t.get("apk", "")),
            "FTP 推包" if t.get("mode") == "FTP" else "ADB 安装",
            None,  # 状态（含验证标记，单独处理颜色）
            f"{t['duration']:.1f}s" if isinstance(t.get("duration"), (int, float)) else "—",
            str(t.get("remote_path", "") or ""),
            str(t.get("message", "")),
        ]
        for c, v in enumerate(values):
            if v is None:
                continue
            item = self.table.item(r, c)
            if item is None:
                item = QTableWidgetItem(v)
                self.table.setItem(r, c, item)
            elif item.text() != v:
                item.setText(v)
        status, color = self._status_text(t)
        st_item = self.table.item(r, 3)
        if st_item is None:
            st_item = QTableWidgetItem(status)
            self.table.setItem(r, 3, st_item)
        else:
            if st_item.text() != status:
                st_item.setText(status)
            st_item.setForeground(QColor(color))
        item0 = self.table.item(r, 0)
        if item0 is not None:
            item0.setData(Qt.UserRole, t["task_id"])

    def _rebuild_table(self) -> None:
        scroll = self.table.verticalScrollBar().value()
        rows = [self.tasks[tid] for tid in self._order if self._visible(self.tasks[tid])]
        self.table.setRowCount(len(rows))
        self._row_index = {}
        for r, t in enumerate(rows):
            self._row_index[t["task_id"]] = r
            # 先建空 item 再填，避免 _fill_row_cells 里逐格建 item 的开销
            for c in range(7):
                if self.table.item(r, c) is None:
                    self.table.setItem(r, c, QTableWidgetItem(""))
            self._fill_row_cells(r, t)
        self.table.verticalScrollBar().setValue(scroll)

    def _rebuild_summary_view(self) -> None:
        rows = self.summary_rows()
        self.summary_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            failed = row["failed"] > 0
            color = QColor("#D1242F") if failed else QColor("")
            cells = [
                row["device"],
                str(row["success"]),
                str(row["failed"]),
                str(row["pushed"]),
                "、".join(row["missing"]) if row["missing"] else "—",
            ]
            for c, v in enumerate(cells):
                item = QTableWidgetItem(v)
                if failed and c in (0, 2, 4):
                    item.setForeground(color)
                self.summary_table.setItem(r, c, item)

    def _copy_remote_path(self) -> None:
        t = self.tasks.get(self._detail_task_id or "")
        if not t:
            return
        path = t.get("remote_path") or ""
        if path:
            QApplication.clipboard().setText(path)
            self.detail_remote.setText(f"设备上位置：{path}（已复制）")

    def _on_row_context_menu(self, pos) -> None:
        """P1-4：结果行右键菜单“跳过这一项”。只对 PENDING/RUNNING 行启用；
        已终态的行没有可跳过的东西，菜单项置灰。"""
        item = self.table.itemAt(pos)
        if item is None:
            return
        tid_item = self.table.item(item.row(), 0)
        if tid_item is None:
            return
        tid = tid_item.data(Qt.UserRole)
        t = self.tasks.get(tid)
        if t is None:
            return
        menu = QMenu(self.table)
        act = menu.addAction("跳过这一项")
        act.setEnabled(t.get("status") in ("PENDING", "RUNNING"))
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is act:
            self.skip_one_requested.emit(tid)

    def _on_action_clicked(self) -> None:
        if self._detail_task_id and self._detail_action:
            self.action_requested.emit(self._detail_task_id, self._detail_action)

    def _on_row_clicked(self, row: int, col: int) -> None:
        # F-S3：点“设备上位置”列直接复制路径
        if col == COL_REMOTE:
            item = self.table.item(row, COL_REMOTE)
            if item is not None and item.text():
                QApplication.clipboard().setText(item.text())
                tid_item = self.table.item(row, 0)
                if tid_item is not None:
                    self._detail_task_id = tid_item.data(Qt.UserRole)
                    self._show_detail(self._detail_task_id)
                    t = self.tasks.get(self._detail_task_id or "")
                    if t:
                        self.detail_remote.setText(
                            f"设备上位置：{item.text()}（已复制）")
                return
        item = self.table.item(row, 0)
        if item is None:
            return
        self._show_detail(item.data(Qt.UserRole))

    def _show_detail(self, tid: str | None) -> None:
        if not tid:
            return
        t = self.tasks.get(tid)
        if t is None:
            return
        self._detail_task_id = tid
        status = t.get("status")
        self.detail_verify.setText("")
        self.detail_code.setText("")
        if status == "FAILED":
            reason, nxt = translate(t.get("raw") or t.get("message", ""),
                                    t.get("mode", "ADB"))
            self.detail_reason.setText(f"✗ {reason}")
            self.detail_next.setText(f"下一步：{nxt}")
            code = failure_code(t.get("raw") or t.get("message", ""))
            self.detail_code.setText(f"原因码：Failure [{code}]" if code else "")
            self.detail_remote.setText("")
            self.raw_toggle.setVisible(True)
            self.raw_text.setPlainText(t.get("raw") or t.get("message", ""))
            self.retry_one_btn.setVisible(True)
            self.switch_ftp_btn.setVisible(t.get("mode") == "ADB")
            # M6：失败行给“卸载旧版再装”（签名冲突/降级被拒最常用，其余失败也可用）
            self.uninstall_btn.setVisible(t.get("mode") == "ADB")
            # P2-13：一键动作按钮（errors.py 的 action/action_label，
            # 有哪类给哪类；无推荐动作时隐藏）
            action, label = failure_action(
                t.get("raw") or t.get("message", ""), t.get("mode", "ADB"))
            self._detail_action = action
            if action and action != "none" and label:
                self.action_btn.setText(label)
                self.action_btn.setVisible(True)
            else:
                self.action_btn.setVisible(False)
        elif status == "PUSHED":
            self.detail_reason.setText("✓ 已送达，待手动安装")
            self.detail_next.setText("下一步：请在设备上打开 MT 管理器，找到 APK 手动点安装。")
            self.detail_remote.setText(
                f"设备上位置：{t.get('remote_path') or '（未知）'}（点一下复制路径）"
                if t.get("remote_path") else "")
            self.raw_toggle.setVisible(False)
            self.raw_text.hide()
            self.retry_one_btn.setVisible(False)
            self.switch_ftp_btn.setVisible(False)
            self.uninstall_btn.setVisible(False)
            self.action_btn.setVisible(False)
        elif status == "SUCCESS":
            self.detail_reason.setText("✓ 已安装")
            self.detail_next.setText("")
            verify = t.get("verify")
            if verify == "VERIFIED":
                self.detail_verify.setText(
                    f"装后验证：已验证（设备上版本 {t.get('installed_version') or '与要装的一致'}）")
            elif verify == "MISMATCH":
                self.detail_verify.setText(
                    f"装后验证：版本不符（设备上是 {t.get('installed_version') or '别的版本'}，请核对）")
            elif verify == "UNVERIFIED":
                self.detail_verify.setText("装后验证：无法验证（查不到设备上版本，设备可能已断开）")
            else:
                self.detail_verify.setText("装后验证：核对中…")
            self.detail_remote.setText("")
            self.raw_toggle.setVisible(False)
            self.raw_text.hide()
            self.retry_one_btn.setVisible(False)
            self.switch_ftp_btn.setVisible(False)
            self.uninstall_btn.setVisible(False)
            self.action_btn.setVisible(False)
        else:
            self.detail.hide()
            return
        self.detail.show()

    def _on_raw_toggle(self, checked: bool) -> None:
        self.raw_text.setVisible(checked)
        self.raw_toggle.setText("收起 adb 原文 ▾" if checked else "查看 adb 原文 ▸")
