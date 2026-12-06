"""APK 区：后台逐个解析元数据（UX M4/M5/M12）。

- 解析中显示“解析中…”，失败标“无法解析”；显示应用名+版本号、包名、大小。
- 同包名多版本：旧版置灰提示“已有更新版本 vX（本列表）”。
- 重复添加提示“已在列表中”；全窗口拖拽由主窗口接管，本列表也接受 drop。
- Ctrl+A / Delete / Space / Ctrl+F 由主窗口按焦点分发。
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from . import core_adapter as core
from .dialogs import ApkDetailsDialog
from ..apk.splits import APK_ADD_EXTENSIONS

EMPTY_APK = "把 APK 文件或文件夹拖到这里，也可以点‘添加文件’。支持一次添加多个。"


@lru_cache(maxsize=128)
def _placeholder_pixmap() -> QPixmap:
    """无图标时的默认占位（32px，灰底 + APK 字样），只生成一次。"""
    pm = QPixmap(32, 32)
    pm.fill(QColor("#E5E7EB"))
    p = QPainter(pm)
    p.setPen(QColor("#6B7280"))
    p.drawText(pm.rect(), Qt.AlignCenter, "APK")
    p.end()
    return pm


@lru_cache(maxsize=256)
def _icon_pixmap(icon_bytes: bytes | None) -> QPixmap:
    """M7：icon_bytes -> 32px 图标；解析失败/无图标用默认占位，不阻塞列表。

    图标是 PNG/WebP 混合，QPixmap.loadFromData 统一处理；解码后缓存，
    列表重建不再重复解码。
    """
    if icon_bytes:
        pm = QPixmap()
        if pm.loadFromData(icon_bytes) and not pm.isNull():
            return pm.scaled(32, 32, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return _placeholder_pixmap()


class _ApkRow(QWidget):
    def __init__(self, path: str, info=None, checked: bool = True,
                 grey_note: str = "", compare_html: str = "",
                 show_skip_button: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.path = path
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)
        self.checkbox = QCheckBox()
        self.checkbox.setChecked(checked)
        self.checkbox.setMinimumSize(22, 22)
        layout.addWidget(self.checkbox, 0, Qt.AlignTop)
        # M7：图标（32px，左列），无图标显示默认占位
        self.icon_lbl = QLabel()
        self.icon_lbl.setPixmap(_icon_pixmap(
            info.icon_bytes if info is not None else None))
        self.icon_lbl.setFixedSize(32, 32)
        layout.addWidget(self.icon_lbl, 0, Qt.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(1)
        name = Path(path).name
        if info is not None and info.parse_status in ("OK", "PARTIAL"):
            title = (info.app_name or name)
            if info.version_name:
                title += f" {info.version_name}"
            sub = (f"{info.package_name or '包名未知'} · "
                   f"{core.format_size(info.file_size)}"
                   + (f" · 最低 Android {info.min_sdk}" if info.min_sdk else ""))
            # M8：分包行打标记
            if info.is_split:
                sub += f" · 分包（.{info.split_kind or 'apks'}）"
        elif info is not None and info.parse_status == "FAILED":
            title = name
            sub = f"无法解析 · {core.format_size(info.file_size)}"
            if info.is_split:
                sub += f" · 分包（.{info.split_kind or 'apks'}）"
        else:  # 解析中
            title = name
            sub = "解析中…"
        title_lbl = QLabel(title)
        title_lbl.setStyleSheet("font-weight: bold;")
        text.addWidget(title_lbl)
        sub_lbl = QLabel(sub)
        sub_lbl.setObjectName("subLabel")
        text.addWidget(sub_lbl)
        # M4：设备上已装版本对比（升级绿/相同灰/降级红，HTML 着色）
        if compare_html:
            cmp_lbl = QLabel(compare_html)
            cmp_lbl.setWordWrap(True)
            cmp_lbl.setTextFormat(Qt.RichText)
            text.addWidget(cmp_lbl)
        if grey_note:
            note_lbl = QLabel(grey_note)
            note_lbl.setStyleSheet("color: #E8590C; font-size: 12px;")
            text.addWidget(note_lbl)
        elif info is not None and info.is_split:
            # M8/P2-7：分包提示行（不拦安装，装时缺 bundletool 会在结果里明说）；
            # 下载链接做成可点的。
            note_lbl = QLabel(
                "分包文件，需 bundletool 才能安装（"
                "<a href=\"https://github.com/google/bundletool/releases\">"
                "下载 bundletool</a>）")
            note_lbl.setTextFormat(Qt.RichText)
            note_lbl.setOpenExternalLinks(True)
            note_lbl.setStyleSheet("color: #E8590C; font-size: 12px;")
            text.addWidget(note_lbl)
        elif info is not None and info.parse_status == "FAILED":
            note_lbl = QLabel(info.parse_error or "无法解析 APK 信息（仍可安装）")
            note_lbl.setObjectName("hintLabel")
            text.addWidget(note_lbl)
        file_lbl = QLabel(path)
        file_lbl.setObjectName("hintLabel")
        text.addWidget(file_lbl)
        layout.addLayout(text, 1)
        side = QVBoxLayout()
        side.setSpacing(4)
        size_lbl = QLabel(core.format_size(info.file_size) if info else "—")
        size_lbl.setObjectName("subLabel")
        side.addWidget(size_lbl, 0, Qt.AlignTop)
        # M4：相同版本一键“跳过已是最新”（只在有设备已是该版本时出现）
        self.skip_btn = QPushButton("跳过已是最新")
        self.skip_btn.setObjectName("smallButton")
        self.skip_btn.setVisible(show_skip_button)
        side.addWidget(self.skip_btn)
        side.addStretch()
        layout.addLayout(side)
        if grey_note:
            self.setStyleSheet("color: #8A8A8A;")


class ApkListPanel(QFrame):
    add_files_requested = Signal()
    add_folder_requested = Signal()
    selection_changed = Signal()
    duplicate_noticed = Signal(str)  # 已在列表中
    remove_requested = Signal(list)  # paths
    undo_available = Signal(str, object)  # (message, undo_callable_payload)
    skip_up_to_date_requested = Signal(str, object)  # M4：(包名, 版本码)
    clear_skips_requested = Signal()  # M4：清除“跳过已是最新”的记录
    # M5：APK 组——“添加一组”发组名（主窗口接线后调 v6_compat.resolve 后加进来），
    # “管理组…”打开组管理弹窗。
    add_group_requested = Signal(str)
    manage_groups_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("panel")
        self.items: dict[str, dict] = {}  # path -> {info|None, checked}
        self._order: list[str] = []
        self._parse_worker = None
        self._parse_thread = None
        # M4：{包名: {设备 id: (设备上 versionName, versionCode)}}
        self.installed_map: dict[str, dict[str, tuple]] = {}
        self.installed_device_names: dict[str, str] = {}
        self.installed_device_ids: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        head = QHBoxLayout()
        title = QLabel("② APK")
        title.setObjectName("stepLabel")
        title.setProperty("state", "todo")
        head.addWidget(title)
        head.addStretch()
        self.count_lbl = QLabel("已选 0 / 共 0 个 · 合计 0 B")
        self.count_lbl.setObjectName("countLabel")
        head.addWidget(self.count_lbl)
        root.addLayout(head)
        sub = QLabel("应用名 + 版本号为准，文件名只作参考")
        sub.setObjectName("subLabel")
        root.addWidget(sub)

        toolbar = QHBoxLayout()
        add_f = QPushButton("添加文件")
        add_f.clicked.connect(self.add_files_requested.emit)
        toolbar.addWidget(add_f)
        add_d = QPushButton("添加文件夹")
        add_d.clicked.connect(self.add_folder_requested.emit)
        toolbar.addWidget(add_d)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setObjectName("smallButton")
        self.select_all_btn.clicked.connect(lambda: self._set_all(True))
        toolbar.addWidget(self.select_all_btn)
        self.invert_btn = QPushButton("反选")
        self.invert_btn.setObjectName("smallButton")
        self.invert_btn.clicked.connect(lambda: self._set_all(None))
        toolbar.addWidget(self.invert_btn)
        self.remove_btn = QPushButton("移除选中")
        self.remove_btn.setObjectName("smallButton")
        self.remove_btn.clicked.connect(self._remove_checked)
        toolbar.addWidget(self.remove_btn)
        # M7：详情按钮（与双击行等价，二选一都可用；入口写在按钮文案旁的提示里）
        self.details_btn = QPushButton("详情")
        self.details_btn.setObjectName("smallButton")
        self.details_btn.setToolTip("查看选中 APK 的详情（双击行也可以）")
        self.details_btn.clicked.connect(self._show_details_for_current)
        toolbar.addWidget(self.details_btn)
        self.clear_skips_btn = QPushButton("清除跳过（0）")
        self.clear_skips_btn.setObjectName("smallButton")
        self.clear_skips_btn.clicked.connect(self.clear_skips_requested.emit)
        self.clear_skips_btn.hide()
        toolbar.addWidget(self.clear_skips_btn)
        toolbar.addStretch()
        root.addLayout(toolbar)

        # M5：APK 组操作行（APK 列表旁：一键加一组、组增删改进管理弹窗）。
        group_row = QHBoxLayout()
        group_row.addWidget(QLabel("组"))
        self.group_combo = QComboBox()
        self.group_combo.setMinimumWidth(150)
        self.group_combo.setToolTip("选一个 APK 组，一键把整组加进列表")
        group_row.addWidget(self.group_combo, 1)
        self.add_group_btn = QPushButton("添加一组")
        self.add_group_btn.setObjectName("smallButton")
        self.add_group_btn.setToolTip("把选中的组整组加进 APK 列表")
        self.add_group_btn.clicked.connect(self._on_add_group_clicked)
        group_row.addWidget(self.add_group_btn)
        self.manage_groups_btn = QPushButton("管理组…")
        self.manage_groups_btn.setObjectName("smallButton")
        self.manage_groups_btn.setToolTip("新建 / 改名 / 删除组，给组里加 APK、从组里移除 APK")
        self.manage_groups_btn.clicked.connect(self.manage_groups_requested.emit)
        group_row.addWidget(self.manage_groups_btn)
        root.addLayout(group_row)
        self.refresh_group_combo()

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索 APK…（Ctrl+F）")
        self.search_edit.textChanged.connect(self._rebuild)
        root.addWidget(self.search_edit)

        self.list = QListWidget()
        self.list.itemClicked.connect(self._on_item_clicked)
        # M7：双击行打开 APK 详情弹窗（与工具栏“详情”按钮等价）
        self.list.itemDoubleClicked.connect(self._on_item_double_clicked)
        root.addWidget(self.list, 1)

        self.empty_lbl = QLabel(EMPTY_APK)
        self.empty_lbl.setObjectName("emptyLabel")
        self.empty_lbl.setWordWrap(True)
        root.addWidget(self.empty_lbl)

        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("hintLabel")
        self.status_lbl.hide()
        root.addWidget(self.status_lbl)

    # -- 对外接口 ------------------------------------------------------------
    def refresh_group_combo(self) -> None:
        """M5：刷新组下拉（管理弹窗改完组后主窗口调一次）。"""
        try:
            from . import v6_compat as _v6
            names = _v6.list_apk_groups()
        except Exception:
            names = []
        cur = self.group_combo.currentText()
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        for n in names:
            self.group_combo.addItem(n)
        self.group_combo.blockSignals(False)
        if cur in names:
            self.group_combo.setCurrentText(cur)
        self.add_group_btn.setEnabled(bool(names))

    def _on_add_group_clicked(self) -> None:
        name = self.group_combo.currentText().strip()
        if name:
            self.add_group_requested.emit(name)

    def add_group_paths(self, group: str) -> tuple[int, list[str]]:
        """M5：一键加一组。返回 (新增数, 找不着的文件列表)——组内 APK 文件
        挪走后标红不静默跳过：找不着的进列表标红行（见 _rebuild），
        同时返回给调用方写状态栏。"""
        from . import v6_compat as _v6
        search_dirs = [str(Path(p).parent) for p in self._order
                       if Path(p).exists()]
        resolved = _v6.resolve_group_files(group, search_dirs)
        found = [r["path"] for r in resolved if r.get("found")]
        missing = [r["path"] for r in resolved if not r.get("found")]
        added, _, _ = self.add_paths(found)
        for p in missing:
            # 挪走的文件也进列表（标红行），不静默跳过；开始前预检会拦住。
            norm = str(Path(p).resolve()) if Path(p).exists() else p
            if norm not in self.items:
                self.items[norm] = {"info": None, "checked": False}
                self._order.append(norm)
        if missing:
            self._rebuild()
            self._update_count()
        return added, missing

    def add_paths(self, paths: list[str]) -> tuple[int, int, int]:
        """返回 (新增, 已在列表中, 忽略的非 APK)。解析在后台逐个做。"""
        added, dup, ignored = 0, 0, 0
        new_paths: list[str] = []
        for p in paths:
            # M8：分包容器（.apks/.xapk/.apkm）与普通 .apk 一起接受
            if not p.lower().endswith(APK_ADD_EXTENSIONS):
                ignored += 1
                continue
            norm = str(Path(p).resolve()) if Path(p).exists() else p
            if norm in self.items:
                dup += 1
                self.duplicate_noticed.emit("已在列表中")
                continue
            if not Path(p).exists():
                ignored += 1
                continue
            self.items[norm] = {"info": None, "checked": True}
            self._order.append(norm)
            new_paths.append(norm)
            added += 1
        if new_paths:
            self._rebuild()
            self._start_parse(new_paths)
        self._update_count()
        return added, dup, ignored

    def _info_or_placeholder(self, p: str):
        info = self.items[p]["info"]
        if info is None:
            info = core.ApkInfo(
                path=p, file_name=Path(p).name,
                file_size=Path(p).stat().st_size if Path(p).exists() else 0)
            self.items[p]["info"] = info
        return info

    def selected_apks(self) -> list:
        """返回勾选的 ApkInfo，并把 is_selected 同步回模型（核心 build_tasks 靠它过滤）。"""
        out = []
        for p in self._order:
            if p in self.items:
                info = self._info_or_placeholder(p)
                info.is_selected = self.items[p]["checked"]
                if info.is_selected:
                    out.append(info)
        return out

    def all_apks(self) -> list:
        return [self._info_or_placeholder(p) for p in self._order if p in self.items]

    def selected_count(self) -> int:
        return sum(1 for p in self._order
                   if p in self.items and self.items[p]["checked"])

    def total_count(self) -> int:
        return len(self._order)

    def total_size(self) -> int:
        total = 0
        for p in self._order:
            info = self.items[p]["info"]
            total += info.file_size if info else (Path(p).stat().st_size if Path(p).exists() else 0)
        return total

    def set_status(self, text: str) -> None:
        self.status_lbl.setVisible(bool(text))
        self.status_lbl.setText(text)

    def set_skip_count(self, n: int) -> None:
        """M4：当前“跳过已是最新”的任务对数；0 则隐藏清除按钮。"""
        self.clear_skips_btn.setVisible(n > 0)
        if n > 0:
            self.clear_skips_btn.setText(f"清除跳过（{n}）")

    def set_installed_versions(self, mapping: dict, device_names: dict,
                               device_ids: list) -> None:
        """M4：主窗口后台查到的已装版本。mapping={包名:{设备id:(verName,verCode)}}。"""
        self.installed_map = mapping or {}
        self.installed_device_names = device_names or {}
        self.installed_device_ids = list(device_ids or [])
        self._rebuild()

    def _compare_for(self, info) -> tuple[str, bool]:
        """M4：返回 (对比行 HTML, 是否有设备已是该版本)。

        升级绿 / 相同灰 / 降级红 / 未安装灰 / 未知灰。
        """
        if info is None or not info.package_name:
            return "", False
        per_device = self.installed_map.get(info.package_name, {})
        if not per_device and not self.installed_device_ids:
            return "", False
        parts: list[str] = []
        has_same = False
        want = info.version_name or (
            f"v{info.version_code}" if info.version_code is not None else "未知版本")
        for did in self.installed_device_ids:
            name = self.installed_device_names.get(did, did)
            got = per_device.get(did)
            if got is None:
                parts.append(f"<span style='color:#8A8A8A'>{name}：未安装</span>")
                continue
            got_name, got_code = got
            if got_name is None and got_code is None:
                parts.append(f"<span style='color:#8A8A8A'>{name}：未知</span>")
                continue
            got_txt = got_name or (f"v{got_code}" if got_code is not None else "未知版本")
            if info.version_code is not None and got_code is not None:
                if got_code < info.version_code:
                    parts.append(
                        f"<span style='color:#2EA043'>{name}：设备上 {got_txt} → 要装 {want}（升级）</span>")
                elif got_code == info.version_code:
                    has_same = True
                    parts.append(
                        f"<span style='color:#8A8A8A'>{name}：已是 {got_txt}</span>")
                else:
                    parts.append(
                        f"<span style='color:#D1242F'>{name}：设备上 {got_txt} → 要装 {want}（降级）</span>")
            else:
                if got_name == info.version_name:
                    has_same = True
                    parts.append(
                        f"<span style='color:#8A8A8A'>{name}：已是 {got_txt}</span>")
                else:
                    parts.append(f"<span>{name}：设备上 {got_txt} → 要装 {want}</span>")
        return " · ".join(parts), has_same

    def remove_paths(self, paths: list[str]) -> None:
        removed = []
        for p in paths:
            if p in self.items:
                removed.append((p, self.items.pop(p)))
                self._order.remove(p)
        if removed:
            self._rebuild()
            self._update_count()
            self.undo_available.emit(
                f"已移除 {len(removed)} 个 APK", removed)

    def restore_removed(self, removed: list) -> None:
        for p, entry in removed:
            if p not in self.items:
                self.items[p] = entry
                self._order.append(p)
        self._rebuild()
        self._update_count()

    def clear_all(self) -> None:
        self.items.clear()
        self._order.clear()
        self._rebuild()
        self._update_count()

    def select_all(self, value: bool | None = True) -> None:
        self._set_all(value)

    def toggle_focused(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        widget = self.list.itemWidget(item)
        if widget is not None:
            widget.checkbox.setChecked(not widget.checkbox.isChecked())

    def delete_selected_rows(self) -> None:
        """P1-10：Delete 键只删当前选中的行；无选中行时直接 return，
        绝不改删勾选行（v4-features S12 的验收要求）。"""
        rows = [self.list.itemWidget(it).path for it in self.list.selectedItems()
                if self.list.itemWidget(it) is not None]
        if not rows:
            return
        self.remove_paths(rows)

    # -- 内部 ----------------------------------------------------------------
    def _start_parse(self, paths: list[str]) -> None:
        from .workers import ApkParseWorker, run_in_thread
        if self._parse_thread is not None and self._parse_thread.isRunning():
            # 已有解析在跑：把新路径追加进队列，等它跑完再起一轮
            self._pending_parse = getattr(self, "_pending_parse", []) + paths
            return
        self._pending_parse = []
        worker = ApkParseWorker(paths)
        worker.parsed.connect(self._on_parsed)
        worker.finished.connect(self._on_parse_finished)
        self._parse_worker = worker
        thread = run_in_thread(worker)
        # 引用只在 thread.finished（线程真正停了）之后清——
        # 在 worker.finished 里清会删掉仍在运行的 QThread，导致 Qt abort
        thread.finished.connect(lambda t=thread: self._clear_parse_thread(t))
        self._parse_thread = thread

    def _clear_parse_thread(self, thread) -> None:
        if self._parse_thread is thread:
            self._parse_thread = None

    def _on_parsed(self, payload: dict) -> None:
        path, info = payload["path"], payload["info"]
        if path in self.items:
            self.items[path]["info"] = info
            self._rebuild()
            self._update_count()

    def _on_parse_finished(self) -> None:
        pending = getattr(self, "_pending_parse", [])
        if pending:
            self._pending_parse = []
            self._start_parse(pending)

    def _set_all(self, value: bool | None) -> None:
        if value is None:
            for p in self._order:
                self.items[p]["checked"] = not self.items[p]["checked"]
        else:
            for p in self._order:
                self.items[p]["checked"] = value
        self._rebuild()
        self._update_count()
        self.selection_changed.emit()

    def _remove_checked(self) -> None:
        self.remove_paths([p for p in self._order if self.items[p]["checked"]])

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        widget = self.list.itemWidget(item)
        if widget is None:
            return
        widget.checkbox.setChecked(not widget.checkbox.isChecked())

    # -- M7 APK 详情 ---------------------------------------------------------
    def _show_details(self, path: str) -> None:
        """打开指定 APK 的详情弹窗。解析中（info 为 None）时用占位信息打开，
        8 项里未知项显示“未知”/“签名未知”，不阻塞。"""
        if path not in self.items:
            return
        info = self._info_or_placeholder(path)
        dlg = ApkDetailsDialog(self, info)
        dlg.exec()

    def _show_details_for_current(self) -> None:
        """工具栏“详情”按钮：对当前行打开详情；无选中行时状态栏提示。"""
        item = self.list.currentItem()
        if item is None:
            self.set_status("请先点选一个 APK，再点“详情”（或双击该行）。")
            return
        widget = self.list.itemWidget(item)
        if widget is not None:
            self._show_details(widget.path)

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        widget = self.list.itemWidget(item)
        if widget is not None:
            self._show_details(widget.path)

    def _on_checkbox(self, path: str, checked: bool) -> None:
        if path in self.items:
            self.items[path]["checked"] = checked
            self._update_count()
            self.selection_changed.emit()

    def _update_count(self) -> None:
        self.count_lbl.setText(
            f"已选 {self.selected_count()} / 共 {self.total_count()} 个 · "
            f"合计 {core.format_size(self.total_size())}")

    def _grey_notes(self) -> dict[str, str]:
        """同包名多版本：旧版置灰提示。返回 {path: note}。"""
        by_pkg: dict[str, list] = {}
        for p in self._order:
            info = self.items[p]["info"]
            if info and info.package_name and info.version_code is not None:
                by_pkg.setdefault(info.package_name, []).append((info.version_code, p, info))
        notes: dict[str, str] = {}
        for pkg, lst in by_pkg.items():
            if len(lst) < 2:
                continue
            newest = max(v for v, _, _ in lst)
            for v, p, info in lst:
                if v < newest:
                    # P2-6：最新版无 version_name 时回落到 version_code 或“未知版本”，不写 vNone
                    newer_info = next(i for vv, _, i in lst if vv == newest)
                    newer = newer_info.version_name or (
                        f"v{newer_info.version_code}"
                        if newer_info.version_code is not None else "未知版本")
                    notes[p] = f"已有更新版本 {newer}（本列表），此版本已置灰"
        return notes

    def _rebuild(self) -> None:
        scroll = self.list.verticalScrollBar().value()
        query = self.search_edit.text().strip().lower()
        notes = self._grey_notes()
        self.list.clear()
        visible = 0
        for p in self._order:
            entry = self.items[p]
            info = entry["info"]
            if info is None:  # 解析中：只有文件名可搜
                hay = Path(p).name.lower()
            else:
                hay = f"{(info.app_name or '')} {(info.package_name or '')} {Path(p).name}".lower()
            if query and query not in hay:
                continue
            visible += 1
            compare_html, has_same = self._compare_for(info)
            # M5：组内 APK 文件挪走后标红不静默跳过（文件不存在即标红行）。
            note = notes.get(p, "")
            if not Path(p).exists():
                note = "⚠ 文件已移走（不在原路径），请把文件移回来或从列表移除"
            row = _ApkRow(p, info, entry["checked"], note,
                          compare_html, has_same)
            li = QListWidgetItem(self.list)
            li.setSizeHint(row.sizeHint())
            self.list.addItem(li)
            self.list.setItemWidget(li, row)
            row.checkbox.stateChanged.connect(
                lambda _s, path=p: self._on_checkbox(path, _s == 2))
            row.skip_btn.clicked.connect(
                lambda _c=False, pkg=info.package_name if info else None,
                vc=info.version_code if info else None:
                self.skip_up_to_date_requested.emit(pkg, vc) if pkg else None)
        self.empty_lbl.setVisible(visible == 0)
        self.list.verticalScrollBar().setValue(scroll)
