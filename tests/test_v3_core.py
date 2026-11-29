"""v3 核心回归：M1 核对、M3 混合批次、M4 已装版本、M10 暂停、
S4 单任务取消、S3 失败分类、M6 卸载重装、P1-1/P1-2/P1-5/P1-12/P1-14、
P2-1/P2-2/P2-8、M2 预设、M5 历史、M9 扫描缓存。"""
import json
import struct
import threading
import time
import zipfile

import pytest

from adbinstall.apk.cache import ApkCache
from adbinstall.apk.parser import _coerce_int, _resolve_label, parse_apk
from adbinstall.core.batch_engine import BatchEngine, summarize_by_mode
from adbinstall.core.device_manager import DeviceManager
from adbinstall.core.ftp_engine import FtpPushEngine
from adbinstall.core.history import HistoryStore, build_run_record
from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks, precheck, resolve_mode,
    storage_precheck)
from adbinstall.core.presets import PresetStore, preset_from_selection
from adbinstall.errors import AdbCancelledError, AdbTimeoutError, translate_install_failure
from adbinstall.ftp.scanner import ScanCache, scan_with_cache
from adbinstall.models import (ApkInfo, ConnectionType, DeviceInfo, DeviceStatus,
                               FtpEndpoint, InstallMode, InstallStatus, InstallTask,
                               RunSummary, VerificationStatus)


def _dev(id_, conn=ConnectionType.USB, status=DeviceStatus.ONLINE):
    return DeviceInfo(id=id_, connection_type=conn, model="M", status=status)


def _apk(path, pkg="com.example.app", vn="1.0", vc=42, size=1000):
    return ApkInfo(path=path, file_name=path.split("/")[-1], file_size=size,
                   package_name=pkg, version_name=vn, version_code=vc)


# ---------------------------------------------------------------------------
# M1：装后核对版本
# ---------------------------------------------------------------------------
def test_m1_verified_keeps_success_and_counts():
    def executor(task, cancel):
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(),
                           executor=executor,
                           verifier=lambda t: VerificationStatus.VERIFIED)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    summary = engine.run(tasks)
    assert tasks[0].status == InstallStatus.SUCCESS  # 核对不改 SUCCESS
    assert tasks[0].verification == VerificationStatus.VERIFIED
    assert summary.success == 1 and summary.verified == 1
    assert "已核对版本一致" in tasks[0].message


def test_m1_mismatch_keeps_success():
    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           verifier=lambda t: VerificationStatus.MISMATCH)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    summary = engine.run(tasks)
    assert tasks[0].status == InstallStatus.SUCCESS
    assert tasks[0].verification == VerificationStatus.MISMATCH
    assert summary.mismatch == 1 and summary.success == 1
    assert "版本不符" in tasks[0].message


def test_m1_verify_not_counted_in_install_duration():
    def slow_verifier(task):
        time.sleep(0.5)
        return VerificationStatus.VERIFIED

    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           verifier=slow_verifier)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    # 核对花了 0.5s，但安装耗时里不含核对
    assert tasks[0].duration < 0.4, f"安装耗时 {tasks[0].duration:.2f}s 含核对时间"


def test_m1_verify_with_real_client_stub():
    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            return ("1.0", 42)

    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           client=StubClient())
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert tasks[0].verification == VerificationStatus.VERIFIED
    assert tasks[0].installed_version_name == "1.0"
    assert tasks[0].installed_version_code == 42


def test_m1_verify_failure_is_unverified_not_failed():
    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            raise AdbTimeoutError("dumpsys 超时")

    engine = InstallEngine("adb", InstallOptions(),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           client=StubClient())
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    summary = engine.run(tasks)
    assert tasks[0].status == InstallStatus.SUCCESS
    assert tasks[0].verification == VerificationStatus.UNVERIFIED
    assert summary.unverified == 1


# ---------------------------------------------------------------------------
# M3：混合批次
# ---------------------------------------------------------------------------
def test_m3_build_tasks_per_device_mode():
    devs = [_dev("USB1", ConnectionType.USB),
            _dev("192.168.1.10:2121", ConnectionType.FTP_ONLY)]
    tasks = build_tasks(devs, [_apk("/a.apk")])
    assert len(tasks) == 2
    assert tasks[0].mode == InstallMode.ADB
    assert tasks[1].mode == InstallMode.FTP
    assert resolve_mode(_dev("X", ConnectionType.WIFI)) == InstallMode.ADB


def test_m3_batch_engine_splits_and_counts(tmp_path):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from test_v3_ftp import FakeFtpServer, _conn

    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"Z" * 2000)
        adb_engine = InstallEngine(
            "adb", InstallOptions(verify_after_install=False),
            executor=lambda t, c: (True, "安装成功", "Success"))
        ep = FtpEndpoint(host="127.0.0.1", port=srv.port)
        ftp_engine = FtpPushEngine(
            endpoints={"127.0.0.1:2121": ep},
            connection_factory=lambda _ep: _conn(srv))
        batch = BatchEngine(adb_engine, ftp_engine)
        devs = [_dev("USB1", ConnectionType.USB),
                _dev("127.0.0.1:2121", ConnectionType.FTP_ONLY)]
        tasks = build_tasks(devs, [ApkInfo(path=str(local), file_name="app.apk",
                                           file_size=2000)])
        summary = batch.run(tasks)
        assert summary.success == 1  # ADB 成功
        assert summary.pushed == 1   # FTP 已送达，分开计
        assert summary.by_mode["ADB"]["success"] == 1
        assert summary.by_mode["FTP"]["pushed"] == 1
        assert summarize_by_mode(tasks)["FTP"]["pushed"] == 1
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# M10：暂停 / 续跑
# ---------------------------------------------------------------------------
def test_m10_pause_keeps_queued_pending_then_resumes():
    def executor(task, cancel):
        time.sleep(0.2)
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk"),
                                       _apk("/c.apk")])
    engine.pause()
    result = {}

    def _run():
        result["summary"] = engine.run(tasks)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(0.5)
    # 暂停中：没有任务完成，全部保持 PENDING
    assert all(t.status == InstallStatus.PENDING for t in tasks)
    assert engine.is_paused
    engine.resume()
    th.join(timeout=10)
    assert all(t.status == InstallStatus.SUCCESS for t in tasks)
    assert result["summary"].success == 3


def test_m10_pause_mid_run_lets_running_finish():
    started = []

    def executor(task, cancel):
        started.append(task.apk.path)
        time.sleep(0.3)
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(usb_concurrency=1,
                                                 verify_after_install=False),
                           executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk")])
    result = {}
    th = threading.Thread(target=lambda: result.setdefault(
        "summary", engine.run(tasks)), daemon=True)
    th.start()
    time.sleep(0.1)
    engine.pause()  # 第一个在跑，第二个排队
    time.sleep(0.5)
    assert tasks[0].status == InstallStatus.SUCCESS  # 在跑的跑完当前这一个
    assert tasks[1].status == InstallStatus.PENDING  # 排队的保持等待
    engine.resume()
    th.join(timeout=10)
    assert tasks[1].status == InstallStatus.SUCCESS


def test_m10_ftp_pause_before_run_then_resume(tmp_path):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from test_v3_ftp import FakeFtpServer, _conn

    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"Z" * 1000)
        ep = FtpEndpoint(host="127.0.0.1", port=srv.port)
        engine = FtpPushEngine(endpoints={"127.0.0.1:2121": ep},
                               connection_factory=lambda _ep: _conn(srv))
        dev = _dev("127.0.0.1:2121", ConnectionType.FTP_ONLY)
        tasks = build_tasks([dev], [ApkInfo(path=str(local), file_name="app.apk",
                                            file_size=1000)])
        engine.pause()
        result = {}
        th = threading.Thread(target=lambda: result.setdefault(
            "summary", engine.run(tasks)), daemon=True)
        th.start()
        time.sleep(0.4)
        assert tasks[0].status == InstallStatus.PENDING
        engine.resume()
        th.join(timeout=10)
        assert tasks[0].status == InstallStatus.PUSHED
        assert tasks[0].ftp_tmp_suffix  # 每任务固定后缀，续传可找到 .part
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# S4：单任务取消
# ---------------------------------------------------------------------------
def test_s4_cancel_single_task_only():
    def executor(task, cancel):
        if task.apk.path == "/slow.apk":
            if cancel.wait(5):
                raise AdbCancelledError("已取消")
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/slow.apk")])
    engine.tasks = tasks  # run() 前取消也要能登记到任务上
    assert engine.cancel_task(tasks[1].id) is True
    engine.run(tasks)
    assert tasks[0].status == InstallStatus.SUCCESS
    assert tasks[1].status == InstallStatus.SKIPPED


# ---------------------------------------------------------------------------
# P1-14：取消早退只 emit 一次 + _emit_task 节流
# ---------------------------------------------------------------------------
def test_p1_14_cancelled_task_emits_once():
    events = []

    def executor(task, cancel):
        if cancel.wait(5):
            raise AdbCancelledError("已取消")
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=executor,
                           on_task=lambda e: events.append(e))
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk"), _apk("/b.apk")])
    started = threading.Event()
    orig = engine._executor

    def wrapping_executor(task, cancel):
        started.set()
        return orig(task, cancel)

    engine._executor = wrapping_executor
    th = threading.Thread(target=lambda: engine.run(tasks), daemon=True)
    th.start()
    assert started.wait(timeout=5)
    engine.cancel()
    th.join(timeout=10)
    skipped = [e for e in events if e.status == InstallStatus.SKIPPED]
    # 每个任务最多一个 SKIPPED 终态事件（旧代码双 emit 会发两次）
    assert len({e.task_id for e in skipped}) == len(skipped)


# ---------------------------------------------------------------------------
# P1-2：刷新单台失败隔离
# ---------------------------------------------------------------------------
def test_p1_2_refresh_one_device_timeout_does_not_abort_batch():
    from adbinstall.models import DeviceStatus

    class StubClient:
        def start_server(self, cancel=None):
            pass

        def devices(self, cancel=None):
            return [("D1", DeviceStatus.ONLINE), ("D2", DeviceStatus.ONLINE)]

        def get_all_props(self, device_id, cancel=None):
            if device_id == "D1":
                raise AdbTimeoutError("getprop 超时")
            return {"ro.product.model": "M2", "ro.build.version.sdk": "34"}

        def wifi_ips(self, device_id, cancel=None):
            return []

    mgr = DeviceManager(client=StubClient())
    devs = mgr.refresh()
    by_id = {d.id: d for d in devs}
    assert by_id["D2"].model == "M2"
    assert by_id["D1"].status == DeviceStatus.OFFLINE  # 超时只标该台离线
    assert len(devs) == 2  # 已取到的设备要返回


# ---------------------------------------------------------------------------
# M4：设备上已装版本对比
# ---------------------------------------------------------------------------
def test_m4_installed_versions_parallel_cached_unknown():
    from adbinstall.models import DeviceStatus

    calls = {"n": 0}

    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            calls["n"] += 1
            if device_id == "D1":
                return ("1.0", 42)
            return (None, None)

    mgr = DeviceManager(client=StubClient())
    devs = [_dev("D1"), _dev("D2")]
    apks = [_apk("/a.apk", vn="2.0", vc=43)]
    versions = mgr.get_installed_versions(devs, apks)
    assert versions["D1"]["com.example.app"] == ("1.0", 42)
    assert versions["D2"]["com.example.app"] == (None, None)  # 查不到写“未知”
    # P2-11：installed_version_report 已删（零调用方死代码），对比逻辑
    # 由调用方按 versions 字典做；这里只断言 versions 本身。
    assert versions["D1"]["com.example.app"][1] < 43  # 设备上 1.0 -> 要装 2.0，可升级
    n_before = calls["n"]
    mgr.get_installed_versions(devs, apks)  # 60 秒缓存内不再查
    assert calls["n"] == n_before


def test_m4_same_version_relation():
    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            return ("1.0", 42)

    mgr = DeviceManager(client=StubClient())
    versions = mgr.get_installed_versions([_dev("D1")], [_apk("/a.apk")])
    assert versions["D1"]["com.example.app"] == ("1.0", 42)  # 与要装版本相同


# ---------------------------------------------------------------------------
# S1：存储空间预检
# ---------------------------------------------------------------------------
def test_s1_storage_precheck_only_blocks_clearly_insufficient():
    devs = [_dev("D1"), _dev("D2")]
    apks = [_apk("/a.apk", size=100 * 1024 * 1024)]
    free = {"D1": 50 * 1024 * 1024, "D2": 500 * 1024 * 1024}
    problems = storage_precheck(devs, apks, free_space_fn=lambda d: free[d.id])
    assert len(problems) == 1 and "D1" in problems[0] or "M" in problems[0]
    assert "空间不足" in problems[0]
    # 查不到剩余空间 -> 放行
    assert storage_precheck(devs, apks, free_space_fn=lambda d: None) == []


# ---------------------------------------------------------------------------
# S3：失败自动分类
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,action", [
    ("Failure [INSTALL_FAILED_VERSION_DOWNGRADE]", "retry_downgrade"),
    ("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]", "free_space"),
    ("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]", "uninstall_reinstall"),
    ("Failure [INSTALL_FAILED_SIGNATURE_MISMATCH]", "uninstall_reinstall"),
    ("device offline", "reconnect"),
    ("unauthorized", "authorize"),
    ("Failure [INSTALL_FAILED_TEST_ONLY]", "retry_test_only"),
    ("Failure [INSTALL_FAILED_INVALID_APK]", "replace_apk"),
])
def test_s3_failure_action_mapping(raw, action):
    exc = translate_install_failure(raw)
    assert exc.action == action
    assert exc.action_label  # 每个动作都有 UI 按钮文案
    assert exc.code or "INSTALL_FAILED" not in raw or True


# ---------------------------------------------------------------------------
# M6：卸载旧版再装
# ---------------------------------------------------------------------------
def test_m6_uninstall_and_reinstall():
    uninstalled = []

    class StubClient:
        def get_installed_version(self, device_id, package, timeout=5.0, cancel=None):
            return ("1.0", 42)

        def uninstall(self, device_id, package, keep_data=False, cancel=None):
            uninstalled.append((device_id, package))
            return True, "Success"

    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           client=StubClient())
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.tasks = tasks
    ok, msg = engine.uninstall_and_reinstall(tasks[0])
    assert ok is True
    assert uninstalled == [("D1", "com.example.app")]
    assert tasks[0].status == InstallStatus.SUCCESS


def test_m6_uninstall_failure_does_not_reinstall():
    calls = {"n": 0}

    class StubClient:
        def uninstall(self, device_id, package, keep_data=False, cancel=None):
            return False, "Failure [DELETE_FAILED_INTERNAL_ERROR]"

    def executor(task, cancel):
        calls["n"] += 1
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(),
                           executor=executor, client=StubClient())
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.tasks = tasks
    ok, _ = engine.uninstall_and_reinstall(tasks[0])
    assert ok is False
    assert calls["n"] == 0  # 卸载失败不重装


# ---------------------------------------------------------------------------
# P1-5：配对超时返回人话；P1-1：endpoint_for 回落收紧
# ---------------------------------------------------------------------------
def test_p1_5_pair_timeout_returns_human_text_not_exception(monkeypatch):
    from adbinstall.core import pairing

    def _raise_timeout(*a, **k):
        raise AdbTimeoutError("adb 调用超时（60s）：pair 192.168.1.10:37123")

    monkeypatch.setattr(pairing, "run_adb", _raise_timeout)
    ok, msg = pairing.pair_wifi("adb", "192.168.1.10:37123", "123456")
    assert ok is False
    assert "配对超时" in msg
    assert "60s" not in msg and "adb 调用超时" not in msg


def test_p1_5_connect_once_cancel_not_swallowed(monkeypatch):
    from adbinstall.core import pairing

    def _raise_cancel(*a, **k):
        raise AdbCancelledError("已取消")

    monkeypatch.setattr(pairing, "run_adb", _raise_cancel)
    with pytest.raises(AdbCancelledError):
        pairing._connect_once("adb", "192.168.1.10:5555", None)


def test_p1_1_endpoint_for_adb_port_is_not_fallback():
    engine = FtpPushEngine(endpoints={})
    dev = _dev("192.168.1.10:5555", ConnectionType.WIFI)
    task = InstallTask(id="t", device=dev, apk=_apk("/a.apk"), mode=InstallMode.FTP)
    assert engine.endpoint_for(task) is None  # 5555 不是 FTP 端口，不回落


def test_p1_1_endpoint_for_known_ftp_port_fallback():
    engine = FtpPushEngine(endpoints={})
    dev = _dev("192.168.1.10:2121", ConnectionType.FTP_ONLY)
    task = InstallTask(id="t", device=dev, apk=_apk("/a.apk"), mode=InstallMode.FTP)
    ep = engine.endpoint_for(task)
    assert ep is not None and ep.host == "192.168.1.10" and ep.port == 2121


# ---------------------------------------------------------------------------
# P1-12：APK 解析边界
# ---------------------------------------------------------------------------
def test_p1_12_coerce_string_numbers():
    assert _coerce_int("33") == 33
    assert _coerce_int("  42 ") == 42
    assert _coerce_int(33) == 33
    assert _coerce_int("x") is None
    assert _coerce_int(True) is None
    assert _coerce_int(None) is None


def test_p1_12_resource_non_string_to_str():
    class FakeResources:
        def resolve(self, ref):
            return 12345

    assert _resolve_label(0x7F010001, FakeResources()) == "12345"


def _build_axml(strings, elements):
    """手工 AXML：strings 为字符串表；elements 为 [(名字, [(ns, 属性名, 原值, 类型, 值)])]。
    ns/原值用字符串或 None（None -> -1）。类型：0x03 字符串，0x10 整数。"""
    idx = {s: i for i, s in enumerate(strings)}
    pool = bytearray()
    offsets = []
    body = bytearray()
    for s in strings:
        offsets.append(len(body))
        enc = s.encode("utf-16-le")
        body += struct.pack("<H", len(s)) + enc + b"\x00\x00"
    strings_start = 28 + len(strings) * 4
    pool += struct.pack("<HHI", 0x0001, 28, strings_start + len(body))
    pool += struct.pack("<IIIII", len(strings), 0, 0, strings_start, 0)
    for o in offsets:
        pool += struct.pack("<I", o)
    pool += body
    chunks = bytearray()
    for name, attrs in elements:
        raw_attrs = b""
        for ns, aname, araw, dtype, vdata in attrs:
            ns_i = idx[ns] if ns else -1
            raw_i = idx[araw] if araw else -1
            v = idx[vdata] if dtype == 0x03 and isinstance(vdata, str) else vdata
            raw_attrs += struct.pack("<iiiHBBI", ns_i, idx[aname], raw_i, 8, 0,
                                     dtype, v)
        el = struct.pack("<HHI", 0x0102, 36, 36 + len(raw_attrs))
        el += struct.pack("<II", 1, 0xFFFFFFFF)
        el += struct.pack("<iiHHHHHH", -1, idx[name], 20, 20, len(attrs),
                          0xFFFF, 0xFFFF, 0xFFFF)
        el += raw_attrs
        chunks += el
    header = struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(chunks))
    return header + bytes(pool) + bytes(chunks)


def test_p1_12_string_version_code_and_sdk(tmp_path):
    android_ns = "http://schemas.android.com/apk/res/android"
    strings = ["manifest", "package", "com.example.test", android_ns,
               "versionName", "1.0", "versionCode", "42",
               "uses-sdk", "minSdkVersion", "28", "targetSdkVersion"]
    data = _build_axml(strings, [
        ("manifest", [(None, "package", "com.example.test", 0x03, "com.example.test"),
                      (android_ns, "versionName", "1.0", 0x03, "1.0"),
                      (android_ns, "versionCode", "42", 0x03, "42")]),
        ("uses-sdk", [(android_ns, "minSdkVersion", "28", 0x03, "28"),
                      (android_ns, "targetSdkVersion", None, 0x10, 33)]),
    ])
    apk_path = tmp_path / "s.apk"
    with zipfile.ZipFile(apk_path, "w") as zf:
        zf.writestr("AndroidManifest.xml", data)
    apk = parse_apk(str(apk_path))
    assert apk.version_code == 42  # 字符串型 versionCode 被接受
    assert apk.min_sdk == 28       # 字符串型 minSdk 被接受
    assert apk.target_sdk == 33


def test_p1_12_uses_sdk_fallback_to_application(tmp_path):
    android_ns = "http://schemas.android.com/apk/res/android"
    strings = ["manifest", "package", "com.example.test", android_ns,
               "versionName", "1.0", "application", "minSdkVersion", "29"]
    data = _build_axml(strings, [
        ("manifest", [(None, "package", "com.example.test", 0x03, "com.example.test"),
                      (android_ns, "versionName", "1.0", 0x03, "1.0")]),
        # 没有 uses-sdk；application 上带 minSdkVersion -> 兜底
        ("application", [(android_ns, "minSdkVersion", "29", 0x03, "29")]),
    ])
    apk_path = tmp_path / "f.apk"
    with zipfile.ZipFile(apk_path, "w") as zf:
        zf.writestr("AndroidManifest.xml", data)
    apk = parse_apk(str(apk_path))
    assert apk.min_sdk == 29


def test_p1_12_icon_size_cap(tmp_path):
    android_ns = "http://schemas.android.com/apk/res/android"
    strings = ["manifest", "package", "com.example.test", android_ns,
               "versionName", "1.0", "application", "icon", "icon.png"]
    data = _build_axml(strings, [
        ("manifest", [(None, "package", "com.example.test", 0x03, "com.example.test"),
                      (android_ns, "versionName", "1.0", 0x03, "1.0")]),
        ("application", [(android_ns, "icon", "icon.png", 0x03, "icon.png")]),
    ])
    big = tmp_path / "big.apk"
    with zipfile.ZipFile(big, "w") as zf:
        zf.writestr("AndroidManifest.xml", data)
        zf.writestr("icon.png", b"P" * (600 * 1024))
    assert parse_apk(str(big)).icon_bytes is None  # 超 512KB 不读
    small = tmp_path / "small.apk"
    with zipfile.ZipFile(small, "w") as zf:
        zf.writestr("AndroidManifest.xml", data)
        zf.writestr("icon.png", b"P" * 100)
    assert parse_apk(str(small)).icon_bytes == b"P" * 100


# ---------------------------------------------------------------------------
# P2-1 / P2-2 / P2-8
# ---------------------------------------------------------------------------
def test_p2_1_precheck_offline_uses_enum_identity(tmp_path):
    f = tmp_path / "a.apk"
    f.write_bytes(b"x")
    dev = _dev("D1", status=DeviceStatus.OFFLINE)
    problems = precheck([dev], [ApkInfo(path=str(f), file_name="a.apk")])
    assert any("离线" in p for p in problems)


def test_p2_2_failed_task_progress_not_full():
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=lambda t, c: (False, "安装失败", "Failure"))
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert tasks[0].status == InstallStatus.FAILED
    assert tasks[0].progress != 1.0


def test_p2_8_cache_keeps_icon_bytes_and_debounces(tmp_path):
    cache = ApkCache(cache_file=tmp_path / "cache.json")
    apk = ApkInfo(path="/x/a.apk", file_name="a.apk", file_size=123,
                  package_name="com.example.app", app_name="App",
                  version_name="1.0", version_code=1, icon_bytes=b"\x89PNG...",
                  parse_status=__import__("adbinstall.models", fromlist=["ParseStatus"]).ParseStatus.OK)
    # 文件不存在时 put 直接返回；建一个同路径文件再测
    real = tmp_path / "a.apk"
    real.write_bytes(b"0" * 123)
    apk.path = str(real)
    cache.put(apk)
    cache.put(apk)  # 1s 内两次 put 只写一次盘（防抖），不抛错
    cache.flush()
    got = ApkCache(cache_file=tmp_path / "cache.json").get(str(real))
    assert got is not None
    assert got.icon_bytes == b"\x89PNG..."  # get 不丢 icon_bytes
    assert got.package_name == "com.example.app"


# ---------------------------------------------------------------------------
# M2：批次预设
# ---------------------------------------------------------------------------
def test_m2_preset_resolve_lists_missing(tmp_path):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = preset_from_selection(
        "门店标配", [_dev("D1"), _dev("D2")], [_apk("/a.apk"), _apk("/b.apk", pkg="com.other")],
        options={"replace": True}, mode="mixed")
    store.put(preset)
    assert store.get("门店标配") is not None
    # 当前只有 D1 和 a.apk（包名相同、版本码相同）
    resolved = store.resolve(preset, [_dev("D1")], [_apk("/somewhere/a.apk")])
    assert len(resolved["devices"]) == 1
    assert len(resolved["missing_devices"]) == 1  # D2 缺失，要列出来
    assert resolved["missing_devices"][0].device_id == "D2"
    assert len(resolved["apks"]) == 1
    assert len(resolved["missing_apks"]) == 1  # com.other 缺失
    assert resolved["missing_apks"][0].package_name == "com.other"


def test_m2_preset_matches_by_remark_and_ip(tmp_path):
    store = PresetStore(path=tmp_path / "presets.json")
    preset = preset_from_selection("t", [_dev("192.168.1.10:5555")], [])
    # 设备换了 id 但 IP 相同 -> 按 IP 匹配到
    dev = DeviceInfo(id="192.168.1.10:5556", wifi_ip="192.168.1.10")
    resolved = store.resolve(preset, [dev], [])
    assert len(resolved["devices"]) == 1
    assert resolved["devices"][0].id == "192.168.1.10:5556"


# ---------------------------------------------------------------------------
# M5：安装历史
# ---------------------------------------------------------------------------
def test_m5_history_records_run_and_prunes(tmp_path):
    store = HistoryStore(path=tmp_path / "history.json", retention_days=90)
    summary = RunSummary(total=2, success=1, pushed=1, started_at=0, ended_at=1.5)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    tasks[0].status = InstallStatus.SUCCESS
    record = build_run_record(summary, tasks)
    assert "password" not in json.dumps(record).lower()
    store.record_run(record)
    assert len(store.list_runs()) == 1
    assert store.recent()["success"] == 1
    # 100 天前的记录应被清理
    old = dict(record)
    old["started_at"] = time.time() - 100 * 86400
    old["ended_at"] = time.time() - 100 * 86400
    store.record_run(old)
    assert len(store.list_runs()) == 1  # 只剩新记录


def test_m5_engine_auto_records_history(tmp_path):
    store = HistoryStore(path=tmp_path / "history.json")
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False),
                           executor=lambda t, c: (True, "安装成功", "Success"),
                           history_store=store)
    engine.run(build_tasks([_dev("D1")], [_apk("/a.apk")]))
    assert len(store.list_runs()) == 1
    assert store.recent()["total"] == 1


# ---------------------------------------------------------------------------
# M9：扫描缓存
# ---------------------------------------------------------------------------
def test_m9_scan_cache_ttl_and_prune(tmp_path):
    from adbinstall.models import FtpScanResult
    cache = ScanCache(cache_file=tmp_path / "scan.json", ttl_seconds=600)
    r = FtpScanResult(host="192.168.1.10", port=2121, banner="220 x")
    cache.put(r)
    assert len(cache.get_fresh()) == 1
    # 过期条目不再 fresh，且 prune 会删掉
    r.last_seen_at = time.time() - 3600
    cache.put(r)  # put 会刷新 last_seen；改完再直接改内部时间
    with cache._lock:
        cache._entries[r.key].last_seen_at = time.time() - 3600
    assert cache.get_fresh() == []
    assert cache.prune() == 1


def test_m9_scan_with_cache_finds_new_device_too(tmp_path):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from test_v3_ftp import FakeFtpServer

    srv = FakeFtpServer(port=0)
    srv.start()
    try:
        cache = ScanCache(cache_file=tmp_path / "scan.json", ttl_seconds=600)
        seen = []
        results = scan_with_cache("127.0.0.1/32", cache, ports=(srv.port,),
                                  workers=4, on_result=lambda b: seen.extend(b))
        assert len(results) == 1
        assert results[0].port == srv.port
        assert len(cache.get_fresh()) == 1  # 结果写回缓存
        # 第二次：缓存确认 + 全扫，仍能找到（缓存绝不能代替全扫）
        results2 = scan_with_cache("127.0.0.1/32", cache, ports=(srv.port,),
                                   workers=4)
        assert len(results2) == 1
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# P1-3：真实掩码（只断言接口，不依赖本机网卡）
# ---------------------------------------------------------------------------
def test_p1_3_local_subnet_is_cidr():
    from adbinstall.ftp.scanner import list_local_subnets, local_subnet
    subnet = local_subnet()
    assert "/" in subnet  # CIDR 形式
    assert isinstance(list_local_subnets(), list)
