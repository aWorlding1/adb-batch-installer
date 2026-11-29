"""v4 核心回归：v4-audit.md §2 的 P1/P2 修法。

P1-2 FTP remote_path 拼接、P1-3 BatchEngine 子引擎异常、
P2-1 verify timeout 死参、P2-2 uninstall_and_reinstall 三处、
P2-3 预设去重、P2-4 预设备注歧义、P2-5 history.prune 脏记录、
P2-6 FTP 任务 apk 为 None、P2-7 ADB 任务 device 为 None、
P2-8 unverified 口径统一、P2-11 installed_version_report 删除、
P2-15 _rename_atomic 备份删失败记 warning。
"""
import logging
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_v3_ftp import FakeFtpServer, _conn

from adbinstall.core.batch_engine import BatchEngine, summarize_by_mode, summarize_tasks
from adbinstall.core.device_manager import DeviceManager
from adbinstall.core.ftp_engine import FtpPushEngine, join_remote_path
from adbinstall.core.history import HistoryStore
from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks)
from adbinstall.core.presets import Preset, PresetApk, PresetDevice, PresetStore
from adbinstall.ftp.client import FtpConnection
from adbinstall.models import (ApkInfo, ConnectionType, DeviceInfo, DeviceStatus,
                               FtpEndpoint, InstallMode, InstallStatus, InstallTask,
                               VerificationStatus)


def _dev(id_, conn=ConnectionType.USB, status=DeviceStatus.ONLINE, remark=""):
    return DeviceInfo(id=id_, connection_type=conn, model="M", status=status,
                      remark=remark)


def _apk(path, pkg="com.example.app", vn="1.0", vc=42, size=1000):
    return ApkInfo(path=path, file_name=path.split("/")[-1], file_size=size,
                   package_name=pkg, version_name=vn, version_code=vc)


def _ftp_task(local_path, remote_dir=""):
    dev = _dev("127.0.0.1:2121", ConnectionType.FTP_ONLY)
    apk = ApkInfo(path=str(local_path), file_name="app.apk", file_size=2000)
    return InstallTask(id="ftp-t", device=dev, apk=apk, mode=InstallMode.FTP)


# ---------------------------------------------------------------------------
# P1-2：FTP“设备上位置”路径拼接
# ---------------------------------------------------------------------------
def test_p1_2_join_remote_path_no_trailing_slash():
    assert join_remote_path("/sdcard/Download", "app.apk") == "/sdcard/Download/app.apk"


def test_p1_2_join_remote_path_with_trailing_slash():
    assert join_remote_path("/sdcard/Download/", "app.apk") == "/sdcard/Download/app.apk"


def test_p1_2_join_remote_path_empty_dir():
    assert join_remote_path("", "app.apk") == "/app.apk"
    assert join_remote_path(None, "app.apk") == "/app.apk"


def test_p1_2_engine_remote_path_and_message(tmp_path):
    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"Z" * 2000)
        ep = FtpEndpoint(host="127.0.0.1", port=srv.port,
                         remote_dir="/sdcard/Download")
        engine = FtpPushEngine(endpoints={ep.key: ep},
                               connection_factory=lambda _ep: _conn(srv))
        dev = _dev("127.0.0.1:2121", ConnectionType.FTP_ONLY)
        dev.ftp_endpoint_key = ep.key  # 否则 endpoint_for 走 id 端口回落，丢 remote_dir
        task = InstallTask(id="ftp-t", device=dev,
                           apk=ApkInfo(path=str(local), file_name="app.apk",
                                       file_size=2000),
                           mode=InstallMode.FTP)
        engine.run([task])
        assert task.status == InstallStatus.PUSHED
        assert task.remote_path == "/sdcard/Download/app.apk"
        assert "/sdcard/Download/app.apk" in task.message
        assert "Downloadapp.apk" not in task.message
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# P1-3：BatchEngine 子引擎异常
# ---------------------------------------------------------------------------
class _RaisingEngine:
    """run() 直接抛错的子引擎桩。"""

    def __init__(self):
        self.on_task = None
        self.on_log = None
        self.tasks = []

    def run(self, tasks):
        raise RuntimeError("模拟引擎崩溃")

    def cancel(self):
        pass

    def pause(self):
        pass

    def resume(self):
        pass

    @property
    def is_paused(self):
        return False


class _OkFtpEngine:
    """走真实 FakeFtpServer 的 FTP 引擎（另一组必须正常跑完）。"""

    def __init__(self, srv):
        self._srv = srv
        self.on_task = None
        self.on_log = None
        self.tasks = []

    def run(self, tasks):
        ep = FtpEndpoint(host="127.0.0.1", port=self._srv.port)
        eng = FtpPushEngine(endpoints={"127.0.0.1:2121": ep},
                            connection_factory=lambda _ep: _conn(self._srv))
        return eng.run(tasks)

    def cancel(self):
        pass

    def pause(self):
        pass

    def resume(self):
        pass

    @property
    def is_paused(self):
        return False


def test_p1_3_adb_engine_raises_ftp_group_survives(tmp_path):
    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        store = HistoryStore(path=tmp_path / "history.json")
        batch = BatchEngine(_RaisingEngine(), _OkFtpEngine(srv), history_store=store)
        local = tmp_path / "app.apk"
        local.write_bytes(b"Z" * 2000)
        adb_tasks = build_tasks([_dev("USB1")], [_apk("/a.apk"), _apk("/b.apk")])
        ftp_tasks = [_ftp_task(local)]
        summary = batch.run(adb_tasks + ftp_tasks)
        # FTP 组结果仍在
        assert ftp_tasks[0].status == InstallStatus.PUSHED
        assert summary.pushed == 1
        # 失败组任务全标 FAILED，message 写清异常
        assert all(t.status == InstallStatus.FAILED for t in adb_tasks)
        assert all("模拟引擎崩溃" in t.message for t in adb_tasks)
        assert summary.failed == 2
        assert summary.by_mode["ADB"]["failed"] == 2
        assert batch.group_errors.get("adb") == "模拟引擎崩溃"
        # 历史不记残缺汇总
        assert store.list_runs() == []
    finally:
        srv.stop()


def test_p1_3_ftp_engine_raises_adb_group_survives(tmp_path):
    store = HistoryStore(path=tmp_path / "history.json")
    adb_engine = InstallEngine(
        "adb", InstallOptions(verify_after_install=False),
        executor=lambda t, c: (True, "安装成功", "Success"))
    batch = BatchEngine(adb_engine, _RaisingEngine(), history_store=store)
    adb_tasks = build_tasks([_dev("USB1")], [_apk("/a.apk")])
    ftp_tasks = [_ftp_task(tmp_path / "app.apk")]
    summary = batch.run(adb_tasks + ftp_tasks)
    assert adb_tasks[0].status == InstallStatus.SUCCESS
    assert summary.success == 1
    assert all(t.status == InstallStatus.FAILED for t in ftp_tasks)
    assert "模拟引擎崩溃" in ftp_tasks[0].message
    assert summary.failed == 1
    assert batch.group_errors.get("ftp") == "模拟引擎崩溃"
    assert store.list_runs() == []  # 组异常不记历史


def test_p1_3_no_group_error_records_history(tmp_path):
    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        store = HistoryStore(path=tmp_path / "history.json")
        adb_engine = InstallEngine(
            "adb", InstallOptions(verify_after_install=False),
            executor=lambda t, c: (True, "安装成功", "Success"))
        batch = BatchEngine(adb_engine, _OkFtpEngine(srv), history_store=store)
        local = tmp_path / "app.apk"
        local.write_bytes(b"Z" * 2000)
        tasks = build_tasks([_dev("USB1")], [_apk("/a.apk")]) + [_ftp_task(local)]
        summary = batch.run(tasks)
        assert summary.success == 1 and summary.pushed == 1
        assert batch.group_errors == {}
        assert len(store.list_runs()) == 1  # 无异常时正常记一条合并历史
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# P2-1：verify_tasks 的 timeout 真传下去
# ---------------------------------------------------------------------------
def test_p2_1_verify_tasks_passes_timeout():
    seen = {}

    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            seen["timeout"] = timeout
            return ("1.0", 42)

    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           client=StubClient())
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.verify_tasks(tasks, timeout=10.0)
    assert seen["timeout"] == 10.0
    assert tasks[0].verification == VerificationStatus.VERIFIED
    # 默认仍是 5 秒
    engine.verify_tasks(tasks)
    assert seen["timeout"] == 5.0


# ---------------------------------------------------------------------------
# P2-2：uninstall_and_reinstall 三处
# ---------------------------------------------------------------------------
class _UninstallStubClient:
    def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
        return ("1.0", 42)

    def uninstall(self, device_id, package, keep_data=False, cancel=None):
        return True, "Success"


def _reinstall_engine(conn=ConnectionType.USB, usb=1, wifi=3):
    engine = InstallEngine(
        "adb", InstallOptions(verify_after_install=False,
                              usb_concurrency=usb, wifi_concurrency=wifi),
        executor=lambda t, c: (True, "安装成功", "Success"),
        client=_UninstallStubClient())
    return engine


def test_p2_2_uninstall_uses_connection_type_concurrency(monkeypatch):
    import adbinstall.core.install_engine as ie

    seen = []
    real_sem = threading.Semaphore

    def recording_sem(value=1):
        seen.append(value)
        return real_sem(value)

    monkeypatch.setattr(ie.threading, "Semaphore", recording_sem)
    wifi_engine = _reinstall_engine(ConnectionType.WIFI, usb=1, wifi=3)
    task = build_tasks([_dev("192.168.1.10:5555", ConnectionType.WIFI)],
                       [_apk("/a.apk")])[0]
    ok, _ = wifi_engine.uninstall_and_reinstall(task)
    assert ok is True
    assert 3 in seen  # WiFi 设备按 wifi_concurrency，不恒用 usb_concurrency

    seen.clear()
    usb_engine = _reinstall_engine(ConnectionType.USB, usb=1, wifi=3)
    task = build_tasks([_dev("USB1", ConnectionType.USB)], [_apk("/a.apk")])[0]
    ok, _ = usb_engine.uninstall_and_reinstall(task)
    assert ok is True
    assert 1 in seen  # USB 设备按 usb_concurrency


def test_p2_2_uninstall_resets_cancel_requested():
    engine = _reinstall_engine()
    task = build_tasks([_dev("D1")], [_apk("/a.apk")])[0]
    task.cancel_requested = True  # 曾被单任务取消过
    ok, _ = engine.uninstall_and_reinstall(task)
    assert ok is True
    assert task.status == InstallStatus.SUCCESS  # 不再立刻又被标 SKIPPED


def test_p2_2_uninstall_clears_stale_cancel_event():
    from adbinstall.core.cancel import TaskCanceller

    engine = _reinstall_engine()
    task = build_tasks([_dev("D1")], [_apk("/a.apk")])[0]
    # 模拟上一批取消后残留状态：全局事件置位 + 该任务在 canceller 里已登记取消
    engine._canceller = TaskCanceller(engine.cancel_event)
    engine._canceller.cancel_task(task.id)
    engine.cancel_event.set()
    ok, _ = engine.uninstall_and_reinstall(task)
    assert ok is True
    assert task.status == InstallStatus.SUCCESS  # 直接调用也不应立刻判取消


# ---------------------------------------------------------------------------
# P2-5：history.prune 脏记录 + BatchEngine 历史写失败记 warning
# ---------------------------------------------------------------------------
def test_p2_5_prune_dirty_record_does_not_lose_history(tmp_path, caplog):
    store = HistoryStore(path=tmp_path / "history.json")
    good = {"started_at": 9999999999, "ended_at": 9999999999, "total": 1}
    dirty = {"started_at": "不是时间", "ended_at": "也不是时间", "total": 9}
    store._runs = [good, dirty]
    with caplog.at_level(logging.WARNING, logger="adbinstall.core.history"):
        removed = store.prune()
    assert removed == 1  # 只清掉脏记录，不抛错
    assert store._runs == [good]
    # 本次运行仍能记上（record_run 里 prune 在 _save 之前）
    store.record_run({"started_at": 9999999999, "ended_at": 9999999999,
                      "total": 2})
    assert len(store.list_runs()) == 2


def test_p2_5_batch_history_failure_logs_warning(tmp_path, caplog):
    class FailingStore:
        def record_run(self, record):
            raise OSError("磁盘写失败")

    adb_engine = InstallEngine(
        "adb", InstallOptions(verify_after_install=False),
        executor=lambda t, c: (True, "安装成功", "Success"))
    batch = BatchEngine(adb_engine, _RaisingEngine(), history_store=FailingStore())
    # 只跑 ADB 组（FTP 引擎桩会抛错，但这里不传 FTP 任务就不跑它）
    tasks = build_tasks([_dev("USB1")], [_apk("/a.apk")])
    with caplog.at_level(logging.WARNING, logger="adbinstall.core.batch_engine"):
        summary = batch.run(tasks)
    assert summary.success == 1  # 历史写失败不影响安装结果
    assert any("写安装历史失败" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")


# ---------------------------------------------------------------------------
# P2-3：预设 resolve 去重
# ---------------------------------------------------------------------------
def test_p2_3_preset_resolve_dedupes_same_device(tmp_path, caplog):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = Preset(name="t", devices=[
        PresetDevice(device_id="D1", remark="柜台"),
        PresetDevice(device_id="", remark="柜台"),  # 同一台设备，第二条按备注命中
    ], apks=[PresetApk(package_name="com.example.app", version_code=42),
             PresetApk(package_name="com.example.app", version_code=42)])
    dev = _dev("D1", remark="柜台")
    with caplog.at_level(logging.INFO, logger="adbinstall.core.presets"):
        resolved = store.resolve(preset, [dev], [_apk("/a.apk")])
    assert len(resolved["devices"]) == 1  # 同一设备只保留第一次匹配
    assert len(resolved["apks"]) == 1     # 同一 APK 只保留第一次匹配
    assert resolved["missing_devices"] == []
    assert any("去重" in r.getMessage() for r in caplog.records)


def test_p2_3_preset_build_tasks_no_duplicate_ids(tmp_path):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = Preset(name="t", devices=[
        PresetDevice(device_id="D1"), PresetDevice(device_id="D1")],
        apks=[PresetApk(package_name="com.example.app", version_code=42)])
    resolved = store.resolve(preset, [_dev("D1")], [_apk("/a.apk")])
    tasks = build_tasks(resolved["devices"], resolved["apks"])
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids)) == 1


# ---------------------------------------------------------------------------
# P2-4：预设备注回落歧义
# ---------------------------------------------------------------------------
def test_p2_4_remark_ambiguous_goes_to_missing(tmp_path, caplog):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = Preset(name="t",
                    devices=[PresetDevice(device_id="", remark="柜台")],
                    apks=[])
    devs = [_dev("D1", remark="柜台"), _dev("D2", remark="柜台")]
    with caplog.at_level(logging.WARNING, logger="adbinstall.core.presets"):
        resolved = store.resolve(preset, devs, [])
    assert resolved["devices"] == []  # 不静默取第一台
    assert len(resolved["missing_devices"]) == 1
    assert resolved["missing_devices"][0].ambiguous is True  # 标“歧义未匹配”
    assert resolved["missing_devices"][0].remark == "柜台"


def test_p2_4_exact_serial_wins_over_ambiguous_remark(tmp_path):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = Preset(name="t",
                    devices=[PresetDevice(device_id="D1", remark="柜台")],
                    apks=[])
    devs = [_dev("D1", remark="柜台"), _dev("D2", remark="柜台")]
    resolved = store.resolve(preset, devs, [])
    assert len(resolved["devices"]) == 1
    assert resolved["devices"][0].id == "D1"  # 序列号精确匹配优先
    assert resolved["missing_devices"] == []


def test_p2_4_single_remark_match_still_works(tmp_path):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = Preset(name="t",
                    devices=[PresetDevice(device_id="", remark="柜台")],
                    apks=[])
    resolved = store.resolve(preset, [_dev("D1", remark="柜台")], [])
    assert len(resolved["devices"]) == 1
    assert resolved["devices"][0].id == "D1"


# ---------------------------------------------------------------------------
# P2-6：FTP 任务 apk 为 None
# ---------------------------------------------------------------------------
def test_p2_6_ftp_task_without_apk_is_human_failure():
    engine = FtpPushEngine(endpoints={})
    task = InstallTask(id="t", device=_dev("127.0.0.1:2121", ConnectionType.FTP_ONLY),
                       apk=None, mode=InstallMode.FTP)
    engine.run([task])
    assert task.status == InstallStatus.FAILED
    assert "缺少 APK" in task.message
    assert "NoneType" not in task.message  # 绝不把原文 AttributeError 进 UI


# ---------------------------------------------------------------------------
# P2-7：ADB 任务 device 为 None
# ---------------------------------------------------------------------------
def test_p2_7_adb_task_without_device_fails_only_itself():
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=lambda t, c: (True, "安装成功", "Success"))
    bad = InstallTask(id="bad", device=None, apk=_apk("/bad.apk"),
                      mode=InstallMode.ADB)
    good = build_tasks([_dev("D1")], [_apk("/a.apk")])[0]
    summary = engine.run([bad, good])  # 不抛 AttributeError
    assert bad.status == InstallStatus.FAILED
    assert "缺少设备信息" in bad.message
    assert good.status == InstallStatus.SUCCESS
    assert summary.success == 1 and summary.failed == 1


# ---------------------------------------------------------------------------
# P2-8：summarize_by_mode 与 RunSummary 的 unverified 口径统一
# ---------------------------------------------------------------------------
def test_p2_8_unverified_counts_match_summary():
    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           verifier=lambda t: VerificationStatus.UNVERIFIED)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk")])
    summary = engine.run(tasks)
    assert summary.unverified == 2  # M1 核对查不到
    by_mode = summarize_by_mode(tasks)
    assert by_mode["ADB"]["unverified"] == 2  # by_mode 里也要体现
    assert by_mode["ADB"]["unverified"] == summary.unverified
    # summarize_tasks 同口径
    assert summarize_tasks(tasks)["unverified"] == summary.unverified


def test_p2_8_status_unverified_counted_once():
    tasks = build_tasks([_dev("D1", ConnectionType.FTP_ONLY)], [_apk("/a.apk")])
    tasks[0].mode = InstallMode.FTP
    tasks[0].status = InstallStatus.UNVERIFIED  # FTP 未校验（verification 仍 UNCHECKED）
    by_mode = summarize_by_mode(tasks)
    assert by_mode["FTP"]["unverified"] == 1  # 只计一次，不重复计
    assert summarize_tasks(tasks)["unverified"] == 1


# ---------------------------------------------------------------------------
# P2-11：installed_version_report 已删除（死代码）
# ---------------------------------------------------------------------------
def test_p2_11_installed_version_report_removed():
    assert not hasattr(DeviceManager, "installed_version_report")
    # M4 的调用方走 get_installed_versions
    assert hasattr(DeviceManager, "get_installed_versions")


# ---------------------------------------------------------------------------
# P2-15：_rename_atomic 备份删失败记 warning 且写清残留路径
# ---------------------------------------------------------------------------
def test_p2_15_rename_backup_delete_failure_warns_with_path(caplog):
    class StubFtp:
        def size(self, name):
            return 100  # 正式文件存在 -> 建备份

        def rename(self, src, dst):
            return None  # 改名都成功

        def delete(self, name):
            raise OSError("550 删不掉")

    conn = FtpConnection(FtpEndpoint(host="127.0.0.1", port=2121))
    conn.ftp = StubFtp()
    with caplog.at_level(logging.WARNING, logger="adbinstall.ftp.client"):
        conn._rename_atomic("app.apk.part-x", "app.apk")  # 不抛错
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warnings, "备份删失败应记 warning"
    assert ".bak-" in warnings[0].getMessage()  # 残留备份路径写进日志
    assert "app.apk.bak-" in warnings[0].getMessage()
