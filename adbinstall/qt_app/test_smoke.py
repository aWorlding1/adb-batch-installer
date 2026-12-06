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


@pytest.fixture(scope="session", autouse=True)
def _qt_session_teardown():
    # v6：Qt 冒烟跑完后进程退出时段错误（exit 139，无 Python 帧，纯 Qt
    # 析构期）。会话结束时先手动收尾：关掉全部窗口、取消防抖保存、泵干
    # 事件、退出事件循环；QApplication 本体不手动 del（删早了会在仍有
    # QObject 引用时触发 pure virtual 导致 abort 134）。
    yield
    import gc

    from PySide6.QtCore import QCoreApplication

    try:
        core.settings.cancel_pending_save()
    except Exception:
        pass
    inst = QApplication.instance()
    if inst is not None:
        try:
            inst.closeAllWindows()
        except Exception:
            pass
        for _ in range(50):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        try:
            inst.quit()
        except Exception:
            pass
    gc.collect()


@pytest.fixture(autouse=True)
def _cleanup_top_levels():
    # v6：每个用例结束后立即析构本用例新建的无父顶层窗口/控件（无父
    # Dialog / _ApkRow 等）。只 close() 不析构、或 deleteLater() 后不泵
    # 事件，都会把孤儿攒到解释器退出时才批量析构，与 QApplication 析构
    # 抢顺序而段错误/Bus error（exit 135/139，全套运行时稳定复现）。
    # autouse fixture 最后才拆（晚于 win），所以这里扫到的都是孤儿。
    yield
    try:
        from PySide6.QtCore import QCoreApplication
        from shiboken6 import isValid

        inst = QApplication.instance()
        if inst is None:
            return
        orphans = [w for w in list(inst.topLevelWidgets()) if isValid(w)]
        if not orphans:
            return
        for w in orphans:
            try:
                w.close()
            except Exception:
                pass
            try:
                if isValid(w):
                    w.deleteLater()
            except Exception:
                pass
        for _ in range(50):
            QCoreApplication.processEvents()
            time.sleep(0.01)
            if not [w for w in list(inst.topLevelWidgets()) if isValid(w)]:
                break
    except Exception:
        pass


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
    # v6：只 close() 不析构时，80 个窗口攒到解释器退出时才批量析构，
    # 与 QApplication 析构抢顺序会段错误（exit 139）。立即析构。
    w.deleteLater()
    _pump(100)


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
    # 启动时 300ms 自动刷新在后台跑（无 adb 返回 []）；测试里让它回填同一台
    # 假设备，否则等待预检结果时刷新会把设备列表清空、开始原因被覆盖。
    monkeypatch.setattr(
        core, "refresh_devices",
        lambda cancel=None, on_progress=None: [_fake_device()])
    # 启动时 adb 检测也在后台跑（无 adb 会把 adb_ok 翻成 False 并覆盖开始原因）；
    # 测试里让它报“可用”，与上面 win.adb_ok = True 的意图一致。
    monkeypatch.setattr(
        core, "adb_status",
        lambda: (True, "/fake/adb", "Android Debug Bridge version 1.0.41"))
    monkeypatch.setattr(
        core, "storage_precheck_parallel",
        lambda devices, apks, timeout=5.0: ["空间不足：小米 14 剩余 10.00 MB，"
                                            "要装的 APK 共 1.00 KB"])
    # 点“否”：不开始（P2-23：预检已改后台线程，结果回来才弹确认，用 _wait_until 等）
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.No)
    win._on_start_clicked()
    assert _wait_until(lambda: not win.running and "空间不足" in win.start_reason.text(), 10)
    # 点“是”：继续（_start_run 被 mock，只验证走到开始，不真跑引擎）
    started: list = []
    monkeypatch.setattr(win, "_start_run", lambda: started.append(True))
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.Yes)
    win.adb_ok = True  # 后台 adb 检测若已先跑完会翻成 False，这里复位一次
    win._on_start_clicked()
    assert _wait_until(lambda: started == [True], 10)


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
    # P2-22（v5）：Qt“失败”口径与 Tk 统一为含 UNVERIFIED（原断言只含 FAILED
    # 已随口径变更而失效，见 v5 任务第 13 项）。
    assert win.results_panel.table.rowCount() == 2  # “失败”含 FAILED + UNVERIFIED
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
        dlg.deleteLater()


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
        dlg.deleteLater()


# ===========================================================================
# v5 新增冒烟测试（Qt 侧 Must/Should/P1/P2 接线）
# ===========================================================================

def _card_of(panel, key=None):
    """取设备列表里第一张（或指定 key 的）_Card。"""
    from adbinstall.qt_app.device_view import _Card
    for i in range(panel.list.count()):
        item = panel.list.item(i)
        w = panel.list.itemWidget(item)
        if isinstance(w, _Card) and (key is None or w.key == key):
            return w
    raise AssertionError("设备列表里没有卡片")


def test_v5_device_card_battery_and_space(app):
    """M3：设备卡片第二行展示“🔋 82% · 剩余 12.3 GB”；低电量黄/红字；
    空间装不下已选 APK 总大小时红字。"""
    from adbinstall.qt_app.device_view import DevicePanel
    panel = DevicePanel()
    try:
        dev = _fake_device()
        dev.battery_level = 82
        dev.free_space_bytes = 13_207_024_435  # 约 12.3 GB
        panel.set_devices([dev])
        card = _card_of(panel)
        assert "🔋 82%" in card.extras_lbl.text()
        assert "剩余" in card.extras_lbl.text() and "GB" in card.extras_lbl.text()
        assert "#D1242F" not in card.extras_lbl.text()
        # 电量 10% -> 黄字
        dev.battery_level = 10
        panel.set_devices([dev])
        assert "#B45309" in _card_of(panel).extras_lbl.text()
        # 电量 4% -> 红字
        dev.battery_level = 4
        panel.set_devices([dev])
        assert "#D1242F" in _card_of(panel).extras_lbl.text()
        # 空间装不下已选 APK（20GB > 12.3GB）-> 红字
        dev.battery_level = 82
        panel.set_apk_total_size(20 * 1024 * 1024 * 1024)
        panel.set_devices([dev])
        assert "#D1242F" in _card_of(panel).extras_lbl.text()
        # 查不到电量/空间 -> 不占行（标签隐藏）
        dev.battery_level = None
        dev.free_space_bytes = None
        panel.set_apk_total_size(0)
        panel.set_devices([dev])
        assert not _card_of(panel).extras_lbl.isVisible()
    finally:
        panel.close()


def test_v5_refresh_fetches_device_extras(app, monkeypatch):
    """M3：刷新设备时顺带查 get_device_extras（并行、查不到放行）。"""
    from adbinstall.qt_app.workers import DeviceRefreshWorker
    dev = _fake_device()
    seen = {"extras": False}

    def _fake_refresh(cancel=None, on_progress=None):
        return [dev]

    def _fake_extras(d):
        seen["extras"] = True
        d.battery_level = 82
        d.free_space_bytes = 123456789
        return {"battery_level": 82, "free_space_bytes": 123456789,
                "android_version": "14", "last_seen_at": None}

    monkeypatch.setattr(core, "refresh_devices", _fake_refresh)
    monkeypatch.setattr(core, "get_device_extras", _fake_extras)
    got = []
    w = DeviceRefreshWorker()
    w.devices.connect(lambda ds: got.extend(ds))
    w.run()
    assert seen["extras"]
    assert got and got[0].battery_level == 82
    assert got[0].free_space_bytes == 123456789


def test_v5_select_group_includes_secondary_group(win):
    """P1-12：按组全选按 name in d.groups 判定（次分组也能选中）。"""
    dev = _fake_device()
    dev.groups = ["A 组", "B 组"]
    dev2 = _fake_device(2)
    dev2.groups = ["A 组"]
    win.device_panel.set_devices([dev, dev2])
    # set_devices 默认把 is_selected 的设备都勾上，先清掉再测组选
    win.device_panel.select_group("A 组", False)
    assert dev.id not in win.device_panel._selected
    assert dev2.id not in win.device_panel._selected
    win.device_panel.select_group("B 组", True)
    assert dev.id in win.device_panel._selected
    assert dev2.id not in win.device_panel._selected
    win.device_panel.select_group("A 组", False)
    assert dev.id not in win.device_panel._selected
    assert dev2.id not in win.device_panel._selected


def test_v5_subnet_combo_lists_local_subnets(app):
    """P1-13：扫描框有网卡/网段下拉（调核心 list_local_subnets）。"""
    from adbinstall.qt_app.device_view import DevicePanel
    panel = DevicePanel()
    try:
        assert panel.subnet_combo.count() >= 1
        assert panel.subnet_combo.currentText() == panel.subnet_edit.text()
        for s in core.list_local_subnets():
            assert panel.subnet_combo.findText(s) >= 0
        # 下拉选一个网段 -> 输入框跟着变
        if panel.subnet_combo.count() > 1:
            panel.subnet_combo.setCurrentIndex(1)
            assert panel.subnet_edit.text() == panel.subnet_combo.currentText()
    finally:
        panel.close()


def test_v5_scan_ports_parsed_shown_and_used(app, monkeypatch):
    """M6：扫描端口列表解析/展示/实扫一致；扫描框显示“正在扫端口：…”。"""
    assert core.parse_scan_ports("2121, 21, 2122") == [2121, 21, 2122]
    assert core.parse_scan_ports("2121,2121") == [2121]
    assert core.parse_scan_ports("0") is None
    assert core.parse_scan_ports("99999") is None
    assert core.parse_scan_ports("abc") is None
    assert core.parse_scan_ports("") is None
    assert core.get_scan_ports() == [2121, 21]
    # 扫描框进度文案带端口列表
    from adbinstall.qt_app.device_view import DevicePanel
    panel = DevicePanel()
    try:
        panel.set_scan_ports([2121, 21, 2122])
        panel.set_scan_progress(3, 10, 1, 2.0)
        assert "正在扫端口：2121, 21, 2122" in panel.scan_progress_lbl.text()
        assert "端口：2121, 21, 2122" in panel.scan_ports_lbl.text()
    finally:
        panel.close()
    # FtpScanWorker 真把端口列表传给核心扫描
    from adbinstall.models import FtpScanResult
    from adbinstall.qt_app.workers import FtpScanWorker
    captured = {}

    def _fake_scan(subnet, ports=(2121, 21), workers=64, tcp_timeout=0.5,
                   cancel_event=None, on_result=None, on_progress=None,
                   adb_devices=None):
        captured["ports"] = ports
        return []

    monkeypatch.setattr(core, "scan_with_cache", _fake_scan)
    w = FtpScanWorker("192.168.101.0/24", ports=(2121, 21, 2122))
    w.run()
    assert captured["ports"] == (2121, 21, 2122)


def test_v5_close_force_exit_after_timeout(win, monkeypatch):
    """M8：_defer_close 等待超 30 秒，弹二次确认，用户确认后强制关并记 warning。"""
    from PySide6.QtCore import QThread
    from PySide6.QtWidgets import QMessageBox

    class StubRunner:
        def request_cancel(self):
            pass

    thread = QThread()
    thread.start()
    try:
        win._install_runner = StubRunner()
        win._install_thread = thread
        win.close()
        assert win.isVisible(), "线程还在跑时应拒绝关闭"
        assert win._close_timer is not None
        assert win._close_timer.interval() == 30000
        # 30 秒超时分支：offscreen 下替用户点“是”
        monkeypatch.setattr(win, "_should_prompt_force_close", lambda: True)
        monkeypatch.setattr(
            "adbinstall.qt_app.main_window.QMessageBox.question",
            lambda *a, **k: QMessageBox.Yes)
        win._on_close_wait_timeout()
        assert win._force_close
        thread.quit()
        assert thread.wait(2000)
        assert _wait_until(lambda: not win.isVisible(), 5)
    finally:
        if thread.isRunning():
            thread.quit()
            thread.wait(2000)
        win._install_runner = None
        win._install_thread = None


def test_v5_pack_failure_log_button_state_and_pack(win, monkeypatch, tmp_path):
    """M9：无失败任务时“打包失败日志”按钮置灰；有失败时可用并调核心打包。"""
    assert not win.results_panel.pack_log_btn.isEnabled()
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 8.2, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d1|a2|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "支付宝 10.6.2", "mode": "ADB", "status": "FAILED",
         "message": "签名冲突", "raw": "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]",
         "duration": 3.1, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.pack_log_btn.isEnabled()
    # 打包：调核心 build_failure_log_zip，带失败任务与日志
    task = core.InstallTask(id="d1|a2|ADB", device=_fake_device(),
                            apk=_fake_apk(), mode=core.InstallMode.ADB)
    task.status = core.InstallStatus.FAILED
    task.message = "签名冲突"
    task.raw_output = "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]"
    win._run_tasks = [task]
    captured = {}

    def _fake_zip(ft, devs, snap, log_text, out_dir):
        captured["n_failed"] = len(ft)
        return str(tmp_path / "adb-fail-20261129-000000.zip")

    monkeypatch.setattr(core, "build_failure_log_zip", _fake_zip)
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.information",
        lambda *a, **k: None)
    win._on_pack_failure_log()
    assert captured.get("n_failed") == 1
    assert "失败日志已打包" in win.results_panel._log_lines[-1]


def test_v5_wifi_reconnect_wiring(app, monkeypatch):
    """M10：监听快照里 WiFi 设备掉线 -> 调重连管理器；手动断开的不追；
    没经本工具连上的设备不追。"""
    import adbinstall.qt_app.main_window as mw_mod

    calls = {"offline": [], "online": [], "manual": []}

    class FakeManager:
        def __init__(self, connect_fn, on_reconnected=None, on_gave_up=None,
                     enabled=True, delays=(30, 60, 120), max_attempts=5):
            self.enabled = enabled
            self.connect_fn = connect_fn

        def device_offline(self, device):
            calls["offline"].append(device.id)

        def device_online(self, device):
            calls["online"].append(device.id)

        def device_disconnected_manually(self, device):
            calls["manual"].append(device.id)

        def stop(self):
            pass

    monkeypatch.setattr(mw_mod, "WifiReconnectManager", FakeManager)
    core.settings.set("saved_wifi_devices", ["192.168.101.21:5555"])
    core.settings.set("wifi_reconnect_enabled", True)
    win2 = mw_mod.MainWindow()
    win2.show()
    try:
        assert win2._wifi_reconnect is not None
        dev = _fake_wifi_device()
        win2.device_panel.set_devices([dev])
        refreshed = []
        monkeypatch.setattr(win2, "_refresh_devices",
                            lambda: refreshed.append(True))
        _pump(400)  # 放过启动时 singleShot(300) 的那次刷新
        refreshed.clear()
        win2._watcher_snapshot = {"192.168.101.21:5555": "device"}
        win2._on_watcher_snapshot({"192.168.101.21:5555": "offline"})
        assert calls["offline"] == ["192.168.101.21:5555"]
        assert refreshed, "掉线仍应发 devices_changed 刷新列表"
        # 上线 -> 取消待重试
        win2._on_watcher_snapshot({"192.168.101.21:5555": "device"})
        assert calls["online"] == ["192.168.101.21:5555"]
        # 手动断开 -> 记 manual，不追
        win2._wifi_reconnect.device_disconnected_manually(dev)
        assert calls["manual"] == ["192.168.101.21:5555"]
        # 没经本工具连上的设备掉线 -> 不追
        calls["offline"].clear()
        core.settings.set("saved_wifi_devices", [])
        win2._watcher_snapshot = {"192.168.101.21:5555": "device"}
        win2._on_watcher_snapshot({"192.168.101.21:5555": "offline"})
        assert calls["offline"] == []
    finally:
        core.settings.set("saved_wifi_devices", [])
        win2.close()


def test_v5_wifi_reconnect_fallback_retries_then_gives_up():
    """M10：后备重连管理器按退避重试，连上停手，5 次失败停手并回调。"""
    import time as _time
    from adbinstall.qt_app.main_window import _FallbackWifiReconnectManager
    from adbinstall.models import DeviceInfo

    dev = DeviceInfo(id="192.168.101.21:5555")
    # 连上：第一次失败、第二次成功 -> 只调一次 on_reconnected
    attempts = {"n": 0}
    reconnected = []
    gave_up = []

    def _flaky(d):
        attempts["n"] += 1
        return attempts["n"] >= 2

    mgr = _FallbackWifiReconnectManager(
        _flaky, on_reconnected=reconnected.append,
        on_gave_up=gave_up.append, delays=(0.05, 0.05), max_attempts=5)
    mgr.device_offline(dev)
    end = _time.time() + 5
    while _time.time() < end and not reconnected:
        _time.sleep(0.05)
    assert reconnected == [dev]
    assert gave_up == []
    mgr.stop()
    # 一直失败：5 次后停手并调 on_gave_up
    attempts2 = {"n": 0}
    reconnected2 = []
    gave_up2 = []
    mgr2 = _FallbackWifiReconnectManager(
        lambda d: attempts2.__setitem__("n", attempts2["n"] + 1) or False,
        on_reconnected=reconnected2.append, on_gave_up=gave_up2.append,
        delays=(0.05,), max_attempts=3)
    mgr2.device_offline(dev)
    end = _time.time() + 5
    while _time.time() < end and not gave_up2:
        _time.sleep(0.05)
    assert attempts2["n"] == 3
    assert gave_up2 == [dev]
    assert reconnected2 == []
    mgr2.stop()
    # 手动断开的不追
    mgr3 = _FallbackWifiReconnectManager(
        lambda d: False, delays=(0.05,), max_attempts=5)
    mgr3.device_disconnected_manually(dev)
    mgr3.device_offline(dev)
    _time.sleep(0.2)
    assert dev.id not in mgr3._pending
    mgr3.stop()


def test_v5_theme_poll_follows_system(win, monkeypatch):
    """P1-5：跟随系统时 1 秒轮询，系统主题变了才重应用；手动模式不跟。"""
    from adbinstall.qt_app import theme
    assert win._theme_poll_timer is not None
    assert win._theme_poll_timer.interval() == 1000
    core.settings.set("theme_mode", "follow_system")
    win._last_effective_theme = "light"
    monkeypatch.setattr(theme, "effective_theme",
                        lambda mode, app=None: "dark")
    win._poll_system_theme()
    assert win._last_effective_theme == "dark"
    # 手动浅色：系统变了也不跟
    core.settings.set("theme_mode", "light")
    win._last_effective_theme = "light"
    win._poll_system_theme()
    assert win._last_effective_theme == "light"
    core.settings.set("theme_mode", "light")


def test_v5_about_dialog(app, monkeypatch):
    """P1-9/S10：关于弹窗有版本号 + GitHub 地址 + MIT 声明；自检逐项有结果。"""
    from adbinstall import __version__ as _ver
    from adbinstall.qt_app.dialogs import AboutDialog
    monkeypatch.setattr(AboutDialog, "_check_update", lambda self: None)
    dlg = AboutDialog(None)
    try:
        texts = [w.text() for w in dlg.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
        blob = "\n".join(texts)
        assert f"v{_ver}" in blob
        assert "https://github.com/aWorlding1/adb-batch-installer" in blob
        assert "MIT" in blob
        checks = dlg._run_self_checks()
        assert [c["name"] for c in checks] == ["adb", "Python", "Qt", "设置文件", "CI 状态"]
        assert all("detail" in c for c in checks)
        # adb 找不到时修复入口可见（弹窗未 show，用 isHidden 不用 isVisible）
        assert dlg.fix_adb_btn.isHidden() == checks[0]["ok"]
        # 更新检查结果文案：有新版只提示，不下载
        dlg._on_update_checked(True, "v9.9.9", "https://example.invalid/r")
        assert "有新版 v9.9.9" in dlg.update_lbl.text()
        assert "不自动下载" in dlg.update_lbl.text()
        dlg._on_update_checked(False, "v4.0.0", "https://example.invalid/r")
        assert "已是最新版" in dlg.update_lbl.text()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_v5_delete_no_selection_noop(win):
    """P1-10：Delete 无选中行时直接 return，绝不删勾选行；结果表 Delete 明确不处理。"""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent
    info = _fake_apk()
    win.apk_panel.items["/tmp/fake-test.apk"] = {"info": info, "checked": True}
    win.apk_panel._order.append("/tmp/fake-test.apk")
    win.apk_panel._rebuild()
    win.apk_panel.list.clearSelection()
    win.apk_panel.list.setCurrentRow(-1)
    win.apk_panel.delete_selected_rows()
    assert "/tmp/fake-test.apk" in win.apk_panel.items
    # 结果表 Delete：行数不变，不崩
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信 8.0.55", "mode": "ADB", "status": "FAILED", "message": "x",
         "raw": "", "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.table.rowCount() == 1
    win.results_panel.table.setFocus()
    _pump(100)
    ev = QKeyEvent(QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier)
    win.keyPressEvent(ev)
    assert win.results_panel.table.rowCount() == 1
    assert win.results_panel.tasks["d1|a1|ADB"]["status"] == "FAILED"


def test_v5_pending_refresh_after_run(win, monkeypatch):
    """P1-11：运行中收到插拔事件不丢，记 pending_refresh，跑完补刷一次。"""
    refreshed = []
    monkeypatch.setattr(win, "_refresh_devices",
                        lambda: refreshed.append(True))
    win.running = True
    win._on_devices_changed()
    assert win._pending_refresh
    assert refreshed == []
    win.running = False
    win._flush_pending_refresh()
    assert not win._pending_refresh
    assert refreshed == [True]
    # _finish_run 收尾时同样补刷
    refreshed.clear()
    win._pending_refresh = True
    win._run_tasks = []
    win._finish_run()
    assert refreshed == [True]


def test_v5_watcher_no_adb_logs_and_warns(win, monkeypatch):
    """P2-6：监听启动时 adb 缺失要写日志并提示用户，不要静默 return。"""
    monkeypatch.setattr("adbinstall.adb.locator.find_adb",
                        lambda *a, **k: None)
    win.adb_path = None
    core.settings.set("track_devices_enabled", True)
    try:
        win._sync_device_watcher()
        assert any("找不到 adb" in ln for ln in win.results_panel._log_lines)
        assert win._device_watcher is None
    finally:
        core.settings.set("track_devices_enabled", False)


def test_v5_split_status_and_bundletool_link(win):
    """P2-7：分包在结果表有独立状态；详情里的 bundletool 下载链接可点。"""
    from adbinstall.qt_app.dialogs import ApkDetailsDialog
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "分包应用 1.0", "mode": "ADB", "status": "FAILED",
         "message": "缺 bundletool", "raw": "需要 bundletool",
         "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": "", "is_split": True},
    ]
    win.results_panel.set_tasks(rows)
    assert "分包" in win.results_panel.table.item(0, 3).text()
    win.results_panel._show_detail("d1|a1|ADB")
    assert "bundletool" in win.results_panel.detail_next.text()
    assert "github.com/google/bundletool/releases" in \
        win.results_panel.detail_next.text()
    assert win.results_panel.detail_next.openExternalLinks()
    # APK 详情里的分包提示同样可点
    info = _fake_apk()
    info.is_split = True
    dlg = ApkDetailsDialog(None, apk=info)
    try:
        labels = [w.text() for w in dlg.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
        assert any("github.com/google/bundletool/releases" in t for t in labels)
    finally:
        dlg.close()
        dlg.deleteLater()
    # APK 列表里的分包提示同样可点
    from adbinstall.qt_app.apk_list_view import _ApkRow
    row = _ApkRow("/tmp/x.apks", info, True)
    labels = [w.text() for w in row.findChildren(
        __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
    assert any("github.com/google/bundletool/releases" in t for t in labels)
    # v6：无父控件的顶层窗口/行必须在 QApplication 还活着时显式析构，
    # 否则解释器退出时才批量析构会与 QApplication 析构抢顺序而段错误
    # （本用例单跑即稳定复现 exit 135/139）。
    row.deleteLater()
    _pump(200)


def test_v5_storage_precheck_runs_off_ui_thread(app, monkeypatch):
    """P2-23：存储预检在后台线程跑，不在 UI 线程同步冻界面。"""
    import threading
    from adbinstall.qt_app.workers import StoragePrecheckWorker, run_in_thread
    main_id = threading.get_ident()
    seen = {}

    def _fake_precheck(devices, apks, timeout=5.0):
        seen["thread"] = threading.get_ident()
        return ["空间不足：测试"]

    monkeypatch.setattr(core, "storage_precheck_parallel", _fake_precheck)
    got = {}
    w = StoragePrecheckWorker([], [])
    w.done.connect(lambda ps: got.setdefault("problems", ps))
    run_in_thread(w)
    assert _wait_until(lambda: "problems" in got, 10)
    assert got["problems"] == ["空间不足：测试"]
    assert seen["thread"] != main_id


def test_v5_summary_rows_delegates_to_core(win, monkeypatch):
    """S4：summary_rows 改调核心 summarize_by_device，Qt 侧无自有副本。"""
    sentinel = [{"device": "X", "device_id": "x", "total": 1, "success": 0,
                 "failed": 1, "pushed": 0, "skipped": 0, "missing": ["a"]}]
    monkeypatch.setattr(core, "summarize_result_rows", lambda rows: sentinel)
    rows = [
        {"task_id": "d1|a1|ADB", "device": "小米 14", "device_id": "d1",
         "apk": "微信", "mode": "ADB", "status": "FAILED", "message": "",
         "raw": "", "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    win.results_panel.set_tasks(rows)
    assert win.results_panel.summary_rows() == sentinel


def test_v5_signature_conflict_warning(win, monkeypatch, tmp_path):
    """S1：装前调核心 check_signature_conflicts，有警告时红字警告 + 确认后才跑。"""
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
    # 后台启动刷新/adb 检测与等待竞态（见 test_storage_precheck_blocks_start
    # 的注释）：测试里让刷新回填同一台假设备、adb 检测报可用。
    monkeypatch.setattr(
        core, "refresh_devices",
        lambda cancel=None, on_progress=None: [_fake_device()])
    monkeypatch.setattr(
        core, "adb_status",
        lambda: (True, "/fake/adb", "Android Debug Bridge version 1.0.41"))
    # 核心版 check_signature_conflicts 本身（未 mock 时）：同包多签名警告、
    # 同包同版本多路径提示重复。
    a1 = _fake_apk("/tmp/a1.apk")
    a1.signature_sha256 = "aa"
    a2 = _fake_apk("/tmp/a2.apk")
    a2.signature_sha256 = "bb"
    assert any("2 种不同签名" in w for w in core.check_signature_conflicts([a1, a2]))
    a3 = _fake_apk("/tmp/a3.apk")
    a3.version_code = 7
    a4 = _fake_apk("/tmp/a4.apk")
    a4.version_code = 7
    assert any("疑似重复" in w for w in core.check_signature_conflicts([a3, a4]))
    monkeypatch.setattr(
        core, "check_signature_conflicts",
        lambda apks: ["包名 com.example.test 有 2 种不同签名，混装会签名冲突"])
    monkeypatch.setattr(core, "storage_precheck_parallel",
                        lambda devices, apks, timeout=5.0: [])
    # 点“否”：不开始
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.No)
    win._on_start_clicked()
    assert not win.running
    assert "签名" in win.start_reason.text()
    # 点“是”：继续跑（_start_run 被 mock）
    started = []
    monkeypatch.setattr(win, "_start_run", lambda: started.append(True))
    monkeypatch.setattr(
        "adbinstall.qt_app.main_window.QMessageBox.question",
        lambda *a, **k: QMessageBox.Yes)
    win._on_start_clicked()
    assert _wait_until(lambda: started == [True], 10)


def test_v5_settings_new_fields(win, monkeypatch):
    """设置弹窗补齐：auto_retry_failed / timeout_multiplier / ftp_scan_ports /
    WiFi 自动重连开关；端口填错有提示且不保存。"""
    from PySide6.QtWidgets import QMessageBox
    from adbinstall.qt_app.dialogs import SettingsDialog
    dlg = SettingsDialog(win)
    try:
        assert dlg.auto_retry_cb.isChecked()
        assert dlg.timeout_mult_spin.value() == 1.0
        assert dlg.ftp_ports_edit.text() == "2121, 21"
        assert dlg.wifi_reconnect_cb.isChecked()
        warned = []
        monkeypatch.setattr(
            "adbinstall.qt_app.dialogs.QMessageBox.warning",
            lambda *a, **k: warned.append(True))
        dlg.ftp_ports_edit.setText("0, 99999")
        assert dlg._save_and_accept() is False
        assert warned
        assert core.settings.get("ftp_scan_ports") == [2121, 21]
        # 合法值保存
        dlg.ftp_ports_edit.setText("2121, 21, 2122")
        dlg.auto_retry_cb.setChecked(False)
        dlg.timeout_mult_spin.setValue(1.5)
        assert dlg._save_and_accept() is True
        assert core.settings.get("ftp_scan_ports") == [2121, 21, 2122]
        assert core.settings.get("auto_retry_failed") is False
        assert core.settings.get("timeout_multiplier") == 1.5
    finally:
        dlg.close()
        dlg.deleteLater()
        core.settings.set("ftp_scan_ports", [2121, 21])
        core.settings.set("auto_retry_failed", True)
        core.settings.set("timeout_multiplier", 1.0)
        core.settings.save()


def test_v5_build_failure_log_zip_contents(tmp_path):
    """M9：失败日志打包（核心版）：失败任务原文 + 设备/APK 信息 + 设置快照 +
    日志，文件名带时间戳；行 dict 任务经适配层归一化后核心版也能直接打。"""
    import zipfile
    failed = [{"device": "小米 14", "device_id": "d1", "apk": "微信 8.0.55",
               "mode": "ADB", "status": "FAILED", "message": "签名冲突",
               "raw": "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]"}]
    devices = [_fake_device()]
    path = core.build_failure_log_zip(
        failed, devices, {"usb_concurrency": 4}, "log line 1", str(tmp_path))
    assert "adb-fail-" in path
    zf = zipfile.ZipFile(path)
    names = zf.namelist()
    assert {"failures.txt", "devices.json", "settings.json", "install.log"} <= set(names)
    assert "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in zf.read("failures.txt").decode()
    assert "小米 14" in zf.read("devices.json").decode()
    assert "usb_concurrency" in zf.read("settings.json").decode()
    assert "log line 1" in zf.read("install.log").decode()


def test_v5_update_check_worker_reports_newer(monkeypatch):
    """S10：更新检查读 GitHub Releases，有新版报 tag 与地址；只提示不下载。"""
    import json
    import urllib.request
    from adbinstall.qt_app.workers import UpdateCheckWorker

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/aWorlding1/adb-batch-installer/releases/tag/v9.9.9",
            }).encode()

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp())
    got = {}
    w = UpdateCheckWorker("4.0.0")
    w.done.connect(lambda newer, tag, info: got.update(
        {"newer": newer, "tag": tag, "info": info}))
    w.run()
    assert got == {"newer": True, "tag": "v9.9.9",
                   "info": "https://github.com/aWorlding1/adb-batch-installer/releases/tag/v9.9.9"}


def test_v5_history_pack_button_state(app, monkeypatch):
    """M9：历史页“打包失败日志”按钮——有失败的记录可用，无失败的置灰。"""
    from adbinstall.qt_app.dialogs import HistoryDialog

    def _rec(failed):
        return {"started_at": 1700000000.0, "mode": "adb",
                "devices": ["小米 14"], "apks": ["微信 8.0.55"],
                "success": 0, "pushed": 0, "failed": 1 if failed else 0,
                "tasks": [{"device_id": "d1", "device_name": "小米 14",
                           "package": "com.example.test", "mode": "ADB",
                           "status": "FAILED" if failed else "SUCCESS",
                           "message": "x"}]}

    monkeypatch.setattr(core, "list_history", lambda limit=200: [_rec(True)])
    dlg = HistoryDialog(None)
    try:
        dlg.table.setCurrentCell(0, 0)
        assert dlg.pack_log_btn.isEnabled()
    finally:
        dlg.close()
        dlg.deleteLater()
    monkeypatch.setattr(core, "list_history", lambda limit=200: [_rec(False)])
    dlg2 = HistoryDialog(None)
    try:
        dlg2.table.setCurrentCell(0, 0)
        assert not dlg2.pack_log_btn.isEnabled()
    finally:
        dlg2.close()


# ---------------------------------------------------------------------------
# v6 新增（Qt 实施）
# ---------------------------------------------------------------------------

def test_v6_p1_1_group_assign_new_group_really_applies(app, monkeypatch):
    """新 P1-1（v5 引入的回归，最高优先）：分组分配弹窗里输入新分组名、
    点确定，设备真进组、新分组真建出来（不再静默丢弃）。"""
    from adbinstall.qt_app.dialogs import GroupAssignDialog
    group = "v6新分组甲"
    core.delete_device_group(group)
    try:
        dlg = GroupAssignDialog(None, "小米 14", all_groups=["柜台组"], current=[])
        dlg.new_edit.setText(group)
        assert dlg.groups() == [group]
        out = core.set_device_groups("R5C0001", dlg.groups(), devices=[])
        assert group in out
        assert group in core.list_device_groups()
        # core_adapter 的 docstring 不再写旧行为（新 P2-17）
        assert "未定义的分组名自动新建" not in (core.QtSettings.set_device_groups.__doc__ or "")
    finally:
        dlg.close()
        dlg.deleteLater()
        core.delete_device_group(group)


def test_v6_p1_2_bundle_export_import_roundtrip(app, tmp_path, monkeypatch):
    """新 P1-2：预设导出/导入走核心 bundle；导入前 preview 能看到将覆盖的
    同名预设；全坏文件明确报错。"""
    from adbinstall.qt_app import v6_compat as v6
    monkeypatch.setattr(core, "PRESETS_PATH", tmp_path / "presets.json")
    monkeypatch.setattr(core, "HISTORY_PATH", tmp_path / "history.json")
    core.save_preset({"name": "v6test", "mode": "adb", "devices": [],
                      "apks": [], "options": {}})
    out = tmp_path / "bundle.json"
    v6.export_presets_bundle(out)
    assert out.is_file()
    preview = v6.preview_bundle(out)
    assert preview["presets"] == ["v6test"]
    assert not preview["errors"]
    # 同名已存在 -> 覆盖清单里有它
    assert "v6test" in preview["presets"]
    assert core.delete_preset("v6test")
    result = v6.import_presets_bundle(out)
    assert result["presets_imported"] == 1
    assert core.load_preset("v6test") is not None
    # 全坏文件：preview 报 errors，import 明确抛错
    bad = tmp_path / "bad.json"
    bad.write_text("{不是 json", encoding="utf-8")
    assert v6.preview_bundle(bad)["errors"]
    with pytest.raises(ValueError):
        v6.import_presets_bundle(bad)
    core.delete_preset("v6test")


def test_v6_m1_resume_snapshot_roundtrip(app, tmp_path, monkeypatch):
    """M1：快照写盘 / 读盘 / 未完成计数 / 逐任务更新 / 清掉。"""
    from adbinstall.qt_app import v6_compat as v6
    monkeypatch.setattr(core, "HISTORY_PATH", tmp_path / "history.json")
    tasks = [
        {"key": "a1b2c3d4e5f6", "device_id": "d1", "device_label": "小米 14",
         "apk_path": "/a.apk", "package": "com.a", "mode": "adb",
         "state": "pending", "attempts": 0},
        {"key": "b2c3d4e5f6a7", "device_id": "d1", "device_label": "小米 14",
         "apk_path": "/b.apk", "package": "com.b", "mode": "adb",
         "state": "pending", "attempts": 0},
        {"key": "c3d4e5f6a7b8", "device_id": "d2", "device_label": "红米",
         "apk_path": "/a.apk", "package": "com.a", "mode": "adb",
         "state": "done", "attempts": 1},
    ]
    v6.write_resume_snapshot(tasks, {"replace": True})
    snap = v6.load_resume_snapshot()
    assert snap is not None and snap["version"] == 1
    assert v6.pending_count(snap) == 2
    # 快照里无密码
    assert "password" not in str(snap).lower()
    v6.update_resume_task_state("a1b2c3d4e5f6", "SUCCESS", 1)
    assert v6.pending_count(v6.load_resume_snapshot()) == 1
    v6.clear_resume_snapshot()
    assert v6.load_resume_snapshot() is None


def test_v6_m1_resume_dialog_marks_missing(app):
    """M1：续跑确认里设备不在标灰、APK 挪走标红，只续跑能跑的。"""
    from adbinstall.qt_app.dialogs import ResumeDialog
    rows = [
        {"key": "d1|/a.apk", "label": "小米 14 × 微信", "device_label": "小米 14",
         "apk_label": "微信", "device_ok": True, "apk_ok": True},
        {"key": "d2|/a.apk", "label": "红米 × 微信", "device_label": "红米",
         "apk_label": "微信", "device_ok": False, "apk_ok": True},
        {"key": "d1|/b.apk", "label": "小米 14 × 支付宝", "device_label": "小米 14",
         "apk_label": "支付宝", "device_ok": True, "apk_ok": False},
    ]
    dlg = ResumeDialog(None, pending=3, rows=rows)
    try:
        assert dlg.runnable_keys() == ["d1|/a.apk"]
        blob = "\n".join(
            w.text() for w in dlg.findChildren(
                __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel))
        assert "设备不在" in blob
        assert "APK 已移走" in blob
    finally:
        dlg.close()
        dlg.deleteLater()


def test_v6_m5_apk_group_add_and_missing_red(win, tmp_path, monkeypatch):
    """M5：一键加一组可用；组内 APK 文件挪走后标红不静默跳过。"""
    from adbinstall.qt_app import v6_compat as v6
    group = "v6门店标配"
    v6.delete_apk_group(group)
    real_apk = tmp_path / "real.apk"
    real_apk.write_bytes(b"PK\x03\x04")
    missing = str(tmp_path / "gone.apk")
    try:
        assert v6.create_apk_group(group)
        assert v6.add_apk_to_group(group, str(real_apk))
        assert v6.add_apk_to_group(group, missing)
        added, missing_list = win.apk_panel.add_group_paths(group)
        assert added == 1
        assert missing_list == [missing]
        # 挪走的文件进了列表并标红（行提示含“文件已移走”）
        notes = [win.apk_panel.list.itemWidget(
            win.apk_panel.list.item(i)) for i in range(win.apk_panel.list.count())]
        texts = []
        for row in notes:
            if row is not None:
                texts += [w.text() for w in row.findChildren(
                    __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
        assert any("文件已移走" in t for t in texts)
    finally:
        v6.delete_apk_group(group)
        win.apk_panel.remove_paths([str(real_apk), missing])


def test_v6_m6_dashboard_empty_and_stats(app):
    """M6：空历史显示“暂无数据”不报错；有历史时数字与记录对得上。"""
    from adbinstall.qt_app import v6_compat as v6
    from adbinstall.qt_app.dialogs import DashboardDialog
    dlg = DashboardDialog(None, runs=[])
    try:
        blob = "\n".join(w.text() for w in dlg.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel))
        assert "暂无数据" in blob
    finally:
        dlg.close()
        dlg.deleteLater()
    runs = [{"started_at": 1793000000.0, "mode": "adb", "tasks": [
        {"device_id": "d1", "device_name": "小米 14", "package": "com.a",
         "status": "SUCCESS"},
        {"device_id": "d1", "device_name": "小米 14", "package": "com.a",
         "status": "FAILED"},
        {"device_id": "d2", "device_name": "红米", "package": "com.b",
         "status": "SUCCESS"},
    ]}]
    stats = v6.compute_stats(runs)
    assert stats["total_installs"] == 3
    assert abs(stats["success_rate"] - 2 / 3) < 1e-9
    assert stats["top_apks"][0] == {"package": "com.a", "count": 2}
    assert stats["top_devices"][0] == {"device": "小米 14", "count": 2}
    dlg2 = DashboardDialog(None, runs=runs)
    try:
        blob = "\n".join(w.text() for w in dlg2.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel))
        assert "累计安装 3 次" in blob
        assert "成功率 66.7%" in blob
    finally:
        dlg2.close()


def test_v6_m7_merge_scan_results(app):
    """M7：指纹一致的双 IP 合并成一行、两个 IP 都可见；指纹不一致不合并。"""
    from adbinstall.qt_app import v6_compat as v6
    rows = v6.merge_scan_results([
        {"host": "192.168.101.23", "port": 2121, "banner": "MT-ftp",
         "matched_device_id": "R5C0001"},
        {"host": "192.168.101.24", "port": 2121, "banner": "MT-ftp",
         "matched_device_id": "R5C0001"},
        {"host": "192.168.101.30", "port": 2121, "banner": "OTHER-ftp",
         "matched_device_id": "R5C0001"},
        {"host": "192.168.101.40", "port": 2121, "banner": "",
         "matched_device_id": ""},
    ])
    assert len(rows) == 3  # 双 IP 合并 1 行 + 指纹不同 1 行 + 无指纹 1 行
    merged = next(r for r in rows if r["host"] == "192.168.101.23")
    assert merged["ips"] == ["192.168.101.23", "192.168.101.24"]


def test_v6_m8_suggest_concurrency_and_setting(app, monkeypatch):
    """M8：设置里“自动/手动”开关默认手动；自动模式下给建议值与调整原因。"""
    from adbinstall.qt_app import v6_compat as v6
    from adbinstall.qt_app.dialogs import SettingsDialog
    assert core.settings.get("concurrency_mode", "手动") in ("手动", "自动")
    # 核心规则：目标 = min(在线数 8, 上限 8)=8，平均 90 秒偏慢再 -1 得 7，
    # 每次只朝目标走一步：4 -> 5
    suggested, reason = v6.suggest_concurrency(8, 90.0, 4, 8, "auto")
    assert suggested == 5
    assert "并发 +1" in reason and "90" in reason
    kept, reason2 = v6.suggest_concurrency(8, 90.0, 4, 8, "manual")
    assert kept == 4 and "手动模式" in reason2
    # 设置弹窗里开关可改并持久化
    core.settings.set("concurrency_mode", "自动")
    dlg = SettingsDialog(None)
    try:
        assert dlg.concurrency_combo.currentText() == "自动"
        dlg.concurrency_combo.setCurrentText("手动")
        assert dlg._save_and_accept()
        assert core.settings.get("concurrency_mode") == "手动"
    finally:
        dlg.close()
        dlg.deleteLater()
    core.settings.set("concurrency_mode", "手动")
    core.settings.save()


def test_v6_m8_concurrency_mode_reaches_engine(win):
    """M8：设置“自动”时并发模式真传进引擎（InstallOptions.concurrency_mode
    == "auto"，核心 BatchEngine 每批开始前才据此微调），且不改设置上限。"""
    core.settings.set("concurrency_mode", "自动")
    core.settings.set("global_concurrency", 8)
    try:
        opts = win._run_options()
        assert opts["concurrency_mode"] == "auto"
        assert opts["global_concurrency"] == 8
        install_opts = core._install_options(opts)
        assert install_opts.concurrency_mode == "auto"
        assert install_opts.global_concurrency == 8
        core.settings.set("concurrency_mode", "手动")
        assert core._install_options(win._run_options()).concurrency_mode == "manual"
    finally:
        core.settings.set("concurrency_mode", "手动")
        core.settings.save()


def test_v6_s2_low_battery_warning_and_space_block(win, monkeypatch):
    """S2：电量 <15% 装前黄字提示；空间不足时按设置“拦截/只提示”。"""
    import adbinstall.qt_app.main_window as mw_mod
    from adbinstall.models import ConnectionType, DeviceStatus
    dev = _fake_device(1)
    dev.battery_level = 10
    win.device_panel.set_devices([dev])
    win.apk_panel.items["/tmp/fake-test.apk"] = {
        "info": _fake_apk(), "checked": True}
    win.apk_panel._order.append("/tmp/fake-test.apk")
    win.apk_panel._rebuild()
    monkeypatch.setattr(core, "precheck", lambda *a, **k: [])
    monkeypatch.setattr(core, "check_signature_conflicts", lambda apks: [])

    class _DummyThread:
        def isRunning(self):
            return False

    monkeypatch.setattr(mw_mod, "run_in_thread", lambda w: _DummyThread())
    win._on_start_clicked()
    assert "电量低" in win.start_reason.text()
    assert "10%" in win.start_reason.text()
    # 空间不足 + 拦截：不跑
    core.settings.set("space_precheck_mode", "拦截")
    called = []
    monkeypatch.setattr(win, "_begin_run", lambda *a, **k: called.append(True))
    win._pending_start = ([dev], [_fake_apk()])
    win._on_storage_precheck_done(["空间不足：还需 128 MB，设备剩余 40 MB"])
    assert not called
    assert "拦截" in win.results_panel.summary_lbl.text()
    # 空间不足 + 只提示：确认后继续跑
    core.settings.set("space_precheck_mode", "提示")
    monkeypatch.setattr(
        __import__("PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox,
        "question", lambda *a, **k: __import__(
            "PySide6.QtWidgets", fromlist=["QMessageBox"]).QMessageBox.Yes)
    win._pending_start = ([dev], [_fake_apk()])
    win._on_storage_precheck_done(["空间不足：还需 128 MB，设备剩余 40 MB"])
    assert called == [True]
    core.settings.set("space_precheck_mode", "提示")
    core.settings.save()


def test_v6_s4_unstable_device_marked(win):
    """S4：总掉线设备标“连接不稳定”，卡片悬停能看到最近 10 次上下线。"""
    from adbinstall.models import ConnectionType, DeviceStatus
    from adbinstall.qt_app import v6_compat as v6
    did = "V6TEST-UNSTABLE-1"
    try:
        for online in (True, False, False, False, False):  # 最近 5 次里掉线 4 次
            v6.record_device_event(did, online)
        assert v6.is_unstable(did)
        events = v6.recent_events(did, limit=10)
        assert len(events) >= 5
        # 刚记的 5 次在末尾（前面可能有旧跑次的残留，不作数量断言）
        assert [e["event"] for e in events[-5:]] == [
            "online", "offline", "offline", "offline", "offline"]
        dev = _fake_device(9)
        dev.id = did
        win.device_panel.set_devices([dev])
        card = win.device_panel._cards[did]
        labels = [w.text() for w in card.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
        assert any("连接不稳定" in t for t in labels)
        assert "最近上下线" in card.toolTip()
        assert "掉线" in card.toolTip()
    finally:
        # 清掉本测试设备的事件，避免跨跑次残留影响下次断言
        data = v6._load_json(v6.device_history_path(), {})
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            v6._save_json(v6.device_history_path(), {
                "version": 1,
                "events": [e for e in data["events"]
                           if isinstance(e, dict)
                           and e.get("device_id") != did]})


def test_v6_s5_known_pinned_and_ip_change(win):
    """S5：缓存里的设备置顶标“上次扫到”，新扫到的排后面；换 IP 时提示。"""
    from adbinstall.qt_app import v6_compat as v6
    from adbinstall.models import ConnectionType, DeviceStatus
    known = _fake_device(1)
    known.wifi_ip = "192.168.101.101"
    new = _fake_device(2)
    new.wifi_ip = "192.168.101.102"
    v6.record_known_devices([known])
    try:
        win.device_panel.set_devices([new, known])
        assert win.device_panel.devices[0].id == known.id  # 已知置顶
        labels = [w.text() for w in
                  win.device_panel._cards[known.id].findChildren(
                      __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel)]
        assert any("上次扫到" in t for t in labels)
        # 换 IP：旧 .101 -> 新 .107
        moved = _fake_device(1)
        moved.wifi_ip = "192.168.101.107"
        changes = v6.detect_ip_changes([moved])
        assert changes == [{"device_id": known.id,
                            "old_ip": "192.168.101.101",
                            "new_ip": "192.168.101.107"}]
    finally:
        data = v6._load_json(v6.known_devices_path(), {})
        data.pop(known.id, None)
        data.pop(new.id, None)
        v6._save_json(v6.known_devices_path(), data)


def test_v6_s6_split_preflight_blocks(win, tmp_path, monkeypatch):
    """S6：bundletool 不在装前拦住，提示含可点下载链接与存放路径；
    缺 base APK 装前拦住并明说缺什么。"""
    import zipfile
    from adbinstall.apk import bundletool as _bt
    monkeypatch.setattr(core, "precheck", lambda *a, **k: [])
    monkeypatch.setattr(_bt, "find_bundletool", lambda *a, **k: None)
    win.adb_ok = True
    apks_path = tmp_path / "bad.apks"
    with zipfile.ZipFile(apks_path, "w") as zf:
        zf.writestr("toc.pb", b"")  # 容器里一个 APK 都没有 -> 缺 base APK
    from adbinstall.models import ParseStatus
    apk = core.ApkInfo(path=str(apks_path), file_name="bad.apks",
                       file_size=100, package_name="com.example.test",
                       app_name="测试", version_name="1.0", version_code=1,
                       parse_status=ParseStatus.OK, is_split=True,
                       split_kind="apks", split_apks=["split-config.arm64_v8a.apk"])
    problems = win._preflight([], [apk])
    blob = "\n".join(problems)
    assert "bundletool" in blob
    assert "https://github.com/google/bundletool/releases" in blob
    assert "platform-tools" in blob  # 下载后放到哪
    assert "缺 base APK" in blob


def test_v6_s7_results_device_filter_stacked(app):
    """S7：结果表按设备筛选下拉，与状态筛选可叠加。"""
    from adbinstall.qt_app.results_view import ResultsPanel
    panel = ResultsPanel(None)
    rows = [
        {"task_id": "d1|a", "device": "小米 14", "device_id": "d1",
         "apk": "微信", "mode": "ADB", "status": "SUCCESS", "message": "",
         "raw": "", "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d1|b", "device": "小米 14", "device_id": "d1",
         "apk": "支付宝", "mode": "ADB", "status": "FAILED", "message": "x",
         "raw": "", "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
        {"task_id": "d2|a", "device": "红米", "device_id": "d2",
         "apk": "微信", "mode": "ADB", "status": "FAILED", "message": "x",
         "raw": "", "duration": 1.0, "remote_path": "", "progress_text": "",
         "verify": "", "installed_version": ""},
    ]
    panel.set_tasks(rows)
    assert panel.table.rowCount() == 3
    assert "小米 14" in [panel.device_combo.itemText(i)
                        for i in range(panel.device_combo.count())]
    panel.device_combo.setCurrentText("小米 14")
    assert panel.table.rowCount() == 2
    panel.filter_combo.setCurrentText("失败")  # 与状态筛选叠加
    assert panel.table.rowCount() == 1
    assert panel.table.item(0, 0).text() == "小米 14"
    assert panel.table.item(0, 1).text() == "支付宝"


def test_v6_s8_history_note_search_and_rerun(app, monkeypatch):
    """S8：每条历史可写一句备注，重跑时备注跟着显示，备注可搜索。"""
    from adbinstall.qt_app import v6_compat as v6
    from adbinstall.qt_app.dialogs import HistoryDialog
    rec = {"started_at": 1793000001.0, "ended_at": 1793000061.0, "mode": "adb",
           "devices": ["小米 14"], "apks": ["微信 8.0.55"],
           "success": 1, "pushed": 0, "failed": 0, "tasks": []}
    try:
        v6.set_history_note(rec, "周三门店那批，有 2 台 WiFi 掉线")
        assert v6.get_history_note(rec) == "周三门店那批，有 2 台 WiFi 掉线"
        monkeypatch.setattr(core, "list_history", lambda limit=200: [rec])
        dlg = HistoryDialog(None)
        try:
            dlg.device_edit.setText("门店那批")  # 备注可搜索
            assert dlg.table.rowCount() == 1
            assert "门店那批" in dlg.table.item(0, 7).text()
            dlg.device_edit.setText("不存在的关键词xyz")
            assert dlg.table.rowCount() == 0
        finally:
            dlg.close()
    finally:
        v6.set_history_note(rec, "")


def test_v6_s10_apk_details_sha_and_channel(app, tmp_path):
    """S10：详情弹窗加文件 SHA-256 与渠道（推断不出写“未知渠道”）。"""
    import hashlib
    from adbinstall.qt_app.dialogs import ApkDetailsDialog
    data = b"fake apk content for sha test"
    p = tmp_path / "wechat.apk"
    p.write_bytes(data)
    apk = _fake_apk(str(p))
    dlg = ApkDetailsDialog(None, apk)
    try:
        blob = "\n".join(w.text() for w in dlg.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel))
        assert hashlib.sha256(data).hexdigest() in blob
        assert "未知渠道" in blob
    finally:
        dlg.close()
        dlg.deleteLater()
    p2 = tmp_path / "wechat-应用宝.apk"
    p2.write_bytes(data)
    apk2 = _fake_apk(str(p2))
    dlg2 = ApkDetailsDialog(None, apk2)
    try:
        blob = "\n".join(w.text() for w in dlg2.findChildren(
            __import__("PySide6.QtWidgets", fromlist=["QLabel"]).QLabel))
        assert "应用宝" in blob
    finally:
        dlg2.close()


def test_v6_p2_16_ci_status_and_update_switch_and_tag_rules(win, monkeypatch):
    """新 P2-16：自检补“CI 状态”项（工作流在不在、版本号三处一致否）与修复入口；
    设置里“启动时检查更新”开关默认开，关掉后启动时不查；
    _is_newer_tag 解析失败不提示、忽略预发布 tag。"""
    from adbinstall.qt_app import v6_compat as v6
    from adbinstall.qt_app.dialogs import AboutDialog
    from adbinstall.qt_app.workers import _is_newer_tag
    ci = v6.ci_status()
    assert ci["ci_workflow_exists"] is True
    assert set(ci["versions"]) == {"__init__.py", "assets/version_info.txt",
                                   "adb_installer.spec"}
    assert ci["detail"]
    monkeypatch.setattr(AboutDialog, "_check_update", lambda self: None)
    dlg = AboutDialog(None)
    try:
        names = [c["name"] for c in dlg._run_self_checks()]
        assert "CI 状态" in names
        # 版本三处已一致（bump 已跑，6.1.0）：修复入口应隐藏；不一致时才可见
        assert ci["consistent"] is True
        assert dlg.fix_ci_btn.isHidden()
    finally:
        dlg.close()
        dlg.deleteLater()
    # 设置开关：默认开；关掉后启动时不查（不建 worker，离线不再等 8 秒超时）
    assert core.settings.get("check_update_on_startup", True) is True
    core.settings.set("check_update_on_startup", False)
    win._update_worker = None
    win._check_update_startup()
    assert win._update_worker is None
    core.settings.set("check_update_on_startup", True)
    core.settings.save()
    # _is_newer_tag：解析失败不提示、忽略预发布
    assert _is_newer_tag("v5.1.0", "5.0.0") is True
    assert _is_newer_tag("v5.0.0", "5.0.0") is False
    assert _is_newer_tag("v5.1.0-rc1", "5.0.0") is False
    assert _is_newer_tag("garbage-tag", "5.0.0") is False
    assert _is_newer_tag("", "5.0.0") is False


def test_v6_p2_7_auth_state_no_reconnect(win, monkeypatch):
    """新 P2-7：掉线判定里 unauthorized / no permissions / unknown 不当掉线，
    走授权提示分支，不烧 5 次重连。"""
    import adbinstall.qt_app.main_window as mw_mod
    from adbinstall.models import ConnectionType, DeviceStatus
    dev = core.DeviceInfo(
        id="192.168.101.23:5555", connection_type=ConnectionType.WIFI,
        manufacturer="Xiaomi", model="小米 14", android_version="14",
        sdk_level=34, wifi_ip="192.168.101.23", is_online=True,
        is_selected=True, status=DeviceStatus.ONLINE)
    win.device_panel.set_devices([dev])
    core.settings.set("saved_wifi_devices", ["192.168.101.23:5555"])
    core.settings.save()
    calls = []
    monkeypatch.setattr(win._wifi_reconnect, "device_offline",
                        lambda d: calls.append(d.id))
    win._watcher_snapshot = {"192.168.101.23:5555": "device"}
    win._on_watcher_snapshot({"192.168.101.23:5555": "unauthorized"})
    assert calls == []
    assert any("未授权" in ln for ln in win.results_panel._log_lines)
    win._watcher_snapshot = {"192.168.101.23:5555": "device"}
    win._on_watcher_snapshot({"192.168.101.23:5555": "offline"})
    assert calls == ["192.168.101.23:5555"]
    core.settings.set("saved_wifi_devices", [])
    core.settings.save()


def test_v6_f31_status_text_alignment(app):
    """F31：Qt 的状态文本表与核心一致（短词 → 展示文案的同一映射），
    且与 Tk 的 RESULT_TEXT 逐项一致（去图标/省略号后）。"""
    from adbinstall.models import InstallStatus
    from adbinstall.qt_app.results_view import STATUS_TEXT, status_text_alignment
    from adbinstall.tk_app.main_window import RESULT_TEXT as _tk_text
    align = status_text_alignment()
    assert set(align) == {s.value for s in InstallStatus}
    assert all(v["matches_core"] for v in align.values())
    assert "已送达，待手动安装" in align["PUSHED"]["qt"]
    assert "未校验" in align["UNVERIFIED"]["qt"]
    import re as _re
    def _norm(t: str) -> str:
        return _re.sub(r"[✓✗⚠…\s]", "", t)
    for st in InstallStatus:
        assert _norm(STATUS_TEXT[st.value][0]) == _norm(_tk_text[st])


def test_v6_m10_scan_50_subprocess(app, tmp_path):
    """M10：Qt 冒烟里连续扫 50 次、0 段错误（走真实线程池 + 真实 TCP 探针；
    用 subprocess 跑，避免一次段错误杀死整个 pytest 进程）。"""
    import subprocess
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    script = tmp_path / "scan50.py"
    script.write_text(
        "import os, sys, tempfile\n"
        "from pathlib import Path\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        f"sys.path.insert(0, {repo_root!r})\n"
        "from PySide6.QtCore import QEventLoop, QTimer\n"
        "from PySide6.QtWidgets import QApplication\n"
        "from adbinstall.qt_app import core_adapter as core\n"
        "from adbinstall.qt_app.workers import FtpScanWorker, run_in_thread\n"
        "core.SCAN_CACHE_PATH = Path(tempfile.mkdtemp()) / 'ftp_scan_cache.json'\n"
        "app = QApplication.instance() or QApplication(sys.argv)\n"
        "done = 0\n"
        "for i in range(50):\n"
        "    w = FtpScanWorker('127.0.0.1/32', ports=(2121,))\n"
        "    loop = QEventLoop()\n"
        "    t = QTimer(); t.setSingleShot(True); t.timeout.connect(loop.quit)\n"
        "    w.scan_finished.connect(lambda _r: loop.quit())\n"
        "    w.error.connect(lambda _e: loop.quit())\n"
        "    w.finished.connect(loop.quit)\n"
        "    th = run_in_thread(w)\n"
        "    t.start(30000); loop.exec(); t.stop()\n"
        "    th.wait(5000)\n"
        "    done += 1\n"
        "print(f'SCAN50 done={done}')\n"
        "sys.exit(0 if done == 50 else 1)\n",
        encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True,
        timeout=300, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SCAN50 done=50" in proc.stdout
