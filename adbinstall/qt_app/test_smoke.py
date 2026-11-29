"""Qt 界面 offscreen 冒烟测试（QT_QPA_PLATFORM=offscreen）。

覆盖：启动不崩、ADB 不可用引导、模式切换三处联动、主题切换、
主按钮数字文案与禁用原因、APK 添加/去重/解析、结果表与仅重试失败项、
错误翻译、FTP“已送达”文案、扫描网段校验。
运行：QT_QPA_PLATFORM=offscreen python -m pytest adbinstall/qt_app/test_smoke.py -v
"""
import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from adbinstall.qt_app import core_adapter as core  # noqa: E402
from adbinstall.qt_app.error_translation import translate  # noqa: E402
from adbinstall.qt_app.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication(sys.argv)
    yield a


@pytest.fixture()
def win(app, qtbot=None):
    # 测试用真实设置文件：先把模式/主题/adb 路径复位，避免上次运行的持久化互相污染
    # （adb_path 必须复位：E2E 测试及调试脚本会把它指向假 adb）
    core.settings.set("install_mode", "adb")
    core.settings.set("theme", "light")
    core.settings.set("dont_show_ftp_warning", True)
    core.settings.set("adb_path", None)
    core.settings.save()
    w = MainWindow()
    w.show()
    yield w
    w.close()


def _pump(ms=300):
    from PySide6.QtCore import QCoreApplication
    end = time.time() + ms / 1000.0
    while time.time() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)


def _fake_device(i=1):
    from adbinstall.models import ConnectionType, DeviceStatus
    return core.DeviceInfo(
        id=f"R5C000{i}", connection_type=ConnectionType.USB, manufacturer="Xiaomi",
        model="小米 14", android_version="14", sdk_level=34,
        wifi_ip="192.168.101.23", is_online=True, is_selected=True,
        status=DeviceStatus.ONLINE)


def _fake_apk(path="/tmp/fake-test.apk"):
    from adbinstall.models import ParseStatus
    return core.ApkInfo(path=path, file_name="fake-test.apk", file_size=1024,
                        package_name="com.example.test", app_name="测试应用",
                        version_name="1.0", version_code=1, parse_status=ParseStatus.OK)


def test_starts_without_adb(win):
    assert win.isVisible()
    assert "ADB 批量安装工具" in win.windowTitle()
    _pump(500)
    # 本机无 adb：徽章必须显示不可用（不得崩溃、不得显示“可用”）
    assert "不可用" in win.adb_badge.text() or "检测中" in win.adb_badge.text()
    # 空状态文案原样（UX §4.4）
    assert "还没有设备" in win.device_panel.empty_lbl.text()
    assert "把 APK 文件或文件夹拖到这里" in win.apk_panel.empty_lbl.text()


def test_start_button_disabled_reason(win):
    win._update_start_button()
    assert not win.start_btn.isEnabled()
    assert "设备" in win.start_reason.text() or "APK" in win.start_reason.text()


def test_mode_switch_links_three_places(win):
    win.device_panel.set_devices([_fake_device()])
    win.apk_panel.items["/tmp/fake-test.apk"] = {"info": _fake_apk(), "checked": True}
    win.apk_panel._order.append("/tmp/fake-test.apk")
    win.apk_panel._rebuild()
    win._on_selection_changed()
    assert "3 台" not in win.start_btn.text()
    assert win.start_btn.isEnabled() or "ADB 不可用" in win.start_reason.text()
    # ADB 模式下 adb 不可用会禁用；先把 adb_ok 置 True 模拟有 adb，测文案联动
    win.adb_ok = True
    win._update_start_button()
    assert win.start_btn.text().startswith("开始安装")
    assert "1 台 × 1 个包 = 1 次安装" in win.start_btn.text()
    core.settings.set("dont_show_ftp_warning", True)
    win.set_mode("ftp")
    # 切 FTP 后 ADB 设备不带过去，需重新选 FTP 设备（UX §5.2）
    assert win.start_btn.text().startswith("开始传包")
    assert not win.start_btn.isEnabled()
    assert "设备" in win.start_reason.text()
    assert win.device_panel.title_lbl.text().startswith("① FTP 设备")
    assert "MT 管理器" in win.mode_card_lbl.text()
    assert win.property("ftpMode") == "true"
    # 加一台 FTP 设备后，传包文案带数字
    win.device_panel.set_ftp_devices([{
        "key": "192.168.101.23:2121", "host": "192.168.101.23", "port": 2121,
        "banner": "220 test", "auth_required": False, "nickname": "柜台 1 号",
        "selected": True, "matched_name": "小米 14"}])
    win._on_selection_changed()
    assert "开始传包 · 1 台 × 1 个包 = 1 个文件" in win.start_btn.text()
    win.set_mode("adb")
    assert win.start_btn.text().startswith("开始安装")
    assert win.property("ftpMode") == "false"


def test_theme_switch_no_crash(win):
    from PySide6.QtWidgets import QApplication
    from adbinstall.qt_app import theme
    theme.apply_theme(QApplication.instance(), "dark", win)
    assert QApplication.instance().styleSheet()
    theme.apply_theme(QApplication.instance(), "light", win)
    assert QApplication.instance().styleSheet()
    # 切换后列表仍在
    assert win.device_panel.list is not None


def test_apk_add_duplicate_and_parse(win, tmp_path):
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"PK\x03\x04" + b"\x00" * 100)  # 不是有效 APK：解析应标失败而非崩溃
    added, dup, ignored = win.apk_panel.add_paths([str(apk)])
    assert added == 1
    added2, dup2, _ = win.apk_panel.add_paths([str(apk)])
    assert added2 == 0 and dup2 == 1
    _pump(800)
    info = win.apk_panel.items[str(apk.resolve())]["info"]
    assert info is not None and str(info.parse_status) in ("FAILED", "ParseStatus.FAILED")


def test_error_translation():
    reason, nxt = translate("Failure [INSTALL_FAILED_VERSION_DOWNGRADE]")
    assert "降级" in reason and "允许降级" in nxt
    reason, nxt = translate("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]")
    assert "空间不足" in reason
    reason, nxt = translate("device offline")
    assert "离线" in reason


def test_results_retry_only_failed(win):
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "apk": "微信 8.0.55",
         "mode": "ADB", "status": "SUCCESS", "message": "", "raw": "",
         "duration": 8.2, "remote_path": "", "progress_text": ""},
        {"task_id": "d2|a1|ADB", "device": "红米", "apk": "微信 8.0.55",
         "mode": "ADB", "status": "FAILED",
         "message": "设备上的版本更新，当前不允许降级",
         "raw": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]",
         "duration": 3.1, "remote_path": "", "progress_text": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.retry_failed_btn.isEnabled()
    assert "（1）" in win.results_panel.retry_failed_btn.text()
    assert win.results_panel.failed_task_ids() == ["d2|a1|ADB"]
    # 点失败行展开详情：人话 + 原文折叠 + 改用 FTP 按钮可见
    win.results_panel._on_row_clicked(1, 0)
    assert win.results_panel.detail.isVisible()
    assert "降级" in win.results_panel.detail_reason.text()
    assert win.results_panel.switch_ftp_btn.isVisible()
    # FTP 行绝不写“安装成功”
    rows[1]["status"] = "PUSHED"
    rows[1]["message"] = "已推送到 /sdcard/Download/微信 8.0.55.apk"
    win.results_panel.set_tasks(rows)
    assert "已送达，待手动安装" in win.results_panel.table.item(1, 3).text()
    assert "安装成功" not in win.results_panel.table.item(1, 3).text()


def test_scan_subnet_validation():
    assert len(core.parse_subnet("192.168.101.0/24")) == 254
    assert len(core.parse_subnet("192.168.101.1-254")) == 254
    with pytest.raises(ValueError):
        core.parse_subnet("999.1.1.0/24")
    with pytest.raises(ValueError):
        core.parse_subnet("223.0.0.0/24")  # 公网网段拒绝
    assert core.validate_ip_port("192.168.1.10") == ("192.168.1.10", 5555)
    assert core.validate_ip_port("192.168.1.10:5555") == ("192.168.1.10", 5555)
    assert core.validate_ip_port("not-an-ip") is None


def test_row_click_toggles_selection(win):
    win.device_panel.set_devices([_fake_device(), _fake_device(2)])
    assert win.device_panel.selected_count() == 2
    item = _first_card_item(win.device_panel)
    win.device_panel._on_item_clicked(item)
    assert win.device_panel.selected_count() == 1


def _first_card_item(panel):
    """v4 M4：设备列表第 0 行现在是分组头，卡片从第 1 行起；取第一张卡片。"""
    from adbinstall.qt_app.device_view import _Card
    for i in range(panel.list.count()):
        item = panel.list.item(i)
        if isinstance(panel.list.itemWidget(item), _Card):
            return item
    raise AssertionError("设备列表里没有卡片")


# ---------------------------------------------------------------------------
# 真实核心端到端（假 adb + 真实 APK，复用核心 tests/conftest 的 FAKE_ADB）
# ---------------------------------------------------------------------------
FAKE_ADB = """#!/usr/bin/env python3
import sys, time
args = sys.argv[1:]
def out(s):
    print(s, flush=True)
if args[:1] == ["version"]:
    out("Android Debug Bridge version 1.0.41")
elif args[:1] == ["devices"]:
    out("List of devices attached")
    out("emulator-5554\\tdevice")
    out("R5C123ABC\\tunauthorized")
    out("OFFLINE1\\toffline")
elif args[:1] == ["pair"]:
    out("Enter pairing code")
    line = sys.stdin.readline()
    if line.strip() == "123456":
        out("Successfully paired to 192.168.1.10:37123")
    else:
        out("Failed to pair")
        sys.exit(1)
elif args[:1] == ["mdns"]:
    out("List of mdns services")
    out("Xiaomi 14 Pro\\t_adb-tls-connect._tcp.\\t192.168.1.10:5555")
    out("Xiaomi 14 Pro\\t_adb-tls-pairing._tcp.\\t192.168.1.10:37123")
elif args[:2] == ["-s", "emulator-5554"] and args[2:4] == ["shell", "getprop"]:
    out("[ro.product.model]: [Pixel 8]")
    out("[ro.product.manufacturer]: [Google]")
    out("[ro.build.version.release]: [14]")
    out("[ro.build.version.sdk]: [34]")
elif len(args) >= 3 and args[2] == "install":
    # UI 走真实引擎：adb -s <id> install -r -g <apk>，-r/-g 在 install 之后
    out("Success")
elif args[:1] == ["connect"]:
    out(f"connected to {args[1]}")
else:
    out("ok")
"""

REAL_BBKMUSIC = os.environ.get(
    "ADB_TEST_REAL_BBKMUSIC", "tests/fixtures/bbkmusic.apk")


def _write_fake_adb(tmp_path):
    p = tmp_path / "fake-adb"
    p.write_text(FAKE_ADB)
    p.chmod(0o755)
    return str(p)


def _wait_until(cond, timeout_s=15.0):
    from PySide6.QtCore import QCoreApplication
    end = time.time() + timeout_s
    while time.time() < end:
        QCoreApplication.processEvents()
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def test_fake_adb_refresh_three_states(app, tmp_path):
    """假 adb 刷新：device / unauthorized / offline 三态分别展示（审计 B8）。"""
    fake = _write_fake_adb(tmp_path)
    old = core.settings.get("adb_path")
    core.settings.set("adb_path", fake)
    core.settings.set("install_mode", "adb")
    core.settings.save()
    win = MainWindow()
    win.show()
    try:
        assert _wait_until(lambda: "可用" in win.adb_badge.text(), 10)
        assert _wait_until(lambda: len(win.device_panel.devices) == 3, 10)
        by_id = {d.id: d for d in win.device_panel.devices}
        assert str(by_id["emulator-5554"].status) == "DeviceStatus.ONLINE"
        assert by_id["emulator-5554"].model == "Pixel 8"
        assert str(by_id["R5C123ABC"].status) == "DeviceStatus.UNAUTHORIZED"
        assert str(by_id["OFFLINE1"].status) == "DeviceStatus.OFFLINE"
        # 只有在线那台参与安装计数
        assert len(win._selected_devices()) == 1
    finally:
        win.close()
        core.settings.set("adb_path", old)
        core.settings.save()


def test_fake_adb_install_end_to_end(app, tmp_path):
    """假 adb + 真实 APK：点开始安装 -> 引擎跑完 -> 1 次成功，汇总“全部成功”。"""
    if not os.path.exists(REAL_BBKMUSIC):
        pytest.skip("真实 APK 不存在")
    fake = _write_fake_adb(tmp_path)
    old = core.settings.get("adb_path")
    core.settings.set("adb_path", fake)
    core.settings.set("install_mode", "adb")
    core.settings.save()
    win = MainWindow()
    win.show()
    try:
        assert _wait_until(lambda: len(win.device_panel.devices) == 3, 10)
        added, _, _ = win.apk_panel.add_paths([REAL_BBKMUSIC])
        assert added == 1
        assert _wait_until(
            lambda: win.apk_panel.items[REAL_BBKMUSIC]["info"] is not None
            and str(win.apk_panel.items[REAL_BBKMUSIC]["info"].parse_status)
            in ("OK", "ParseStatus.OK", "PARTIAL", "ParseStatus.PARTIAL"), 15)
        info = win.apk_panel.items[REAL_BBKMUSIC]["info"]
        assert info.package_name == "com.android.bbkmusic"
        assert info.version_name == "10.7.6.0"
        assert info.app_name == "Music"
        win._on_selection_changed()
        assert win.start_btn.isEnabled()
        assert "1 台 × 1 个包 = 1 次安装" in win.start_btn.text()
        win._on_start_clicked()
        assert _wait_until(lambda: not win.running, 15)
        rows = list(win.results_panel.tasks.values())
        assert len(rows) == 1
        assert rows[0]["status"] == "SUCCESS"
        assert "全部完成" in win.results_panel.summary_lbl.text()
        assert "全部成功" in win.results_panel.summary_lbl.text()
    finally:
        win.close()
        core.settings.set("adb_path", old)
        core.settings.save()


def test_mdns_grouping_with_spaces(app, tmp_path):
    """mDNS：实例名含空格（Xiaomi 14 Pro）仍能解析、配对/连接分组（审计 B16）。"""
    fake = _write_fake_adb(tmp_path)
    old = core.settings.get("adb_path")
    core.settings.set("adb_path", fake)
    core.settings.save()
    try:
        groups = core.discover_mdns()
        assert len(groups) == 1
        g = groups[0]
        assert g["ip"] == "192.168.1.10"
        assert g["name"] == "Xiaomi 14 Pro"
        assert g["pair"] == "192.168.1.10:37123"
        assert g["connect"] == "192.168.1.10:5555"
    finally:
        core.settings.set("adb_path", old)
        core.settings.save()


def test_ftp_scan_worker_loopback_no_results(app):
    """FTP 扫描 worker：扫 127.0.0.0/24 应正常结束、0 发现（核心允许回环网段）。"""
    from adbinstall.qt_app.workers import FtpScanWorker, run_in_thread
    from PySide6.QtCore import QCoreApplication
    seen = {"found": [], "finished": False, "progress": []}
    w = FtpScanWorker("127.0.0.0/24", 2121)
    w.found.connect(lambda d: seen["found"].append(d))
    w.progress.connect(lambda s, t, f, e: seen["progress"].append((s, t, f)))
    w.scan_finished.connect(lambda rs: seen.__setitem__("finished", True))
    run_in_thread(w)
    assert _wait_until(lambda: seen["finished"], 30)
    assert seen["found"] == []
    assert seen["progress"], "扫描应至少发一次进度"


# ---------------------------------------------------------------------------
# v3 新增：断开按钮 / 关闭中取消 / 暂停续跑 / 图标渲染 / 汇总视图 /
# 预设打开 / 历史重跑 / 混合按钮文案 / 验证标记 / 导出走核心
# ---------------------------------------------------------------------------

def _fake_wifi_device(i=1):
    from adbinstall.models import ConnectionType, DeviceStatus
    return core.DeviceInfo(
        id=f"192.168.101.2{i}:5555", connection_type=ConnectionType.WIFI,
        manufacturer="Xiaomi", model="小米 14", android_version="14",
        sdk_level=34, wifi_ip=f"192.168.101.2{i}", is_online=True,
        is_selected=True, status=DeviceStatus.ONLINE)


def test_disconnect_button_wired(win, monkeypatch):
    """P0-3：WiFi 卡片“断开”按钮 -> DeviceManager.disconnect -> 刷新列表。"""
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton
    calls = []
    monkeypatch.setattr(core, "disconnect_device",
                        lambda dev: calls.append(dev.id) or True)
    win.device_panel.set_devices([_fake_wifi_device()])
    item = _first_card_item(win.device_panel)
    card = win.device_panel.list.itemWidget(item)
    assert card is not None
    btn = next(b for b in card.findChildren(QPushButton) if b.text() == "断开")
    QTest.mouseClick(btn, Qt.LeftButton)
    assert _wait_until(lambda: len(calls) == 1, 5)
    assert calls[0] == "192.168.101.21:5555"


def test_close_during_install_requests_cancel(win):
    """P0-4：关闭时对 InstallRunner 调 request_cancel()，等线程结束再关闭；
    线程还在跑时拒绝关闭并提示“正在停止…”（不析构运行中的线程）。"""
    from PySide6.QtCore import QThread
    calls = {"cancel": False}

    class StubRunner:
        def request_cancel(self):
            calls["cancel"] = True

    thread = QThread()
    thread.start()
    try:
        win._install_runner = StubRunner()
        win._install_thread = thread
        win.close()
        assert calls["cancel"], "关闭时必须调 request_cancel()，不是 worker.cancel()"
        assert win.isVisible(), "线程还在跑时应拒绝关闭"
        assert "正在停止" in win.statusBar().currentMessage()
        thread.quit()
        assert thread.wait(2000)
        assert _wait_until(lambda: not win.isVisible(), 5)
    finally:
        if thread.isRunning():
            thread.quit()
            thread.wait(2000)
        win._install_runner = None
        win._install_thread = None


def test_pause_resume_toggle(win):
    """M10：主按钮旁“暂停/继续”切换，汇总写“已暂停：已完成 n 个，待继续 m 个”。"""
    from adbinstall.qt_app.workers import InstallRunner
    runner = InstallRunner([], "ADB", {}, bridge=win.bridge)
    win._install_runner = runner
    win.running = True
    win._total = 2
    win._completed = 0
    try:
        win._on_pause_clicked()
        assert runner.paused
        assert win.pause_btn.text() == "继续"
        assert "已暂停：已完成 0 个，待继续 2 个" in win.progress_lbl.text()
        win._on_pause_clicked()
        assert not runner.paused
        assert win.pause_btn.text() == "暂停"
    finally:
        win.running = False
        win._install_runner = None


def test_apk_icon_rendering(win):
    """M7：icon_bytes 渲染 32px 图标；无图标/坏图标显示默认占位，不阻塞列表。"""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QPixmap
    from adbinstall.qt_app.apk_list_view import _ApkRow
    pm = QPixmap(16, 16)
    pm.fill(Qt.red)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    pm.save(buf, "PNG")
    icon_bytes = bytes(buf.data())
    assert icon_bytes
    info = _fake_apk()
    info.icon_bytes = icon_bytes
    row = _ApkRow("/tmp/fake-test.apk", info, True)
    assert row.icon_lbl.pixmap() is not None
    assert not row.icon_lbl.pixmap().isNull()
    assert row.icon_lbl.pixmap().width() == 32
    # 无图标 / 坏图标 -> 占位，不崩
    info2 = _fake_apk()
    row2 = _ApkRow("/tmp/fake-test.apk", info2, True)
    assert row2.icon_lbl.pixmap() is not None
    info3 = _fake_apk()
    info3.icon_bytes = b"not-an-image"
    row3 = _ApkRow("/tmp/fake-test.apk", info3, True)
    assert row3.icon_lbl.pixmap() is not None


def test_summary_view_per_device(win):
    """M8：按设备汇总视图——每台设备一行，失败设备排前面，列出缺了哪个包。"""
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 8.2, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d2|a1|ADB", "device": "红米", "device_id": "d2",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "FAILED",
         "message": "降级被拒", "raw": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]",
         "duration": 3.1, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d2|a2|ADB", "device": "红米", "device_id": "d2",
         "apk": "支付宝 10.6.2", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 5.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    win.results_panel.set_view("summary")
    assert win.results_panel.summary_table.isVisible()
    assert win.results_panel.summary_table.rowCount() == 2
    # 失败设备（红米）排前面
    assert win.results_panel.summary_table.item(0, 0).text() == "红米"
    assert win.results_panel.summary_table.item(0, 2).text() == "1"
    assert "微信 8.0.55" in win.results_panel.summary_table.item(0, 4).text()
    assert win.results_panel.summary_table.item(1, 0).text() == "小米 14"
    win.results_panel.set_view("tasks")
    assert win.results_panel.table.isVisible()


def test_verify_mark_display(win):
    """M1：装后验证标记显示在结果行（已验证/版本不符/无法验证）。"""
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 8.2, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    win.results_panel.set_verify("d1|a1|ADB", "MISMATCH", "8.0.54")
    assert "版本不符" in win.results_panel.table.item(0, 3).text()
    win.results_panel.set_verify("d1|a1|ADB", "VERIFIED", "8.0.55")
    assert "已验证" in win.results_panel.table.item(0, 3).text()
    win.results_panel.set_verify("d1|a1|ADB", "UNVERIFIED", "")
    assert "无法验证" in win.results_panel.table.item(0, 3).text()


def test_results_row_level_update(win):
    """P1-14：update_task 只改行内单元格，不全量重建（行数不变、滚动不丢）。"""
    rows = [
        {"task_id": f"d{i}|a1|ADB", "device": f"设备{i}", "device_id": f"d{i}",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "PENDING", "message": "",
         "raw": "", "duration": None, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""}
        for i in range(1, 4)]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.table.rowCount() == 3
    win.results_panel.update_task("d2|a1|ADB", status="RUNNING",
                                  message="安装中")
    assert win.results_panel.table.rowCount() == 3
    assert "安装中" in win.results_panel.table.item(1, 3).text()
    # 筛选“成功”不藏起 PUSHED 行
    win.results_panel.set_tasks([
        dict(rows[0], status="PUSHED", remote_path="/sdcard/Download/微信.apk")])
    win.results_panel.filter_combo.setCurrentText("成功")
    assert win.results_panel.table.rowCount() == 1
    # 设备上位置列可点复制
    from PySide6.QtWidgets import QApplication
    win.results_panel._on_row_clicked(0, 5)
    assert QApplication.clipboard().text() == "/sdcard/Download/微信.apk"


def test_mixed_mode_button_text(win):
    """M3：混合批次主按钮文案“开始 · 1 台 ADB + 1 台 FTP = 2 次”。"""
    win.adb_ok = True
    win.device_panel.set_devices([_fake_device()])
    win.device_panel.set_ftp_devices([{
        "key": "192.168.101.23:2121", "host": "192.168.101.23", "port": 2121,
        "banner": "220 test", "auth_required": False, "nickname": "柜台 1 号",
        "selected": True, "matched_name": "小米 14"}])
    win.apk_panel.items["/tmp/fake-test.apk"] = {"info": _fake_apk(), "checked": True}
    win.apk_panel._order.append("/tmp/fake-test.apk")
    win.apk_panel._rebuild()
    win.set_mode("mixed")
    assert win.seg_mixed.isChecked()
    assert "开始 · 1 台 ADB + 1 台 FTP = 2 次" in win.start_btn.text()
    assert win.device_panel.title_lbl.text().startswith("① 设备（混合）")


def test_preset_save_open_and_history_rerun(win, tmp_path, monkeypatch):
    """M2/M5：预设保存/打开（缺失项不静默跳过）+ 历史记录/重跑。"""
    from PySide6.QtWidgets import QDialog
    monkeypatch.setattr(core, "PRESETS_PATH", tmp_path / "presets.json")
    monkeypatch.setattr(core, "HISTORY_PATH", tmp_path / "history.json")
    # 存一个预设：设备 R5C0001 + APK com.example.test v1
    win.device_panel.set_devices([_fake_device()])
    win.apk_panel.items["/tmp/fake-test.apk"] = {"info": _fake_apk(), "checked": True}
    win.apk_panel._order.append("/tmp/fake-test.apk")
    win.apk_panel._rebuild()
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QInputDialog.getText",
        lambda *a, **k: ("门店标配", True))
    win._on_save_preset()
    assert len(core.list_presets()) == 1
    assert core.load_preset("门店标配")["devices"][0]["device_id"] == "R5C0001"
    assert core.load_preset("门店标配")["apks"][0]["package_name"] == "com.example.test"
    # 打开预设：设备已不在面板 -> 缺失对话框（mock 接受 -> 移除缺失项并应用）
    win.device_panel.set_devices([])
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.PresetApplyDialog.exec",
        lambda self: QDialog.Accepted)
    preset = core.load_preset("门店标配")
    win._apply_preset(preset)
    assert "已打开预设" in win.preset_status.text()
    # 历史：记一条核心形状记录，列表里能查到；重跑能找回设备与 APK
    apk_file = tmp_path / "real.apk"
    apk_file.write_bytes(b"PK\x03\x04" + b"\x00" * 100)
    import time as _time
    now = _time.time()
    rec = core.record_history({
        "started_at": now - 60, "ended_at": now, "duration": 60.0,
        "mode": "adb", "preset": "", "total": 1,
        "success": 1, "pushed": 0, "failed": 0, "skipped": 0,
        "verified": 0, "mismatch": 0, "unverified": 0, "cancelled": False,
        "by_mode": {},
        "tasks": [{"device_id": "R5C0001", "device_name": "小米 14",
                   "apk_path": str(apk_file), "package": "com.example.test",
                   "version_name": "1.0", "version_code": 1,
                   "mode": "ADB", "status": "SUCCESS", "status_text": "成功",
                   "verification": "UNCHECKED", "installed_version": None,
                   "duration": 8.0, "message": ""}]})
    assert len(core.list_history()) == 1
    from adbinstall.qt_app.dialogs import HistoryDialog
    dlg = HistoryDialog(win)
    assert dlg.table.rowCount() == 1
    # 核心记录没有 devices/apks 列表：设备名从 tasks 行派生，时间是时间戳
    assert dlg.table.item(0, 2).text() == "小米 14"
    assert "-" in dlg.table.item(0, 0).text() and ":" in dlg.table.item(0, 0).text()
    dlg.device_edit.setText("不存在的设备")
    assert dlg.table.rowCount() == 0
    dlg.device_edit.setText("")
    assert dlg.table.rowCount() == 1
    win.device_panel.set_devices([_fake_device()])
    win._rerun_history(rec)
    assert str(apk_file) in win.apk_panel.items
    assert win.device_panel.selected_count() == 1


def test_switch_to_ftp_probes_first(win, monkeypatch):
    """P1-6：“改用 FTP 传包”先探测再填端口/auth，不硬编码 2121/anonymous。"""
    monkeypatch.setattr(
        core, "probe_ftp",
        lambda host, ports=(2121, 21): {"host": host, "port": 2122,
                                        "banner": "220 MT FTP",
                                        "auth_required": True, "rtt_ms": 12})
    dev = _fake_device()
    win.device_panel.set_devices([dev])
    task = core.InstallTask(id="d1|a1|ADB", device=dev, apk=_fake_apk(),
                            mode=core.InstallMode.ADB)
    win._run_tasks = [task]
    win._task_rows = {"d1|a1|ADB": {
        "task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "R5C0001",
        "apk": "测试应用 1.0", "mode": "ADB", "status": "FAILED",
        "message": "降级被拒", "raw": "", "duration": 1.0, "remote_path": "",
        "progress_text": "", "verify": "", "installed_version": ""}}
    win._on_switch_to_ftp("d1|a1|ADB")
    assert _wait_until(
        lambda: any(d["key"] == "192.168.101.23:2122"
                    for d in win.device_panel.ftp_devices), 10)
    ep = next(d for d in win.device_panel.ftp_devices
              if d["key"] == "192.168.101.23:2122")
    assert ep["auth_required"] is True


def test_error_translation_no_raw_leak():
    """P1-10：无匹配返回通用人话，不泄漏英文原文；FTP 规则不再错配 ADB 错误。"""
    from adbinstall.qt_app.error_translation import (
        failure_code, translate, translate_pairing)
    reason, nxt = translate("some totally unknown english gibberish xyz", "ADB")
    assert "xyz" not in reason and "gibberish" not in reason
    # 无匹配：核心设备表的中文兜底 / 安装通用文案均可，只要是人话、不泄漏英文
    assert "安装失败" in reason or "设备" in reason
    # ADB 错误含 timed out 也不应拿到 FTP 文案
    reason, nxt = translate("adb: timed out after 300 seconds", "ADB")
    assert "FTP" not in reason and "安装失败" in reason
    reason, nxt = translate("Connection timed out", "FTP")
    assert "超时" in reason
    assert translate_pairing("weird english pairing blabla") != \
        "配对失败：weird english pairing blabla"
    assert "配对" in translate_pairing("weird english pairing blabla")
    assert failure_code("Failure [INSTALL_FAILED_VERSION_DOWNGRADE]") == \
        "INSTALL_FAILED_VERSION_DOWNGRADE"


def test_export_uses_core_and_settings_global_concurrency(win, tmp_path, monkeypatch):
    """P1-9/P1-8：导出走核心 export；全局并发进设置且不再写死 8。"""
    task = core.InstallTask(id="d1|a1|ADB", device=_fake_device(),
                            apk=_fake_apk(), mode=core.InstallMode.ADB)
    task.status = core.InstallStatus.SUCCESS
    task.message = "安装成功"
    task.raw_output = "Success"
    csv_path = tmp_path / "out.csv"
    core.export_results_csv([task], csv_path)
    assert csv_path.exists()
    assert "小米 14" in csv_path.read_text(encoding="utf-8-sig")
    log_path = tmp_path / "out.txt"
    core.export_results_log([task], log_path)
    text = log_path.read_text(encoding="utf-8")
    assert "adb 原文" in text and "Success" in text
    # 全局并发：设置弹窗里有这一项，保存后 _install_options 不再写死 8
    from adbinstall.qt_app.dialogs import SettingsDialog
    dlg = SettingsDialog(win)
    assert hasattr(dlg, "global_spin")
    dlg.global_spin.setValue(5)
    dlg._save_and_accept()
    assert int(core.settings.get("global_concurrency")) == 5
    opts = core._install_options({"global_concurrency": 5})
    assert opts.global_concurrency == 5
    core.settings.set("global_concurrency", 8)
    core.settings.save()

def test_uninstall_reinstall_failed_row(win, monkeypatch):
    """M6：失败行“卸载旧版再装”——二次确认明写数据丢失，只对这一行生效；
    卸载成功后该行复位待重装，卸载失败不重装。"""
    from PySide6.QtWidgets import QMessageBox
    dev = _fake_device()
    task = core.InstallTask(id="d1|a1|ADB", device=dev, apk=_fake_apk(),
                            mode=core.InstallMode.ADB)
    task.status = core.InstallStatus.FAILED
    task.message = "降级被拒"
    win._run_tasks = [task]
    win._task_rows = {"d1|a1|ADB": {
        "task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "R5C0001",
        "apk": "测试应用 1.0", "mode": "ADB", "status": "FAILED",
        "message": "降级被拒", "raw": "", "duration": 1.0, "remote_path": "",
        "progress_text": "", "verify": "", "installed_version": ""}}
    win.results_panel.set_tasks(list(win._task_rows.values()))
    calls = []
    monkeypatch.setattr(
        core, "uninstall_app",
        lambda device_id, package: calls.append((device_id, package))
        or (True, "Success"))
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.Yes)
    win._on_uninstall_reinstall("d1|a1|ADB")
    assert calls == [("R5C0001", "com.example.test")]
    # 已复位待重装（_retry_task_ids 复位后因无 adb 停在预检，不会真跑）
    assert task.status == core.InstallStatus.PENDING
    assert win._task_rows["d1|a1|ADB"]["status"] == "PENDING"


def test_mixed_batch_engine_parallel(app, tmp_path, monkeypatch):
    """M3：混合批次走核心 BatchEngine——ADB 组与 FTP 组并行，只发一次合并完成；
    汇总 SUCCESS 与 PUSHED/FAILED 分开计。"""
    if not os.path.exists(REAL_BBKMUSIC):
        pytest.skip("真实 APK 不存在")
    monkeypatch.setattr(core, "HISTORY_PATH", tmp_path / "history.json")
    fake = _write_fake_adb(tmp_path)
    old = core.settings.get("adb_path")
    core.settings.set("adb_path", fake)
    core.settings.set("install_mode", "adb")
    core.settings.save()
    win = MainWindow()
    win.show()
    try:
        assert _wait_until(lambda: len(win.device_panel.devices) == 3, 10)
        added, _, _ = win.apk_panel.add_paths([REAL_BBKMUSIC])
        assert added == 1
        assert _wait_until(
            lambda: win.apk_panel.items[REAL_BBKMUSIC]["info"] is not None
            and str(win.apk_panel.items[REAL_BBKMUSIC]["info"].parse_status)
            in ("OK", "ParseStatus.OK", "PARTIAL", "ParseStatus.PARTIAL"), 15)
        # 一台 FTP 设备（无真实服务器：推送会失败，但批次必须正常收尾）
        win.device_panel.set_ftp_devices([{
            "key": "127.0.0.1:2121", "host": "127.0.0.1", "port": 2121,
            "banner": "", "auth_required": False, "nickname": "本地测试",
            "selected": True, "matched_name": ""}])
        win.set_mode("mixed")
        # 假 adb 只有 1 台在线：1 台 ADB + 1 台 FTP = 2 次
        assert "开始 · 1 台 ADB + 1 台 FTP = 2 次" in win.start_btn.text()
        win._on_start_clicked()
        assert _wait_until(lambda: not win.running, 30)
        rows = list(win.results_panel.tasks.values())
        assert len(rows) == 2
        adb_rows = [r for r in rows if r["mode"] == "ADB"]
        ftp_rows = [r for r in rows if r["mode"] == "FTP"]
        assert len(adb_rows) == 1 and adb_rows[0]["status"] == "SUCCESS"
        assert len(ftp_rows) == 1
        assert ftp_rows[0]["status"] in ("FAILED", "PUSHED")
        # 行级更新必须真刷到表格单元格（不是只改 dict）：状态列第 3 列
        # SUCCESS 单元格显示“✓ 已安装”，FAILED 显示“✗ 失败”
        assert win.results_panel.table.rowCount() == 2
        cells = [win.results_panel.table.item(r, 3).text()
                 for r in range(2)]
        assert any("已安装" in c for c in cells)
        assert any("失败" in c for c in cells)
        # 汇总分开计：成功与失败/已送达不混
        summary = win.results_panel.summary_lbl.text()
        assert "1 成功" in summary
        if ftp_rows[0]["status"] == "FAILED":
            assert "1 失败" in summary
        else:
            assert "1 已送达" in summary
        # 引擎侧已记一条合并历史（BatchEngine 的 history_store 置空，
        # 主窗口 _record_history 统一记；不重复）
        assert len(core.list_history()) == 1
    finally:
        win.close()
        core.settings.set("adb_path", old)
        core.settings.save()


# ---------------------------------------------------------------------------
# v4 Qt 接线（P1-1/P1-4/P1-5/P1-6/P2-12/P2-13/S2/S6/S7）
# ---------------------------------------------------------------------------

def test_scan_with_cache_returns_cached_first(app, tmp_path, monkeypatch):
    """P1-1：第二次扫描先回传缓存结果再全扫（真实 ScanCache + 假探针）。"""
    from adbinstall.ftp import scanner as _scanner
    from adbinstall.models import FtpScanResult

    def _fake_probe(host, ports, tcp_timeout=0.5):
        return FtpScanResult(host=host, port=ports[0], banner="220 fake",
                             auth_required=False)

    monkeypatch.setattr(_scanner, "_probe_host", _fake_probe)
    monkeypatch.setattr(core, "SCAN_CACHE_PATH", tmp_path / "ftp_scan_cache.json")
    seen: list[list] = []

    def _on_result(batch):
        seen.append([r.host for r in batch])

    first = core.scan_with_cache("10.255.255.0/30", on_result=_on_result)
    assert len(first) == 2
    assert (tmp_path / "ftp_scan_cache.json").exists()
    seen.clear()
    second = core.scan_with_cache("10.255.255.0/30", on_result=_on_result)
    assert len(second) == 2
    # 第二次扫描：缓存确认先回传（on_result 在全扫返回前就收到缓存条目；
    # 阶段一逐条确认，每条一次 on_result，所以把多次回传拼起来比）
    assert seen, "第二次扫描应先回传缓存结果"
    cached_hosts = sorted(h for batch in seen for h in batch)
    assert cached_hosts == sorted(r.host for r in second)


def test_ftp_scan_worker_uses_scan_with_cache(app, monkeypatch):
    """P1-1：FtpScanWorker 改调 scan_with_cache，不再直接调 scan_subnet。"""
    from adbinstall.models import FtpScanResult
    from adbinstall.qt_app.workers import FtpScanWorker, run_in_thread

    calls: list = []

    def _fake_scan_with_cache(subnet, ports=(2121, 21), workers=64,
                              tcp_timeout=0.5, cancel_event=None,
                              on_result=None, on_progress=None, adb_devices=None):
        calls.append(subnet)
        r = FtpScanResult(host="192.168.101.23", port=2121, banner="220 x",
                          auth_required=False)
        if on_result:
            on_result([r])
        if on_progress:
            on_progress(1, 1, 1)
        return [r]

    monkeypatch.setattr(core, "scan_with_cache", _fake_scan_with_cache)
    monkeypatch.setattr(
        core, "scan_subnet",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应再直接调 scan_subnet")))
    seen = {"found": [], "finished": False}
    w = FtpScanWorker("192.168.101.0/24", 2121)
    w.found.connect(lambda d: seen["found"].append(d))
    w.scan_finished.connect(lambda rs: seen.__setitem__("finished", True))
    run_in_thread(w)
    assert _wait_until(lambda: seen["finished"], 10)
    assert calls == ["192.168.101.0/24"]
    assert seen["found"] == [{"host": "192.168.101.23", "port": 2121,
                              "banner": "220 x", "auth_required": False,
                              "matched_device_id": None, "rtt_ms": None}]


def test_skip_one_task_via_signal(win, monkeypatch):
    """P1-4：结果行右键“跳过这一项” -> 引擎 cancel_task，行标 SKIPPED。"""
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "RUNNING", "message": "",
         "raw": "", "duration": None, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d2|a1|ADB", "device": "红米", "device_id": "d2",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "PENDING", "message": "",
         "raw": "", "duration": None, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    win._task_rows = {r["task_id"]: r for r in rows}
    win._total = 2
    win._completed = 0
    win.running = True

    class StubRunner:
        def __init__(self):
            self.cancelled: list[str] = []

        def cancel_task(self, task_id: str) -> bool:
            self.cancelled.append(task_id)
            return True

    stub = StubRunner()
    win._install_runner = stub
    try:
        # 在跑的跳过：调引擎 cancel_task，行标 SKIPPED，完成数 +1
        win.results_panel.skip_one_requested.emit("d1|a1|ADB")
        assert stub.cancelled == ["d1|a1|ADB"]
        assert win._task_rows["d1|a1|ADB"]["status"] == "SKIPPED"
        assert "已跳过" in win._task_rows["d1|a1|ADB"]["message"]
        assert win._completed == 1
        # 排队的跳过：同样标 SKIPPED
        win.results_panel.skip_one_requested.emit("d2|a1|ADB")
        assert win._task_rows["d2|a1|ADB"]["status"] == "SKIPPED"
        assert win._completed == 2
    finally:
        win.running = False
        win._install_runner = None


def test_storage_precheck_blocks_start(win, tmp_path, monkeypatch):
    """P1-5：空间不足时弹确认；点“否”不开始，点“是”继续跑。"""
    from PySide6.QtWidgets import QMessageBox

    apk = tmp_path / "app.apk"
    apk.write_bytes(b"PK\x03\x04" + b"\x00" * 100)
    win.adb_ok = True
    win.device_panel.set_devices([_fake_device()])
    info = _fake_apk(str(apk))
    win.apk_panel.items[str(apk)] = {"info": info, "checked": True}
    win.apk_panel._order.append(str(apk))
    win.apk_panel._rebuild()
    win._on_selection_changed()
    assert win.start_btn.isEnabled()
    monkeypatch.setattr(
        core, "storage_precheck_parallel",
        lambda devices, apks, timeout=5.0: ["空间不足：小米 14 剩余 10.00 MB，"
                                            "要装的 APK 共 1.00 KB"])
    # 点“否”：不开始
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.No)
    win._on_start_clicked()
    assert not win.running
    assert "空间不足" in win.start_reason.text()
    # 点“是”：继续（_start_run 被 mock，只验证走到开始，不真跑引擎）
    started: list = []
    monkeypatch.setattr(win, "_start_run", lambda: started.append(True))
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.Yes)
    win._on_start_clicked()
    assert started == [True]


def test_unverified_filter_and_summary(win):
    """P1-6：筛选加“未校验”一项；汇总视图把 UNVERIFIED 计入失败并进缺包。"""
    rows = [
        {"task_id": "d1|a1|FTP", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "FTP", "status": "PUSHED", "message": "",
         "raw": "", "duration": 8.2, "remote_path": "/sdcard/Download/微信.apk",
         "progress_text": "", "verify": "", "installed_version": ""},
        {"task_id": "d2|a1|FTP", "device": "红米", "device_id": "d2",
         "apk": "微信 8.0.55", "mode": "FTP", "status": "UNVERIFIED", "message": "传完无法校验",
         "raw": "", "duration": 3.1, "remote_path": "/sdcard/Download/微信.apk",
         "progress_text": "", "verify": "", "installed_version": ""},
        {"task_id": "d2|a2|FTP", "device": "红米", "device_id": "d2",
         "apk": "支付宝 10.6.2", "mode": "FTP", "status": "FAILED", "message": "传包失败",
         "raw": "", "duration": 1.0, "remote_path": "",
         "progress_text": "", "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert "未校验" in [win.results_panel.filter_combo.itemText(i)
                        for i in range(win.results_panel.filter_combo.count())]
    win.results_panel.filter_combo.setCurrentText("未校验")
    assert win.results_panel.table.rowCount() == 1
    assert win.results_panel.table.item(0, 1).text() == "微信 8.0.55"
    assert "未校验" in win.results_panel.table.item(0, 3).text()
    win.results_panel.filter_combo.setCurrentText("失败")
    assert win.results_panel.table.rowCount() == 1  # “失败”只含 FAILED
    win.results_panel.filter_combo.setCurrentText("全部")
    assert win.results_panel.table.rowCount() == 3
    summary = {r["device"]: r for r in win.results_panel.summary_rows()}
    assert summary["红米"]["failed"] == 2  # FAILED + UNVERIFIED
    assert "微信 8.0.55" in summary["红米"]["missing"]
    assert "支付宝 10.6.2" in summary["红米"]["missing"]


def test_settings_speed_limit_saved_and_wired(win, monkeypatch):
    """P2-12：设置弹窗加限速项（MB/s，0=不限），值传给 FtpPushEngine。"""
    from adbinstall.qt_app.dialogs import SettingsDialog
    dlg = SettingsDialog(win)
    assert hasattr(dlg, "ftp_speed_spin")
    dlg.ftp_speed_spin.setValue(10)
    dlg._save_and_accept()
    try:
        assert float(core.settings.get("ftp_speed_limit_mbps", 0)) == 10.0
        engine = core.make_ftp_engine({}, 3, None, None, None)
        assert engine.speed_limit_bps == 10 * 1024 * 1024
        engine0 = core.make_ftp_engine({}, 3, None, None, None,
                                       speed_limit_mbps=0)
        assert engine0.speed_limit_bps == 0
    finally:
        core.settings.set("ftp_speed_limit_mbps", 0.0)
        core.settings.save()


def test_failure_action_button(win, monkeypatch):
    """P2-13：失败行详情里按 errors.py 的 action 给一键动作按钮。"""
    dev = _fake_device()
    task = core.InstallTask(id="d1|a1|ADB", device=dev, apk=_fake_apk(),
                            mode=core.InstallMode.ADB)
    task.status = core.InstallStatus.FAILED
    win._run_tasks = [task]
    win._task_rows = {"d1|a1|ADB": {
        "task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "R5C0001",
        "apk": "测试应用 1.0", "mode": "ADB", "status": "FAILED",
        "message": "降级被拒",
        "raw": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]",
        "duration": 1.0, "remote_path": "", "progress_text": "",
        "verify": "", "installed_version": ""}}
    win.results_panel.set_tasks(list(win._task_rows.values()))
    win.results_panel._on_row_clicked(0, 0)
    assert win.results_panel.detail.isVisible()
    assert win.results_panel.action_btn.isVisible()
    assert "允许降级" in win.results_panel.action_btn.text()
    # 点动作按钮：勾“允许降级”后重跑这一行
    core.settings.set("allow_downgrade", False)
    retried: list = []
    monkeypatch.setattr(win, "_retry_task_ids",
                        lambda ids: retried.append(list(ids)))
    from PySide6.QtTest import QTest
    QTest.mouseClick(win.results_panel.action_btn, Qt.LeftButton)
    try:
        assert core.settings.get("allow_downgrade") is True
        assert retried == [["d1|a1|ADB"]]
    finally:
        core.settings.set("allow_downgrade", False)
        core.settings.save()
    # 空间不足类失败：动作是 free_space
    win._task_rows["d1|a1|ADB"]["raw"] = \
        "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]"
    win._task_rows["d1|a1|ADB"]["message"] = "空间不足"
    win.results_panel.set_tasks(list(win._task_rows.values()))
    win.results_panel._on_row_clicked(0, 0)
    assert "剩余空间" in win.results_panel.action_btn.text()
    # 无推荐动作的失败不显示按钮（FTP 默认 retry 除外，这里用 ADB 通用码）
    win._task_rows["d1|a1|ADB"]["raw"] = "Failure [INSTALL_FAILED]"
    win.results_panel.set_tasks(list(win._task_rows.values()))
    win.results_panel._on_row_clicked(0, 0)
    assert win.results_panel.action_btn.isVisible()
    assert "FTP" in win.results_panel.action_btn.text()


def test_rerun_last_button(win, tmp_path, monkeypatch):
    """S6：首页“重跑上次”——最新历史原样恢复，缺失项确认后直接跑。"""
    from PySide6.QtWidgets import QDialog
    monkeypatch.setattr(core, "HISTORY_PATH", tmp_path / "history.json")
    apk_file = tmp_path / "real.apk"
    apk_file.write_bytes(b"PK\x03\x04" + b"\x00" * 100)
    import time as _time
    now = _time.time()
    rec = core.record_history({
        "started_at": now - 60, "ended_at": now, "duration": 60.0,
        "mode": "adb", "preset": "", "total": 2,
        "success": 1, "pushed": 0, "failed": 1, "skipped": 0,
        "verified": 0, "mismatch": 0, "unverified": 0, "cancelled": False,
        "by_mode": {},
        "tasks": [
            {"device_id": "R5C0001", "device_name": "小米 14",
             "apk_path": str(apk_file), "package": "com.example.test",
             "version_name": "1.0", "version_code": 1,
             "mode": "ADB", "status": "SUCCESS", "status_text": "成功",
             "verification": "UNCHECKED", "installed_version": None,
             "duration": 8.0, "message": ""},
            # 缺失项：设备不在了、APK 文件挪走了
            {"device_id": "GONE123", "device_name": "旧手机",
             "apk_path": "/tmp/gone.apk", "package": "com.example.gone",
             "version_name": "2.0", "version_code": 2,
             "mode": "ADB", "status": "FAILED", "status_text": "失败",
             "verification": "UNCHECKED", "installed_version": None,
             "duration": 1.0, "message": ""},
        ]})
    assert core.latest_history() is not None
    win.device_panel.set_devices([_fake_device()])
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.PresetApplyDialog.exec",
        lambda self: QDialog.Accepted)
    started: list = []
    monkeypatch.setattr(win, "_on_start_clicked", lambda: started.append(True))
    win._on_rerun_last()
    assert started == [True], "确认后应直接跑（只跑能找到的部分）"
    assert str(apk_file) in win.apk_panel.items
    assert win.device_panel.selected_count() == 1


def test_rerun_last_no_history(win, monkeypatch):
    """S6：没有历史时“重跑上次”提示，不跑。"""
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(core, "HISTORY_PATH", "/tmp/definitely-no-history.json")
    monkeypatch.setattr(core, "latest_history", lambda: None)
    shown: list = []
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.information",
        lambda *a, **k: shown.append(True))
    started: list = []
    monkeypatch.setattr(win, "_on_start_clicked", lambda: started.append(True))
    win._on_rerun_last()
    assert shown and started == []


def test_results_and_log_search(win):
    """S7：结果表搜索（设备/APK/包名/状态）+ 日志抽屉搜索。"""
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 8.2, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d2|a1|ADB", "device": "红米", "device_id": "d2",
         "apk": "支付宝 10.6.2", "mode": "ADB", "status": "FAILED",
         "message": "降级被拒", "raw": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]",
         "duration": 3.1, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.table.rowCount() == 2
    win.results_panel.search_edit.setText("红米")
    assert win.results_panel.table.rowCount() == 1
    assert win.results_panel.table.item(0, 0).text() == "红米"
    win.results_panel.search_edit.setText("支付宝")
    assert win.results_panel.table.rowCount() == 1
    win.results_panel.search_edit.setText("失败")
    assert win.results_panel.table.rowCount() == 1
    win.results_panel.search_edit.setText("不存在的关键词")
    assert win.results_panel.table.rowCount() == 0
    win.results_panel.search_edit.setText("")
    assert win.results_panel.table.rowCount() == 2
    # 日志抽屉搜索
    win.results_panel._on_log_toggle(True)
    win.results_panel.add_log_line("小米 14 安装成功")
    win.results_panel.add_log_line("红米 失败：降级被拒")
    win.results_panel.log_search_edit.setText("红米")
    text = win.results_panel.log_view.toPlainText()
    assert "红米" in text and "小米" not in text
    win.results_panel.log_search_edit.setText("")
    assert "小米 14 安装成功" in win.results_panel.log_view.toPlainText()


def test_ftp_browse_dialog_lists_dir_and_warns_overwrite(app, monkeypatch):
    """S2：浏览远程目录能列目录、能选目标、能看到同名 APK 覆盖提示。"""
    from adbinstall.qt_app.dialogs import FtpBrowseDialog

    entries = [{"name": "Download", "size": None, "is_dir": True},
               {"name": "app.apk", "size": 123, "is_dir": False}]
    monkeypatch.setattr(core, "list_remote_dir",
                        lambda ep, d="": list(entries))
    dlg = FtpBrowseDialog(
        None, endpoint={"host": "192.168.101.23", "port": 2121,
                        "username": "anonymous", "password": "",
                        "remote_dir": ""},
        apk_names=["app.apk"])
    try:
        assert _wait_until(lambda: dlg.list_widget.count() == 2, 10)
        assert "app.apk" in dlg.overwrite_lbl.text()
        assert "覆盖" in dlg.overwrite_lbl.text()
        # 双击文件夹进入 /Download
        item = dlg.list_widget.item(0)
        assert "[目录]" in item.text()
        dlg._on_item_double_clicked(item)
        assert _wait_until(lambda: dlg.path_edit.text() == "/Download", 10)
        dlg._on_ok()
        assert dlg.chosen_dir == "/Download"
    finally:
        dlg.close()


def test_ftp_browse_dialog_list_failure_falls_back_to_manual(app, monkeypatch):
    """S2：LIST 解析失败回落手填，不卡住。"""
    from adbinstall.qt_app.dialogs import FtpBrowseDialog

    def _boom(ep, d=""):
        raise RuntimeError("LIST 失败：服务端不支持")

    monkeypatch.setattr(core, "list_remote_dir", _boom)
    dlg = FtpBrowseDialog(
        None, endpoint={"host": "192.168.101.23", "port": 2121,
                        "username": "anonymous", "password": "",
                        "remote_dir": ""})
    try:
        assert _wait_until(lambda: "手动填写" in dlg.status_lbl.text(), 10)
        dlg.path_edit.setText("/Download")
        dlg._on_ok()
        assert dlg.chosen_dir == "/Download"
    finally:
        dlg.close()
