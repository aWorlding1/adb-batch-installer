# -*- coding: utf-8 -*-
"""v5 核心层回归测试：P1 每一项各一个（另加 M4/M5/M6/M7/M10/S1/S3/S5 与 P2）。

只测核心层（adbinstall/ 除 qt_app/tk_app），不依赖真机真 adb；
需要网络/进程处一律用 fake 注入。已知与 v5 设计冲突的旧测试
（P2-10、P2-21、P1-7 各一处）不在此文件，见最终汇报。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import zipfile
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

from adbinstall import __main__ as cli
from adbinstall.adb.installer import adaptive_install_timeout
from adbinstall.apk.bundletool import install_split_apks
from adbinstall.apk.cache import ApkCache, _SAVE_DEBOUNCE_SECONDS
from adbinstall.apk.signature import check_signature_conflicts
from adbinstall.apk.splits import detect_split
from adbinstall.config import Settings
from adbinstall.core.batch_engine import BatchEngine
from adbinstall.core.device_manager import DeviceManager
from adbinstall.core.device_watcher import DeviceWatcher, parse_track_line
from adbinstall.core.export import (
    build_failure_log_zip, export_html, summarize_by_device)
from adbinstall.core.ftp_engine import FtpPushEngine
from adbinstall.core.groups import add_group, list_groups, set_device_groups
from adbinstall.core.history import HistoryStore
from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks)
from adbinstall.core.presets import Preset, PresetApk, PresetDevice, PresetStore
from adbinstall.core.system_theme import _from_dbus, _from_gsettings
from adbinstall.core.wifi_reconnect import WifiReconnectManager
from adbinstall.errors import (
    AdbCancelledError, AdbTimeoutError, FtpError, InstallFailed,
    is_auto_retryable_failure, is_retryable_ftp_failure)
from adbinstall.ftp import scanner
from adbinstall.ftp.scanner import (
    FtpScanResult, ScanCache, get_default_scan_ports, scan_subnet,
    scan_with_cache)
from adbinstall.models import (
    ApkInfo, ConnectionType, DeviceInfo, DeviceStatus, FtpEndpoint,
    InstallMode, InstallStatus, RunSummary)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _dev(id_, conn=ConnectionType.USB, **kw):
    d = DeviceInfo(id=id_, connection_type=conn, model="Pixel 8",
                   status=DeviceStatus.ONLINE, is_online=True,
                   is_selected=True)
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def _apk(path, **kw):
    a = ApkInfo(path=path, file_name=Path(path).name, file_size=1000,
                package_name="com.example.app", version_code=42,
                version_name="1.0")
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def _apk_file(sdir: Path, name: str) -> Path:
    p = sdir / name
    p.write_bytes(b"fake-apk")
    return p


def _preset(sdir: Path, name: str = "门店标配", options=None,
            devices=(("emulator-5554", ""),),
            apks=(("com.example.app1", 42),),
            mode: str = "mixed") -> Preset:
    devs = [PresetDevice(device_id=d, remark=r) for d, r in devices]
    pkgs = []
    for pkg, vc in apks:
        path = _apk_file(sdir, f"{pkg.split('.')[-1]}.apk")
        pkgs.append(PresetApk(package_name=pkg, version_code=vc,
                              version_name="1.0", path=str(path)))
    return Preset(name=name, devices=devs, apks=pkgs,
                  options=dict(options or {"replace": True, "grant": True}),
                  mode=mode)


class _FakeEngine:
    """fake BatchEngine：按 outcomes 决定每任务终态；绝不调 adb。"""

    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.tasks = []
        self.ran = False

    def run(self, tasks):
        self.ran = True
        self.tasks = list(tasks)
        counts = {"success": 0, "failed": 0, "skipped": 0, "pushed": 0}
        for t in tasks:
            key = (t.device.id if t.device else "",
                   t.apk.package_name if t.apk else "")
            status, msg = self.outcomes.get(
                key, (InstallStatus.SUCCESS, "安装成功"))
            t.status = status
            t.message = msg
            if status == InstallStatus.SUCCESS:
                counts["success"] += 1
            elif status == InstallStatus.FAILED:
                counts["failed"] += 1
            elif status == InstallStatus.SKIPPED:
                counts["skipped"] += 1
            elif status == InstallStatus.PUSHED:
                counts["pushed"] += 1
        return RunSummary(total=len(tasks), success=counts["success"],
                          failed=counts["failed"], skipped=counts["skipped"],
                          pushed=counts["pushed"], started_at=0.0,
                          ended_at=1.0)


def _run_headless(store, preset_name, *, devices, hist, log_path,
                  engine=None, factory=None, installed_version_fn=None,
                  apk_parser=None):
    def _factory(options, mode, history_store):
        if factory is not None:
            return factory(options, mode, history_store)
        return engine if engine is not None else _FakeEngine()

    def _parser(p):
        stem = Path(p).stem
        return ApkInfo(path=p, file_name=Path(p).name, file_size=100,
                       package_name=f"com.example.{stem}", version_code=42,
                       version_name="1.0")

    return cli.run_headless(
        preset_name, log_path=log_path, preset_store=store,
        device_source=lambda: list(devices),
        apk_parser=apk_parser or _parser,
        engine_factory=_factory,
        installed_version_fn=installed_version_fn,
        history_store=hist)


# ---------------------------------------------------------------------------
# M4：失败自动重跑一次
# ---------------------------------------------------------------------------
def test_m4_timeout_retry_success_on_second_attempt():
    calls = {"n": 0}

    def executor(task, cancel):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AdbTimeoutError("adb 调用超时", raw_output="timeout")
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(retry_delay_seconds=0.0),
                           executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert calls["n"] == 2
    assert tasks[0].status == InstallStatus.SUCCESS
    assert tasks[0].attempts == 2
    assert "第 2 次尝试成功" in tasks[0].message


def test_m4_signature_failure_never_retries():
    calls = {"n": 0}

    def executor(task, cancel):
        calls["n"] += 1
        raise InstallFailed(
            "安装失败：签名冲突",
            raw_output="Failure [INSTALL_FAILED_SIGNATURE_MISMATCH]")

    engine = InstallEngine("adb", InstallOptions(retry_delay_seconds=0.0),
                           executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert calls["n"] == 1
    assert tasks[0].status == InstallStatus.FAILED
    assert tasks[0].attempts == 1


def test_m4_is_auto_retryable_failure_veto_wins():
    assert is_auto_retryable_failure("timeout") is True
    assert is_auto_retryable_failure("", AdbTimeoutError("x")) is True
    assert is_auto_retryable_failure("", AdbCancelledError("x")) is False
    assert is_auto_retryable_failure("") is False
    # 永不重跑标记优先：原文同时有 timeout 也不重跑。
    assert is_auto_retryable_failure(
        "timeout Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]") is False
    assert is_auto_retryable_failure(
        "device offline Failure [INSTALL_FAILED_VERSION_DOWNGRADE]") is False


def test_m4_ftp_interruption_retries_once():
    calls = {"n": 0}

    class _FakeConn:
        def connect(self):
            pass

        def upload(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FtpError("连接被重置",
                               raw_output="Connection reset by peer")
            return "x.apk"

        def close(self):
            pass

    ep = FtpEndpoint(host="192.168.1.5", port=2121)
    dev = _dev("192.168.1.5:2121", ConnectionType.FTP_ONLY,
               ftp_endpoint_key="192.168.1.5:2121")
    task = build_tasks([dev], [_apk("/x.apk")], InstallMode.FTP)[0]
    engine = FtpPushEngine(
        endpoints={"192.168.1.5:2121": ep},
        connection_factory=lambda e: _FakeConn(),
        auto_retry_failed=True, retry_delay_seconds=0.0)
    summary = engine.run([task])
    assert calls["n"] == 2
    assert task.status == InstallStatus.PUSHED
    assert task.attempts == 2
    assert "第 2 次尝试成功" in task.message
    assert summary.pushed == 1
    # 同一任务两次尝试共用同一个 .part 后缀，才能断点续传。
    assert task.ftp_tmp_suffix


def test_m4_ftp_size_failure_never_retries():
    assert is_retryable_ftp_failure("Connection reset by peer") is True
    assert is_retryable_ftp_failure("SIZE unavailable") is False
    assert is_retryable_ftp_failure("SIZE 不支持") is False


# ---------------------------------------------------------------------------
# M5：超时自适应
# ---------------------------------------------------------------------------
def test_m5_adaptive_timeout_tiers():
    mb = 1024 * 1024
    assert adaptive_install_timeout(10 * mb) == 60
    assert adaptive_install_timeout(100 * mb) == 180
    assert adaptive_install_timeout(600 * mb) == 600  # 封顶 600
    assert adaptive_install_timeout(None) == 300  # 大小未知按 300 档
    assert adaptive_install_timeout(10 * mb, is_wifi=True) == 90  # WiFi ×1.5
    assert adaptive_install_timeout(10 * mb, timeout_multiplier=2.0) == 120
    assert adaptive_install_timeout(600 * mb, is_wifi=True) == 600  # 封顶不破
    assert adaptive_install_timeout(10 * mb, timeout_multiplier=0.5) == 30
    # 历史平均速度估算取较大值：100MB @1MB/s -> 230 秒 > 180 档。
    assert adaptive_install_timeout(100 * mb, avg_speed_bps=1.0 * mb) == 230


def test_m5_engine_logs_timeout_value():
    logs = []

    def executor(task, cancel):
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(), executor=executor,
                           on_log=lambda e: logs.append(e.text))
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk", file_size=1000)])
    engine.run(tasks)
    assert any("超时 60 秒" in t for t in logs)


# ---------------------------------------------------------------------------
# M6：FTP 端口自定义列表
# ---------------------------------------------------------------------------
def test_m6_settings_ports_validation():
    def _clamped(**kw):
        s = Settings(**kw)
        s.clamp()  # 校验在 clamp() 里（SettingsStore.load() 内部调用）
        return s

    assert Settings().ftp_scan_ports == [2121, 21]
    assert _clamped(
        ftp_scan_ports=[0, 70000, 2121, 2121, "x"]).ftp_scan_ports == [2121]
    assert _clamped(ftp_scan_ports=[]).ftp_scan_ports == [2121, 21]
    assert _clamped(
        ftp_scan_ports=[8021, 2121]).ftp_scan_ports == [8021, 2121]
    assert _clamped(timeout_multiplier=9).timeout_multiplier == 2.0
    assert _clamped(timeout_multiplier=0.1).timeout_multiplier == 0.5
    assert _clamped(log_retention_days=0).log_retention_days == 1
    assert _clamped(log_retention_days=400).log_retention_days == 365
    assert Settings().auto_retry_failed is True
    assert Settings().wifi_reconnect_enabled is True


def test_m6_scan_ports_single_source(monkeypatch):
    assert get_default_scan_ports(
        SimpleNamespace(ftp_scan_ports=[8021, 2121])) == (8021, 2121)
    # scan_subnet 用注入的端口列表探针（fake 探针记录收到的 ports）。
    seen_ports = []
    monkeypatch.setattr(scanner, "local_ip", lambda: None)

    def _probe(host, ports, tcp_timeout):
        seen_ports.append(tuple(ports))
        return None

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    assert scan_subnet("192.168.1.0/30", ports=(8021,), workers=2) == []
    assert seen_ports and all(p == (8021,) for p in seen_ports)
    # 端点回落复用同一份列表：自定义端口能回落，默认端口表里没有的不能。
    engine = FtpPushEngine(ftp_scan_ports=[8021])
    assert engine._known_ports() == frozenset({8021})
    dev = _dev("192.168.1.5:8021", ConnectionType.FTP_ONLY)
    task = build_tasks([dev], [_apk("/x.apk")], InstallMode.FTP)[0]
    ep = engine.endpoint_for(task)
    assert ep is not None and ep.host == "192.168.1.5" and ep.port == 8021
    default_engine = FtpPushEngine()
    assert default_engine._known_ports() == frozenset({2121, 21})
    assert default_engine.endpoint_for(task) is None


# ---------------------------------------------------------------------------
# M7：静默模式支持 FTP 预设
# ---------------------------------------------------------------------------
def test_m7_headless_ftp_preset(tmp_path):
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(tmp_path, devices=(("192.168.1.5:2121", ""),),
                      mode="FTP"))
    dev = _dev("192.168.1.5:2121", ConnectionType.FTP_ONLY,
               ftp_endpoint_key="192.168.1.5:2121")
    engine = _FakeEngine()
    code = _run_headless(store, "门店标配", devices=[dev], hist=hist,
                         log_path=tmp_path / "run.log", engine=engine)
    assert code == 0
    assert engine.ran
    assert len(engine.tasks) == 1
    assert engine.tasks[0].mode == InstallMode.FTP
    assert engine.tasks[0].device.id == "192.168.1.5:2121"


def test_m7_default_device_source_adds_ftp_endpoints(monkeypatch):
    class _FakeDeviceManager:
        def refresh(self):
            return []

    class _FakeSettingsStore:
        def load(self):
            return SimpleNamespace(
                ftp_endpoints={"192.168.1.5:2121": {
                    "host": "192.168.1.5", "port": 2121,
                    "remark": "客厅电视"}},
                device_groups=[], device_group_map={})

    monkeypatch.setattr("adbinstall.core.device_manager.DeviceManager",
                        _FakeDeviceManager)
    monkeypatch.setattr("adbinstall.config.SettingsStore",
                        _FakeSettingsStore)
    devices = cli._default_device_source()
    assert len(devices) == 1
    dev = devices[0]
    assert dev.id == "192.168.1.5:2121"
    assert dev.connection_type == ConnectionType.FTP_ONLY
    assert dev.is_online


def test_m7_headless_group_backfill_before_resolve(tmp_path, monkeypatch):
    # P1-2：注入的 device_source 出来的设备 groups 为空，run_headless
    # 必须先按 device_group_map 回填，分组预设才能匹配到。
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    preset = _preset(tmp_path, devices=[])
    preset.devices = [PresetDevice(group="门店")]
    store.put(preset)

    class _FakeSettingsStore:
        def load(self):
            return SimpleNamespace(
                device_groups=["门店"],
                device_group_map={"emulator-5554": ["门店"]},
                auto_retry_failed=True, timeout_multiplier=1.0,
                ftp_endpoints={})

    monkeypatch.setattr("adbinstall.config.SettingsStore",
                        _FakeSettingsStore)
    dev = _dev("emulator-5554")
    assert dev.groups == []
    engine = _FakeEngine()
    code = _run_headless(store, "门店标配", devices=[dev], hist=hist,
                         log_path=tmp_path / "run.log", engine=engine)
    assert code == 0
    assert dev.groups == ["门店"]
    assert engine.ran and len(engine.tasks) == 1


# ---------------------------------------------------------------------------
# M10：WiFi 断线自动重连
# ---------------------------------------------------------------------------
def _wait(event: threading.Event, timeout: float = 2.0) -> bool:
    return event.wait(timeout=timeout)


def test_m10_reconnect_success_after_failure():
    calls = {"n": 0}
    reconnected = threading.Event()

    def connect_fn(dev):
        calls["n"] += 1
        return calls["n"] >= 2

    mgr = WifiReconnectManager(connect_fn, on_reconnected=lambda d: reconnected.set(),
                               delays=(0.01, 0.01), max_attempts=3)
    try:
        mgr.device_offline(_dev("192.168.1.5:5555", ConnectionType.WIFI))
        assert _wait(reconnected)
        assert calls["n"] == 2
        assert not mgr.is_unstable("192.168.1.5:5555")
    finally:
        mgr.stop()


def test_m10_gave_up_after_max_attempts_marks_unstable():
    calls = {"n": 0}

    def connect_fn(dev):
        calls["n"] += 1
        return False

    gave_up = threading.Event()

    mgr = WifiReconnectManager(connect_fn,
                               on_gave_up=lambda d: gave_up.set(),
                               delays=(0.01, 0.01), max_attempts=2)
    try:
        mgr.device_offline(_dev("192.168.1.5:5555", ConnectionType.WIFI))
        assert _wait(gave_up)
        assert calls["n"] == 2  # max_attempts 次，用完即停手
        assert mgr.is_unstable("192.168.1.5:5555")
        assert "192.168.1.5:5555" in mgr.unstable_devices
        assert mgr.pending_devices == []
        time.sleep(0.2)
        # 停手后不再继续尝试。
        assert calls["n"] == 2
        assert mgr.attempts_for("192.168.1.5:5555") == 0
    finally:
        mgr.stop()


def test_m10_manual_disconnect_never_retried():
    calls = {"n": 0}
    mgr = WifiReconnectManager(lambda d: calls.__setitem__("n", calls["n"] + 1) or True,
                               delays=(0.01,), max_attempts=3)
    try:
        dev = _dev("192.168.1.5:5555", ConnectionType.WIFI)
        mgr.device_disconnected_manually(dev)
        mgr.device_offline(dev)
        time.sleep(0.2)
        assert calls["n"] == 0
    finally:
        mgr.stop()


def test_m10_device_online_cancels_pending():
    calls = {"n": 0}
    mgr = WifiReconnectManager(lambda d: calls.__setitem__("n", calls["n"] + 1) or False,
                               delays=(5.0,), max_attempts=3)
    try:
        dev = _dev("192.168.1.5:5555", ConnectionType.WIFI)
        mgr.device_offline(dev)
        time.sleep(0.05)
        mgr.device_online(dev)
        time.sleep(0.2)
        assert calls["n"] == 0
        assert mgr.pending_devices == []
    finally:
        mgr.stop()


def test_m10_stop_cancels_pending_and_disabled_is_noop():
    calls = {"n": 0}
    mgr = WifiReconnectManager(lambda d: calls.__setitem__("n", calls["n"] + 1) or True,
                               delays=(5.0,), max_attempts=3)
    try:
        mgr.device_offline(_dev("192.168.1.5:5555", ConnectionType.WIFI))
        mgr.stop()
        time.sleep(0.2)
        assert calls["n"] == 0
        assert mgr.pending_devices == []
    finally:
        mgr.stop()
    disabled = WifiReconnectManager(lambda d: True, delays=(0.01,),
                                    max_attempts=2, enabled=False)
    disabled.device_offline(_dev("192.168.1.5:5555", ConnectionType.WIFI))
    time.sleep(0.1)
    assert disabled.pending_devices == []
    disabled.stop()


# ---------------------------------------------------------------------------
# P1-1：.xapk/.apkm 解包后走 install-multiple
# ---------------------------------------------------------------------------
def _make_xapk(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("base.apk", b"fake-base-apk")
        zf.writestr("split_config.arm64_v8a.apk", b"fake-split-apk")
    return path


def test_p1_1_xapk_uses_install_multiple(tmp_path, monkeypatch):
    xapk = _make_xapk(tmp_path / "test.xapk")
    seen = {}

    def fake_install_multiple(adb_path, device_id, apk_paths, **kw):
        seen["paths"] = list(apk_paths)
        seen["timeout"] = kw.get("timeout")
        return True, "安装成功", "Success"

    monkeypatch.setattr(
        "adbinstall.core.install_engine.install_multiple_apks",
        fake_install_multiple)
    logs = []
    apk = _apk(str(xapk), package_name="com.example.x", is_split=True,
               split_kind="xapk", file_size=2000)
    engine = InstallEngine("adb", InstallOptions(), executor=None,
                           on_log=lambda e: logs.append(e.text))
    tasks = build_tasks([_dev("D1")], [apk])
    engine.run(tasks)
    assert len(seen["paths"]) == 2
    assert all(p.endswith(".apk") for p in seen["paths"])
    assert seen["paths"][0].endswith("base.apk")  # base 排第一
    assert seen["timeout"] == 60  # 小 APK 自适应超时显式传入（P1-4）
    assert tasks[0].status == InstallStatus.SUCCESS
    assert any("install-multiple" in t for t in logs)
    assert any("bundletool 装不了这种格式" in t for t in logs)


def test_p1_1_corrupt_xapk_reports_container_damaged(tmp_path, monkeypatch):
    bad = tmp_path / "bad.xapk"
    bad.write_bytes(b"this is not a zip at all")
    called = {"n": 0}

    def fake_install_multiple(*a, **k):
        called["n"] += 1
        return True, "安装成功", "Success"

    monkeypatch.setattr(
        "adbinstall.core.install_engine.install_multiple_apks",
        fake_install_multiple)
    apk = _apk(str(bad), package_name="com.example.x", is_split=True,
               split_kind="xapk", file_size=100)
    engine = InstallEngine("adb", InstallOptions())
    tasks = build_tasks([_dev("D1")], [apk])
    engine.run(tasks)
    assert called["n"] == 0
    assert tasks[0].status == InstallStatus.FAILED
    assert "分包容器损坏" in tasks[0].message


def test_p1_1_apks_still_goes_through_bundletool(tmp_path, monkeypatch):
    # v6 S6：损坏的 .apks 装前拦住报“容器损坏”，不再走到 bundletool；
    # 完好的 .apks 仍走 bundletool（不走 install-multiple），缺 bundletool
    # 时明确报 bundletool 缺失（含下载指引），绝不假装能装。
    import zipfile as _zf

    def fake_install_multiple(*a, **k):
        called["n"] += 1
        return True, "安装成功", "Success"

    monkeypatch.setattr(
        "adbinstall.core.install_engine.install_multiple_apks",
        fake_install_multiple)

    # ① 损坏文件：不是有效 zip，装前拦住
    called = {"n": 0}
    bad_path = tmp_path / "bad.apks"
    bad_path.write_bytes(b"fake-apks")
    apk = _apk(str(bad_path), package_name="com.example.x", is_split=True,
               split_kind="apks", file_size=100)
    engine = InstallEngine("adb", InstallOptions())
    tasks = build_tasks([_dev("D1")], [apk])
    engine.run(tasks)
    assert called["n"] == 0  # .apks 不走 install-multiple
    assert tasks[0].status == InstallStatus.FAILED
    assert "分包容器损坏" in tasks[0].message

    # ② 完好文件：含 base.apk 的 zip，走到 bundletool 检查（本机无
    # bundletool，明确报缺失；install-multiple 依然不走）
    called = {"n": 0}
    good_path = tmp_path / "good.apks"
    with _zf.ZipFile(good_path, "w") as zf:
        zf.writestr("base.apk", b"fake-apk-bytes")
    apk = _apk(str(good_path), package_name="com.example.x", is_split=True,
               split_kind="apks", file_size=100)
    engine = InstallEngine("adb", InstallOptions())
    tasks = build_tasks([_dev("D1")], [apk])
    engine.run(tasks)
    assert called["n"] == 0  # .apks 不走 install-multiple
    assert tasks[0].status == InstallStatus.FAILED
    assert "bundletool" in tasks[0].message.lower()


# ---------------------------------------------------------------------------
# P1-3：DeviceWatcher.stop() 真停掉阻塞的 readline 线程
# ---------------------------------------------------------------------------
class _BlockingProc:
    """readline 阻塞到 terminate() 才返回 ''（模拟 adb track-devices）。"""

    def __init__(self):
        self._released = threading.Event()
        self.stdout = self
        self.terminated = False

    def readline(self):
        self._released.wait(timeout=10)
        return ""

    def close(self):
        pass

    def terminate(self):
        self.terminated = True
        self._released.set()

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


def test_p1_3_watcher_stop_kills_blocking_readline():
    proc1 = _BlockingProc()
    watcher = DeviceWatcher("adb", debounce_seconds=0.05,
                            process_factory=lambda adb: proc1,
                            max_restarts=0)
    watcher.start()
    assert watcher.is_running
    time.sleep(0.2)
    watcher.stop(timeout=3)
    assert proc1.terminated
    assert not watcher.is_running
    # 停干净后能重新启动（无幽灵监听残留）。
    proc2 = _BlockingProc()
    watcher._process_factory = lambda adb: proc2
    watcher.start()
    assert watcher.is_running
    watcher.stop(timeout=3)
    assert not watcher.is_running


class _StuckProc:
    """terminate() 也唤不醒的进程：readline 睡 30 秒。"""

    def __init__(self):
        self.stdout = self

    def readline(self):
        time.sleep(30)
        return "emulator-5554\tdevice\n"

    def close(self):
        pass

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


def test_p1_3_start_refuses_when_old_thread_stuck():
    proc = _StuckProc()
    watcher = DeviceWatcher("adb", debounce_seconds=0.05,
                            process_factory=lambda adb: proc,
                            max_restarts=0)
    watcher.start()
    assert watcher.is_running
    old_thread = watcher._thread
    watcher.stop(timeout=0.3)
    assert watcher.is_running  # 旧线程确实停不掉
    watcher.start()  # 拒绝新建，避免幽灵监听（内部 stop 等 5 秒）
    assert watcher._thread is old_thread
    assert watcher.is_running


# ---------------------------------------------------------------------------
# P1-4：bundletool timeout 真正生效
# ---------------------------------------------------------------------------
class _SlowProc:
    """poll 永远 None、readline 阻塞到 kill() 才放行。"""

    def __init__(self):
        self._released = threading.Event()
        self.stdout = self
        self.killed = False
        self.returncode = None

    def readline(self):
        self._released.wait(timeout=10)
        return ""

    def poll(self):
        return None

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._released.set()

    def wait(self, timeout=None):
        return -9


def test_p1_4_bundletool_timeout_kills_slow_process(monkeypatch):
    proc = _SlowProc()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: proc)
    ok, message, _raw = install_split_apks(
        "bundletool.jar", "x.apks", "D1", timeout=0.3)
    assert ok is False
    assert proc.killed
    assert "超时" in message and "0.3" in message


class _LinesProc:
    """按行输出：每行 readline 睡 0.02 秒；EOF 后 poll() 才返回 0。"""

    def __init__(self, lines):
        self._lines = list(lines)
        self._idx = 0
        self._eof = False
        self.stdout = self
        self.returncode = 0
        self.killed = False

    def readline(self):
        time.sleep(0.02)
        if self._idx < len(self._lines):
            line = self._lines[self._idx]
            self._idx += 1
            return line
        self._eof = True
        return ""

    def poll(self):
        return 0 if self._eof else None

    def kill(self):
        self.killed = True
        self._eof = True

    def wait(self, timeout=None):
        return 0


def test_p2_8_bundletool_streams_lines_during_run(monkeypatch):
    proc = _LinesProc(["line1\n", "line2\n"])
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: proc)
    received = []
    still_running = []

    def on_line(line):
        received.append(line)
        still_running.append(proc.poll() is None)

    ok, _message, _raw = install_split_apks(
        "bundletool.jar", "x.apks", "D1", timeout=30, on_line=on_line)
    assert ok is True
    assert received == ["line1", "line2"]
    # 两行都是进程“还在跑”时回调的，不是事后回放。
    assert still_running == [True, True]


# ---------------------------------------------------------------------------
# P1-6：BatchEngine 组异常后按任务终态重算汇总；回调保护
# ---------------------------------------------------------------------------
class _ExplodingAdbEngine:
    """跑完第 1 个任务就抛错的 ADB 引擎（模拟组中途崩溃）。"""

    def __init__(self):
        self.on_task = None
        self.on_log = None
        self.on_engine = None
        self.tasks = []

    def run(self, tasks):
        self.tasks = list(tasks)
        if tasks:
            tasks[0].status = InstallStatus.SUCCESS
            tasks[0].message = "安装成功"
            tasks[0].ended_at = time.monotonic()
        raise RuntimeError("adb 引擎崩了")

    def cancel(self):
        pass

    def pause(self):
        pass

    def resume(self):
        pass


class _NoopFtpEngine:
    def __init__(self):
        self.on_task = None
        self.on_log = None
        self.on_engine = None

    def run(self, tasks):
        return RunSummary(mode=InstallMode.FTP, total=len(tasks),
                          started_at=0.0, ended_at=0.0)

    def cancel(self):
        pass

    def pause(self):
        pass

    def resume(self):
        pass


def test_p1_6_batch_engine_recounts_after_group_error():
    adb = _ExplodingAdbEngine()
    ftp = _NoopFtpEngine()
    raised = {"n": 0}

    def bad_on_engine(event):
        raised["n"] += 1
        raise RuntimeError("回调炸了")

    batch = BatchEngine(adb, ftp, history_store=None,
                        on_engine=bad_on_engine)
    tasks = build_tasks([_dev("D1")],
                        [_apk("/a.apk"), _apk("/b.apk")])
    summary = batch.run(tasks)
    # 已完成的第 1 个任务不丢计数，未终态的第 2 个标 FAILED。
    assert summary.total == 2
    assert summary.success == 1
    assert summary.failed == 1
    assert batch.group_errors.get("adb")
    assert raised["n"] == 1  # on_engine 回调异常不炸引擎，汇总照常返回


def test_p1_6_split_counts_survive_group_error():
    # 组异常（无子汇总）时，分包 memo 计数仍从任务终态现算，不丢数。
    adb = _ExplodingAdbEngine()
    ftp = _NoopFtpEngine()
    batch = BatchEngine(adb, ftp, history_store=None)
    split_apk = _apk("/s.apks", package_name="com.example.split",
                     is_split=True, split_kind="apks")
    tasks = build_tasks([_dev("D1")], [split_apk, _apk("/b.apk")])
    summary = batch.run(tasks)
    assert summary.split_success == 1  # 已完成的分包任务照常计入
    assert summary.split_failed == 0
    assert summary.success == 1 and summary.failed == 1


def test_p1_6_engine_callback_exception_does_not_break_run():
    def bad_on_task(event):
        raise RuntimeError("回调炸了")

    def bad_on_log(event):
        raise RuntimeError("回调炸了")

    def executor(task, cancel):
        return True, "安装成功", "Success"

    engine = InstallEngine("adb", InstallOptions(), executor=executor,
                           on_task=bad_on_task, on_log=bad_on_log)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    summary = engine.run(tasks)
    assert summary.success == 1
    assert tasks[0].status == InstallStatus.SUCCESS


# ---------------------------------------------------------------------------
# P1-7：export 与结果表同口径（UNVERIFIED 计入失败）
# ---------------------------------------------------------------------------
def _task_with_status(dev, apk, status, message=""):
    t = build_tasks([dev], [apk])[0]
    t.status = status
    t.message = message
    return t


def test_p1_7_export_unverified_counts_as_failed(tmp_path):
    dev = _dev("D1")
    ok_task = _task_with_status(dev, _apk("/a.apk"), InstallStatus.SUCCESS)
    unv_task = _task_with_status(
        dev, _apk("/b.apk", package_name="com.example.unv"),
        InstallStatus.UNVERIFIED, "未校验：传完无法确认是否完整")
    rows = summarize_by_device([ok_task, unv_task])
    assert len(rows) == 1
    row = rows[0]
    assert row["total"] == 2
    assert row["success"] == 1
    assert row["failed"] == 1  # UNVERIFIED 计入失败
    assert row["unverified"] == 1  # 同时单列
    assert "b.apk" in row["missing"]
    html_path = export_html([ok_task, unv_task], path=tmp_path / "r.html")
    html = html_path.read_text(encoding="utf-8")
    assert "未校验" in html
    assert "unver" in html  # 标黄样式


# ---------------------------------------------------------------------------
# P1-11：消失的 USB 设备标 OFFLINE 保留
# ---------------------------------------------------------------------------
class _FakeAdbClient:
    def __init__(self, devices):
        self._devices = devices

    def start_server(self, cancel=None):
        pass

    def devices(self, cancel=None):
        return list(self._devices)

    def get_all_props(self, device_id, cancel=None):
        return {"ro.product.manufacturer": "Google",
                "ro.product.model": "Pixel 8",
                "ro.build.version.release": "14",
                "ro.build.version.sdk": "34"}

    def wifi_ips(self, device_id, cancel=None):
        return []


def test_p1_11_usb_device_retained_offline_after_disappearing():
    client = _FakeAdbClient([("D1", DeviceStatus.ONLINE)])
    mgr = DeviceManager(client=client)
    snap = mgr.refresh()
    assert len(snap) == 1 and snap[0].status == DeviceStatus.ONLINE
    mgr.devices[0].is_selected = True
    client._devices = []  # 设备拔掉
    snap = mgr.refresh()
    assert len(snap) == 1  # 不直接移除
    dev = snap[0]
    assert dev.id == "D1"
    assert dev.status == DeviceStatus.OFFLINE
    assert dev.is_online is False
    assert dev.disconnected is True  # 带“已断开”标记
    assert dev.is_selected is True  # 选中不丢
    # 重新出现时清掉“已断开”标记。
    client._devices = [("D1", DeviceStatus.ONLINE)]
    snap = mgr.refresh()
    assert snap[0].status == DeviceStatus.ONLINE
    assert snap[0].disconnected is False


# ---------------------------------------------------------------------------
# M9：失败日志一键打包
# ---------------------------------------------------------------------------
def test_m9_failure_log_zip_contents_and_redaction(tmp_path):
    dev = _dev("D1")
    apk = _apk("/a.apk", package_name="com.example.app",
               signature_sha256="ab" * 32)
    task = _task_with_status(dev, apk, InstallStatus.FAILED,
                             "Failure [INSTALL_FAILED_SIGNATURE_MISMATCH]")
    task.raw_output = "adb install 失败，password=secret123，请检查"
    out = build_failure_log_zip(
        [task], [dev],
        {"ftp_concurrency": 3, "install_timeout": 60,
         "password": "secret123", "pairing_code": "999999"},
        "运行日志：password=secret123，配对码 999999",
        tmp_path)
    assert re.match(r"adb-fail-\d{8}-\d{6}\.zip$", Path(out).name)
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        assert names == {"failures.txt", "devices.json",
                         "settings.json", "install.log"}
        contents = {n: zf.read(n).decode("utf-8") for n in names}
    assert "secret123" not in "".join(contents.values())
    assert "999999" not in "".join(contents.values())
    assert "com.example.app" in contents["failures.txt"]
    assert "ab" * 32 in contents["failures.txt"]
    assert "Pixel 8" in contents["devices.json"]
    settings = json.loads(contents["settings.json"])
    assert settings.get("ftp_concurrency") == 3


# ---------------------------------------------------------------------------
# P2-4 / P2-17 / P2-18：缓存
# ---------------------------------------------------------------------------
def test_p2_4_cache_debounce_is_2_seconds():
    assert _SAVE_DEBOUNCE_SECONDS == 2.0


def test_p2_17_cache_flush_clears_timer(tmp_path):
    cache_file = tmp_path / "cache.json"
    cache = ApkCache(cache_file)
    apk_path = tmp_path / "a.apk"
    apk_path.write_bytes(b"fake-apk")
    apk = _apk(str(apk_path))
    cache.put(apk)  # 首次立即写盘
    cache.put(apk)  # 2 秒内再次 put -> 起防抖 timer
    assert cache._save_timer is not None
    cache.flush()
    assert cache._save_timer is None
    assert cache_file.exists()


def test_p2_18_cache_get_dirty_entry_returns_none(tmp_path):
    cache_file = tmp_path / "cache.json"
    cache = ApkCache(cache_file)
    apk_path = tmp_path / "a.apk"
    apk_path.write_bytes(b"fake-apk")
    key, _meta = ApkCache._key(apk_path)
    cache._mem[key] = {"parse_status": "不是合法状态！！",
                       "package_name": "com.example.app"}
    assert cache.get(apk_path) is None  # 脏条目返回 None，不抛错


# ---------------------------------------------------------------------------
# P2-5：CLI 层扫描 50 次回归（fake 探针）
# ---------------------------------------------------------------------------
def test_p2_5_cli_scan_50_times_no_crash(tmp_path, monkeypatch):
    # CLI 没有独立的扫描入口，扫描走同一份核心 scan_subnet/scan_with_cache；
    # 这里按 CLI 调用方式连续调 50 次，确认不崩、不丢结果。
    monkeypatch.setattr(scanner, "local_ip", lambda: None)

    def _probe(host, ports, tcp_timeout):
        if host == "192.168.1.1":
            return FtpScanResult(host=host, port=2121, banner="ready",
                                 auth_required=False)
        return None

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    for _ in range(50):
        results = scan_subnet("192.168.1.0/30", workers=2)
        assert len(results) == 1 and results[0].host == "192.168.1.1"
    cache = ScanCache(tmp_path / "scan.json")
    for _ in range(50):
        results = scan_with_cache("192.168.1.0/30", cache, workers=2)
        assert len(results) == 1 and results[0].host == "192.168.1.1"


# ---------------------------------------------------------------------------
# P2-9：Windows 下 Popen 传 CREATE_NO_WINDOW
# ---------------------------------------------------------------------------
def test_p2_9_bundletool_and_watcher_pass_create_no_window(monkeypatch):
    monkeypatch.setattr("os.name", "nt")
    import subprocess
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000,
                        raising=False)
    seen = {}

    def fake_popen(*args, **kwargs):
        seen.update(kwargs)
        return _LinesProc([])

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    ok, _msg, _raw = install_split_apks(
        "bundletool.jar", "x.apks", "D1", timeout=5)
    assert ok is True
    assert seen.get("creationflags") == 0x08000000
    # watcher 同款：_spawn 直接调，同样传 creationflags。
    seen.clear()
    watcher = DeviceWatcher("adb", debounce_seconds=0.05, max_restarts=0)
    watcher._spawn()
    assert seen.get("creationflags") == 0x08000000


# ---------------------------------------------------------------------------
# P2-10 / P2-11 / P2-12 / P2-13：静默模式
# ---------------------------------------------------------------------------
def test_p2_10_partial_missing_returns_2(tmp_path):
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(tmp_path, devices=(("emulator-5554", ""),
                                         ("emulator-5556", ""))))
    engine = _FakeEngine()
    code = _run_headless(store, "门店标配",
                         devices=[_dev("emulator-5554")], hist=hist,
                         log_path=tmp_path / "run.log", engine=engine)
    assert engine.ran  # 有的任务照常跑
    assert code == 2  # 部分缺失返回 2，不是 1
    assert "缺失设备" in (tmp_path / "run.log").read_text(encoding="utf-8")


def test_p2_11_unwritable_log_path_returns_2_no_traceback(tmp_path, capsys):
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(tmp_path))
    (tmp_path / "blocker").write_text("x")  # 占住路径，mkdir 会失败
    code = cli.run_headless(
        "门店标配", log_path=tmp_path / "blocker" / "x.log",
        preset_store=store, device_source=lambda: [_dev("emulator-5554")],
        history_store=hist)
    assert code == 2
    err = capsys.readouterr().err
    assert "日志文件写不进去" in err
    assert "Traceback" not in err


def test_p2_11_missing_adb_returns_2_human_message(tmp_path):
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(tmp_path))

    def raising_factory(options, mode, history_store):
        raise FileNotFoundError(
            "未找到 adb（请安装 platform-tools 或在设置里指定 adb 路径）")

    code = _run_headless(store, "门店标配",
                         devices=[_dev("emulator-5554")], hist=hist,
                         log_path=tmp_path / "run.log",
                         factory=raising_factory)
    assert code == 2
    log_text = (tmp_path / "run.log").read_text(encoding="utf-8")
    assert "未找到 adb" in log_text
    assert "Traceback" not in log_text


def test_p2_12_downgrade_skip_recorded_in_merged_history(tmp_path):
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(
        tmp_path, options={"replace": True, "grant": True, "downgrade": True},
        apks=(("com.example.app1", 42), ("com.example.app2", 42))))

    def installed_version_fn(device_id, package):
        if package == "com.example.app1":
            return "2.0", 100  # 设备上版本码更高 -> 需降级，静默跳过
        return None, None

    engine = _FakeEngine()
    code = _run_headless(store, "门店标配",
                         devices=[_dev("emulator-5554")], hist=hist,
                         log_path=tmp_path / "run.log", engine=engine,
                         installed_version_fn=installed_version_fn)
    assert code == 1  # 有跳过任务，失败退出码
    assert engine.ran
    # v6 S9：降级跳过任务也进 BatchEngine.tasks（从而进历史记录），
    # 引擎收到 2 个任务（1 个可跑 + 1 个降级跳过），跳过的 0 执行。
    assert len(engine.tasks) == 2
    skipped = [t for t in engine.tasks
               if t.apk is not None and t.apk.package_name == "com.example.app1"]
    assert len(skipped) == 1
    assert skipped[0].status == InstallStatus.SKIPPED
    runs = hist.list_runs()
    assert len(runs) == 1  # 只记一条合并记录
    run = runs[0]
    assert run["total"] == 2  # 可跑任务 + 跳过的降级任务，数字自洽
    assert run["success"] == 1
    assert run["skipped"] == 1
    assert any(t.get("status_text") == "跳过" for t in run["tasks"])


def test_p2_13_downgrade_precheck_reuses_one_adb_client(monkeypatch):
    from adbinstall.adb import client as client_mod
    created = {"n": 0}

    class _CountingClient:
        def __init__(self, *args, **kwargs):
            created["n"] += 1

        def get_installed_version(self, device_id, package):
            return "1.0", 42

    monkeypatch.setattr(client_mod, "AdbClient", _CountingClient)
    monkeypatch.setattr(cli._default_installed_version_fn, "_client", None,
                        raising=False)
    assert cli._default_installed_version_fn("D1", "com.a") == ("1.0", 42)
    assert cli._default_installed_version_fn("D1", "com.b") == ("1.0", 42)
    assert created["n"] == 1  # 两个任务共用一个 AdbClient


# ---------------------------------------------------------------------------
# P2-14 / P2-15 / P2-16：watcher
# ---------------------------------------------------------------------------
def test_p2_14_watcher_batch_gap_tolerance():
    watcher = DeviceWatcher("adb", debounce_seconds=0.5, max_restarts=0)
    try:
        watcher._on_line("D1", "device")
        time.sleep(0.6)  # 超过去抖 0.5 秒、未超批间隔 1.0 秒：同一批
        watcher._on_line("D2", "device")
        assert watcher.snapshot() == {"D1": "device", "D2": "device"}
        time.sleep(1.3)  # 超过批间隔 1.0 秒：新一批，旧集合清空
        watcher._on_line("D1", "device")
        assert watcher.snapshot() == {"D1": "device"}
    finally:
        watcher._cancel_timer()


def test_p2_15_emit_timer_race_keeps_new_timer():
    watcher = DeviceWatcher("adb", debounce_seconds=0.05, max_restarts=0)
    try:
        watcher._schedule_emit()
        watcher._schedule_emit()  # 取消旧 timer，建新 timer
        new_timer = watcher._timer
        assert new_timer is not None
        watcher._emit()  # 从非 timer 线程调 _emit：绝不能清掉新 timer
        assert watcher._timer is new_timer
    finally:
        watcher._cancel_timer()


def test_p2_16_parse_track_line_no_permissions():
    assert parse_track_line("12345678\tno permissions") == (
        "12345678", "no permissions")
    assert parse_track_line("emulator-5554\tdevice") == (
        "emulator-5554", "device")
    assert parse_track_line("emulator-5554\toffline") == (
        "emulator-5554", "offline")


# ---------------------------------------------------------------------------
# P2-20：Linux 主题检测 gsettings/dbus 路
# ---------------------------------------------------------------------------
def test_p2_20_gsettings_and_dbus_paths(monkeypatch):
    import shutil
    import subprocess
    from adbinstall.core import system_theme

    monkeypatch.setattr(shutil, "which",
                        lambda name: f"/usr/bin/{name}")

    def fake_run_dark(args, **kwargs):
        if args[0] == "gsettings":
            return SimpleNamespace(returncode=0, stdout="'prefer-dark'\n")
        return SimpleNamespace(returncode=0, stdout="uint32 1\n")

    monkeypatch.setattr(subprocess, "run", fake_run_dark)
    assert _from_gsettings() == "dark"
    assert _from_dbus() == "dark"
    assert system_theme.detect_system_theme() == "dark"

    def fake_run_light(args, **kwargs):
        return SimpleNamespace(returncode=0, stdout="'prefer-light'\n")

    monkeypatch.setattr(subprocess, "run", fake_run_light)
    assert _from_gsettings() == "light"


# ---------------------------------------------------------------------------
# P2-21：分组名大小写归一，set_device_groups 不自动建组
# ---------------------------------------------------------------------------
def test_p2_21_group_casefold_no_autocreate():
    settings = Settings()
    assert add_group(settings, "Store") is True
    assert set_device_groups(settings, "D1", ["store"]) == ["Store"]
    assert set_device_groups(settings, "D1", ["STORE", "store"]) == ["Store"]
    assert set_device_groups(settings, "D1", ["NoSuch"]) == []
    assert "NoSuch" not in list_groups(settings)
    # 先 add_group 再分配就能设上。
    assert add_group(settings, "NoSuch") is True
    assert set_device_groups(settings, "D1", ["nosuch"]) == ["NoSuch"]


# ---------------------------------------------------------------------------
# P2-24：HistoryStore.list_runs 脏时间戳容错
# ---------------------------------------------------------------------------
def test_p2_24_history_list_runs_dirty_started_at(tmp_path):
    hist_file = tmp_path / "history.json"
    now = time.time()
    hist_file.write_text(json.dumps([
        {"started_at": "not-a-time", "ended_at": now, "total": 1,
         "success": 0, "tasks": []},
        {"started_at": now, "ended_at": now, "total": 1,
         "success": 1, "tasks": []},
    ]), encoding="utf-8")
    store = HistoryStore(hist_file)
    runs = store.list_runs()  # 脏时间戳不抛错
    assert len(runs) == 2
    assert runs[0]["success"] == 1  # 合法记录在前
    assert runs[1]["started_at"] == "not-a-time"  # 脏记录排最后，不丢


# ---------------------------------------------------------------------------
# P2-25：损坏的分包容器识别为“分包容器损坏”
# ---------------------------------------------------------------------------
def test_p2_25_corrupt_split_container(tmp_path):
    bad = tmp_path / "bad.xapk"
    bad.write_bytes(b"this is not a zip at all")
    info = detect_split(bad)
    assert info.is_split is True
    assert info.corrupt is True
    assert "分包容器损坏" in (info.reason or "")
    # 解析层同样不把当普通 APK 失败处理。
    from adbinstall.apk.parser import parse_apk
    apk = parse_apk(str(bad))
    assert str(apk.parse_status) == "ParseStatus.FAILED" or \
        apk.parse_status.value == "FAILED"
    assert "分包容器损坏" in (apk.parse_error or "")


# ---------------------------------------------------------------------------
# S1：同包签名不一致拦截（只警告、不硬拦）
# ---------------------------------------------------------------------------
def test_s1_signature_conflicts():
    a1 = _apk("/a1.apk", package_name="com.example.x", version_code=42,
              signature_sha256="aa" * 32)
    a2 = _apk("/a2.apk", package_name="com.example.x", version_code=42,
              signature_sha256="bb" * 32)
    warnings = check_signature_conflicts([a1, a2])
    assert any("com.example.x" in w and "签名" in w for w in warnings)
    assert any("疑似重复" in w for w in warnings)
    assert check_signature_conflicts([]) == []
    assert check_signature_conflicts([a1]) == []
    a3 = _apk("/a1.apk", package_name="com.example.x", version_code=43,
              signature_sha256="aa" * 32)
    assert check_signature_conflicts([a1, a3]) == []  # 同签名、不同版本不警告


# ---------------------------------------------------------------------------
# S3：日志按天滚动 + 自动清理
# ---------------------------------------------------------------------------
def test_s3_logging_daily_rotation(tmp_path):
    from adbinstall.logging_setup import setup_logging
    logger = logging.getLogger("adbinstall")
    saved = list(logger.handlers)
    for h in saved:
        logger.removeHandler(h)
    try:
        got = setup_logging(log_dir=tmp_path / "logs", retention_days=7)
        assert got is logger
        file_handlers = [h for h in logger.handlers
                         if isinstance(h, TimedRotatingFileHandler)]
        assert len(file_handlers) == 1
        fh = file_handlers[0]
        assert fh.backupCount == 7
        assert fh.when == "MIDNIGHT"
        assert any("Redact" in type(f).__name__
                   for h in logger.handlers for f in h.filters)
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:  # noqa: BLE001
                pass
        for h in saved:
            logger.addHandler(h)


# ---------------------------------------------------------------------------
# S5：预设/历史导出导入
# ---------------------------------------------------------------------------
def test_s5_bundle_roundtrip(tmp_path):
    from adbinstall.core.bundle import export_bundle, import_bundle
    store = PresetStore(tmp_path / "presets.json")
    hist = HistoryStore(tmp_path / "history.json")
    store.put(_preset(tmp_path, mode="FTP"))
    now = time.time()
    hist.record_run({"started_at": now, "ended_at": now, "duration": 1.0,
                     "mode": "FTP", "preset": "门店标配", "total": 1,
                     "success": 1, "pushed": 0, "failed": 0, "skipped": 0,
                     "verified": 0, "mismatch": 0, "unverified": 0,
                     "cancelled": False, "tasks": []})
    bundle_path = tmp_path / "bundle.json"
    out = export_bundle(bundle_path, presets=store,
                        history_runs=hist.list_runs(),
                        settings={"ftp_concurrency": 3,
                                  "password": "secret123"})
    assert Path(out) == bundle_path
    assert "secret123" not in bundle_path.read_text(encoding="utf-8")
    # 导进全新 store：预设与历史都在；再导一次去重，不重复。
    store2 = PresetStore(tmp_path / "presets2.json")
    hist2 = HistoryStore(tmp_path / "history2.json")
    res = import_bundle(bundle_path, preset_store=store2,
                        history_store=hist2)
    assert res["presets_imported"] == 1
    assert res["history_imported"] == 1
    assert res["errors"] == []
    assert "门店标配" in store2.list_names()
    assert len(hist2.list_runs()) == 1
    res2 = import_bundle(bundle_path, preset_store=store2,
                         history_store=hist2)
    assert res2["presets_skipped"] == 1


def test_s5_bundle_corrupt_import_raises(tmp_path):
    from adbinstall.core.bundle import import_bundle
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        import_bundle(bad, preset_store=PresetStore(tmp_path / "p.json"))
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"format": "something-else", "version": 1}),
                     encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        import_bundle(wrong, preset_store=PresetStore(tmp_path / "p.json"))
    with pytest.raises(FileNotFoundError):
        import_bundle(tmp_path / "nope.json",
                      preset_store=PresetStore(tmp_path / "p.json"))


# ---------------------------------------------------------------------------
# 接线面：Qt/Tk 按固定接口 import 核心模块
# ---------------------------------------------------------------------------
def test_wiring_core_modules_importable():
    from adbinstall.core.bundle import export_bundle, import_bundle
    from adbinstall.core.export import build_failure_log_zip
    from adbinstall.core.wifi_reconnect import WifiReconnectManager
    assert callable(export_bundle)
    assert callable(import_bundle)
    assert callable(build_failure_log_zip)
    assert callable(WifiReconnectManager)
