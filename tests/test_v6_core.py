# -*- coding: utf-8 -*-
"""v6 核心层回归测试：P1 每一项各一个（另加 G-7/G-8/G-9/G-10/G-12 与
Must/Should 各项的验收测试；M10 除外，进 tests/test_v6_scan.py）。

只测核心层（adbinstall/ 除 qt_app/tk_app），不依赖真机真 adb；
需要网络/进程处一律用 fake 注入。
"""
from __future__ import annotations

import json
import logging
import socket
import struct
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from adbinstall import __main__ as cli
from adbinstall.adb.installer import adaptive_install_timeout
from adbinstall.apk.bundletool import missing_bundletool_message
from adbinstall.apk.cache import ApkCache
from adbinstall.apk.details import detail_rows
from adbinstall.apk.parser import infer_channel, parse_apk
from adbinstall.apk.signature import check_signature_conflicts
from adbinstall.config import Settings
from adbinstall.core.apk_groups import (
    add_apk_to_group, create_group, delete_group, list_groups,
    remove_apk_from_group, rename_group, resolve_group_files)
from adbinstall.core.batch_engine import BatchEngine
from adbinstall.core.concurrency import suggest_concurrency
from adbinstall.core.dashboard import compute_stats
from adbinstall.core.device_history import (
    is_unstable, recent_events, record_event)
from adbinstall.core.device_watcher import DeviceWatcher
from adbinstall.core.dryrun import plan_run
from adbinstall.core.export import _scrub_settings_snapshot
from adbinstall.core.ftp_engine import FtpPushEngine
from adbinstall.core.groups import ensure_groups, list_groups as list_dev_groups
from adbinstall.core.history import HistoryStore, build_run_record
from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks)
from adbinstall.core.precheck import assess_precheck, check_battery, check_space
from adbinstall.core.presets import Preset, PresetApk, PresetDevice, PresetStore
from adbinstall.core.resume import (
    build_snapshot, load_snapshot, mark_task_done, pending_count,
    save_snapshot, snapshot_has_pending)
from adbinstall.core.scan_dedup import (
    detect_ip_changes, fingerprint_from_probe, merge_scan_results,
    pin_known_devices)
from adbinstall.core.wifi_reconnect import WifiReconnectManager
from adbinstall.errors import (
    AdbTimeoutError, InstallFailed, TransferOutcomeUncertain,
    is_auto_retryable_failure, is_retryable_ftp_failure)
from adbinstall.ftp.client import FtpConnection
from adbinstall.ftp.scanner import (
    estimate_scan_seconds, scan_ports_warning)
from adbinstall.models import (
    ApkInfo, ConnectionType, DeviceInfo, DeviceStatus, FtpEndpoint,
    InstallMode, InstallStatus, ParseStatus, RunSummary)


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

    def run(self, tasks, preset_name=None):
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
                  apk_parser=None, report_path=None):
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
        history_store=hist, report_path=report_path)


_ANDROID_NS = "http://schemas.android.com/apk/res/android"


def _build_axml(elements):
    """手工构造 AXML（UTF-16 字符串池，与 tests/test_v4_apk.py 同款）。

    elements: [(元素名, [(命名空间或 None, 属性名, 's' 或 'i', 值), ...])]
    """
    strings = []

    def sidx(s):
        if s not in strings:
            strings.append(s)
        return strings.index(s)

    for name, attrs in elements:
        sidx(name)
        for ns, attr, kind, val in attrs:
            if ns:
                sidx(ns)
            sidx(attr)
            if kind == "s":
                sidx(val)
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
        raw_attrs = []
        for ns, attr, kind, val in attrs:
            ns_i = sidx(ns) if ns else -1
            if kind == "s":
                raw_attrs.append(struct.pack(
                    "<iiiHBBI", ns_i, sidx(attr), sidx(val), 8, 0, 0x03,
                    sidx(val)))
            else:
                raw_attrs.append(struct.pack(
                    "<iiiHBBI", ns_i, sidx(attr), -1, 8, 0, 0x10, val))
        el = struct.pack("<HHI", 0x0102, 36, 36 + len(raw_attrs) * 20)
        el += struct.pack("<II", 1, 0xFFFFFFFF)
        el += struct.pack("<iiHHHHHH", -1, sidx(name), 20, 20,
                          len(raw_attrs), 0xFFFF, 0xFFFF, 0xFFFF)
        for a in raw_attrs:
            el += a
        chunks += el
    header = struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(chunks))
    return header + bytes(pool) + bytes(chunks)


def _make_minimal_apk(tmp_path: Path, name: str = "app.apk",
                      package: str = "com.example.min") -> Path:
    """能被 Tier1 解析的最小 APK：默认包名 com.example.min，版本 1.2/7，
    minSdk 24，targetSdk 34，应用名 Mini。"""
    manifest = _build_axml([
        ("manifest", [(None, "package", "s", package),
                      (_ANDROID_NS, "versionName", "s", "1.2"),
                      (_ANDROID_NS, "versionCode", "i", 7)]),
        ("uses-sdk", [(_ANDROID_NS, "minSdkVersion", "i", 24),
                      (_ANDROID_NS, "targetSdkVersion", "i", 34)]),
        ("application", [(_ANDROID_NS, "label", "s", "Mini")]),
    ])
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("AndroidManifest.xml", manifest)
    return p


# ---------------------------------------------------------------------------
# G-7：重跑超时放宽 / 第 1 次现场保留 / started_at 重置 / 历史 attempts
# ---------------------------------------------------------------------------
def test_g7_retry_timeout_widened_and_first_raw_preserved():
    logs: list[str] = []
    calls = {"n": 0}

    def executor(task, cancel):
        calls["n"] += 1
        if calls["n"] == 1:
            # 第 1 次先耗 0.5 秒再超时：started_at 若未重置，
            # 任务 duration 必然 ≥0.5 秒；重置后只计第 2 次（≈0）。
            time.sleep(0.5)
            raise AdbTimeoutError("adb 调用超时", raw_output="timeout raw 1")
        return True, "安装成功", "Success"

    engine = InstallEngine(
        "adb", InstallOptions(retry_delay_seconds=0.0),
        executor=executor, on_log=lambda e: logs.append(
            getattr(e, "text", str(e))))
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert calls["n"] == 2
    assert tasks[0].status == InstallStatus.SUCCESS
    assert tasks[0].attempts == 2
    # 两次超时值都写日志：基础超时与放宽后超时（×1.5）。
    widened = [line for line in logs if "重跑超时放宽到" in line]
    assert len(widened) == 1
    assert "第 1 次超时" in widened[0] and "秒" in widened[0]
    # 第 1 次的 message/raw 拼进最终 raw_output。
    assert "第 1 次失败" in (tasks[0].raw_output or "")
    assert "timeout raw 1" in (tasks[0].raw_output or "")
    # started_at 已重置：第 2 次耗时单独计（远小于第 1 次耗的 0.5 秒）。
    assert tasks[0].duration < 0.4


def test_g7_retry_failure_keeps_first_raw_and_history_attempts(tmp_path):
    def executor(task, cancel):
        raise AdbTimeoutError("adb 调用超时", raw_output="timeout raw 1")

    engine = InstallEngine(
        "adb", InstallOptions(retry_delay_seconds=0.0), executor=executor)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    engine.run(tasks)
    assert tasks[0].status == InstallStatus.FAILED
    assert tasks[0].attempts == 2
    assert "第 1 次失败" in (tasks[0].raw_output or "")
    assert "timeout raw 1" in (tasks[0].raw_output or "")
    # 历史记录给任务记 attempts 字段（重跑来的成功/失败一眼看得出）。
    summary = RunSummary(total=1, failed=1, started_at=0.0, ended_at=1.0)
    rec = build_run_record(summary, tasks, preset_name="门店标配")
    assert rec["tasks"][0]["attempts"] == 2
    hist = HistoryStore(path=tmp_path / "history.json")
    hist.record_run(rec)
    assert hist.list_runs()[0]["tasks"][0]["attempts"] == 2


# ---------------------------------------------------------------------------
# G-8：WiFi 重连——手动断开 / 授权态不烧重连 / 稳定键取消
# ---------------------------------------------------------------------------
def test_g8_manual_during_connect_cancels_callback():
    reconnected: list[str] = []

    def connect_fn(device):
        # 用户在 connect 这一秒内手动断开：connect 返回 True 也不能回调。
        mgr.device_disconnected_manually(device)
        return True

    mgr = WifiReconnectManager(connect_fn,
                               on_reconnected=lambda d: reconnected.append(d.id),
                               delays=(3600,), max_attempts=3)
    dev = _dev("192.168.1.101:5555", ConnectionType.WIFI, remark="客厅手机")
    assert mgr.device_offline(dev) == "reconnect"
    key = WifiReconnectManager._stable_key(dev)
    assert key in mgr._pending
    mgr._attempt(key)
    assert reconnected == []
    assert key not in mgr._pending


def test_g8_auth_state_never_retries():
    calls = {"n": 0}

    def connect_fn(device):
        calls["n"] += 1
        return True

    mgr = WifiReconnectManager(connect_fn, delays=(0.01,), max_attempts=5)
    dev = _dev("192.168.1.101:5555", ConnectionType.WIFI)
    assert mgr.device_offline(dev, state="unauthorized") == "auth"
    assert mgr.device_offline(dev, state="no permissions") == "auth"
    assert mgr._pending == {}
    assert calls["n"] == 0
    # 快照里消失（state=None）才进重连；unknown 忽略。
    assert mgr.device_offline(dev, state=None) == "reconnect"
    assert mgr.device_offline(dev, state="unknown") == "ignore"


def test_g8_pending_cancelled_by_stable_key_after_ip_change():
    mgr = WifiReconnectManager(lambda d: True, delays=(3600,), max_attempts=3)
    old = _dev("192.168.1.101:5555", ConnectionType.WIFI, remark="客厅手机")
    assert mgr.device_offline(old) == "reconnect"
    assert len(mgr._pending) == 1
    # 设备换 IP 后手动断开：按备注认出同一台，旧 pending 能取消。
    new = _dev("192.168.1.107:5555", ConnectionType.WIFI, remark="客厅手机")
    mgr.device_disconnected_manually(new)
    assert mgr._pending == {}
    # 之后再掉线也不进重连（已手动断开过）。
    assert mgr.device_offline(new) == "ignore"


# ---------------------------------------------------------------------------
# G-9：脱敏与导入去重
# ---------------------------------------------------------------------------
def test_g9_scrub_drops_semi_sensitive_fields():
    snap = {
        "usb_concurrency": 4,
        "saved_wifi_devices": [{"ip": "192.168.1.5", "port": 5555}],
        "device_remarks": {"SERIAL1": "客厅"},
        "device_group_map": {"SERIAL1": ["门店"]},
        "ftp_endpoints": {"ep1": {"host": "192.168.1.5", "user": "u"}},
        "adb_path": "C:/Users/Thomas/platform-tools/adb.exe",
        "custom_path": "/home/thomas/x",
        "ftp_password": "secret",
        "pairing_code": "123456",
    }
    out = _scrub_settings_snapshot(snap)
    assert out["usb_concurrency"] == 4
    for key in ("saved_wifi_devices", "device_remarks", "device_group_map",
                "ftp_endpoints", "adb_path", "custom_path", "ftp_password",
                "pairing_code"):
        assert key not in out


def test_g9_devices_json_redacted(tmp_path):
    from adbinstall.core.export import build_failure_log_zip
    dev = _dev("D1")
    dev.model = "Pixel 8（配对码 999999）"
    out = build_failure_log_zip([], [dev], {"usb_concurrency": 4},
                                "安装失败：密码：hunter2", tmp_path)
    with zipfile.ZipFile(out) as zf:
        devices_text = zf.read("devices.json").decode("utf-8")
        log_text = zf.read("install.log").decode("utf-8")
    assert "999999" not in devices_text
    assert "hunter2" not in log_text


def test_g9_history_import_dedups_by_triple(tmp_path):
    from adbinstall.core.bundle import (
        BUNDLE_FORMAT, BUNDLE_VERSION, import_bundle)
    run = {"started_at": time.time() - 60, "ended_at": time.time(),
           "mode": "ADB", "total": 2, "success": 2, "tasks": []}
    bundle = {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
              "presets": {}, "history": [dict(run), dict(run)]}
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    hist = HistoryStore(path=tmp_path / "history.json")
    result = import_bundle(path, preset_store=PresetStore(tmp_path / "p.json"),
                           history_store=hist)
    assert result["history_imported"] == 1
    assert result["history_skipped"] == 1
    # 再导一次同一文件：已有记录也去重。
    result2 = import_bundle(path, preset_store=PresetStore(tmp_path / "p.json"),
                            history_store=hist)
    assert result2["history_imported"] == 0
    assert result2["history_skipped"] == 2


# ---------------------------------------------------------------------------
# G-10：BatchEngine 合并只用终态重算
# ---------------------------------------------------------------------------
def test_g10_merge_ignores_inflated_sub_summary():
    class _InflatedEngine:
        """子引擎汇总虚报 success=99，终态任务只有 1 成功。"""

        def __init__(self):
            self.tasks = []
            self.on_task = None
            self.options = InstallOptions()
            self._global_sem = threading.Semaphore(8)

        def run(self, tasks, preset_name=None):
            self.tasks = list(tasks)
            for t in tasks:
                t.status = InstallStatus.SUCCESS
                t.message = "安装成功"
            return RunSummary(total=len(tasks), success=99,
                              started_at=0.0, ended_at=1.0)

    adb_eng = _InflatedEngine()
    ftp_eng = _InflatedEngine()
    engine = BatchEngine(adb_eng, ftp_eng, history_store=None)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    summary = engine.run(tasks)
    assert summary.success == 1  # 重算值，不是子引擎虚报的 99
    assert summary.total == 1


# ---------------------------------------------------------------------------
# G-12：avg_speed 接线 / eof 单词边界 / 中文永不重跑 / clamp / stop 兜底
# ---------------------------------------------------------------------------
def test_g12_avg_speed_wires_into_timeout():
    opts = InstallOptions(avg_speed_bps=100_000.0)  # 100 KB/s，很慢
    engine = InstallEngine("adb", opts)
    # 10MB 的 APK：按速度估算要 100 秒×2+30=230 秒，大于档位 60 秒，
    # 取较大值——avg_speed 若没接线只会返回档位值。
    big = _apk("/big.apk", file_size=10 * 1024 * 1024)
    task = build_tasks([_dev("D1")], [big])[0]
    assert engine._install_timeout_for(task) >= 200
    assert engine._install_timeout_for(task) == adaptive_install_timeout(
        big.file_size, False, 1.0, avg_speed_bps=100_000.0)


def test_g12_eof_word_boundary_and_chinese_never_retry():
    # 路径里含 "eof" 子串（如 /home/eofiles/x.apk）不算可重跑；
    # 裸词 "eof"（服务端断开）算可重跑。
    assert is_auto_retryable_failure("open /home/eofiles/x.apk failed") is False
    assert is_retryable_ftp_failure("open /home/eofiles/x.apk failed") is False
    assert is_auto_retryable_failure("connection closed: eof") is True
    assert is_retryable_ftp_failure("connection closed: eof") is True
    # 中文永不重跑标记优先：签名校验超时也不重跑。
    assert is_auto_retryable_failure("签名校验超时") is False
    assert is_auto_retryable_failure("timeout 签名校验超时") is False
    assert is_auto_retryable_failure("空间不足") is False


def test_g12_clamp_rejects_float_and_bool_ports(caplog):
    s = Settings(ftp_scan_ports=[2121, 21.5, True, "5555", 0, 70000])
    with caplog.at_level(logging.WARNING):
        s.clamp()
    assert 21.5 not in s.ftp_scan_ports and True not in s.ftp_scan_ports
    assert 2121 in s.ftp_scan_ports and 5555 in s.ftp_scan_ports
    assert 0 not in s.ftp_scan_ports and 70000 not in s.ftp_scan_ports
    assert any("2121.5" in r.message or "21.5" in r.message
               for r in caplog.records)


class _CloseWakesProc:
    """terminate() 唤不醒 readline，只有 close() 能唤醒（与 v5 的
    _BlockingProc 相反：那里的 terminate() 会唤醒）。

    对应 stop() 的 close-stdout 兜底分支：只靠 terminate() 停不掉，
    靠 close(stdout) 才能让读行线程退出。
    """

    def __init__(self):
        self.stdout = self
        self._released = threading.Event()
        self.terminated = False
        self.closed = False

    def readline(self):
        self._released.wait(timeout=30)
        return ""  # EOF，读行循环退出

    def close(self):
        self.closed = True
        self._released.set()

    def terminate(self):
        self.terminated = True  # 刻意不唤醒 readline

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


def test_g12_watcher_stop_close_stdout_wakes_readline():
    proc = _CloseWakesProc()
    watcher = DeviceWatcher("adb", debounce_seconds=0.05,
                            process_factory=lambda adb: proc,
                            max_restarts=0)
    watcher.start()
    assert watcher.is_running
    time.sleep(0.2)
    watcher.stop(timeout=3)
    assert proc.terminated
    assert proc.closed  # close-stdout 兜底分支确实走了
    assert not watcher.is_running


# ---------------------------------------------------------------------------
# P2-18：静默汇总日志行直接用 summary.skipped
# P2-11/S9：--report 与 dangerous_skips 进 BatchEngine.tasks
# ---------------------------------------------------------------------------
def test_p2_18_summary_line_uses_skipped_directly_and_s9_report(tmp_path):
    sdir = tmp_path / "preset"
    sdir.mkdir()
    store = PresetStore(tmp_path / "presets.json")
    preset = _preset(sdir, apks=(("com.example.app1", 42),
                                 ("com.example.app2", 42)),
                     options={"replace": True, "grant": True,
                              "downgrade": True})
    store.put(preset)
    hist = HistoryStore(path=tmp_path / "history.json")
    log_path = tmp_path / "headless.log"
    report_path = tmp_path / "report.html"
    engine = _FakeEngine()

    def installed_version_fn(device_id, package):
        # app1 设备上版本码更高 → 需降级，静默跳过；app2 未装 → 可跑。
        if package == "com.example.app1":
            return "9.9", 100
        return None, None

    code = _run_headless(store, "门店标配", devices=[_dev("emulator-5554")],
                         hist=hist, log_path=log_path, engine=engine,
                         installed_version_fn=installed_version_fn,
                         report_path=report_path)
    assert code == 1  # 有跳过
    text = log_path.read_text(encoding="utf-8")
    # P2-18：汇总行直接用重算后的 skipped=1，不能再加 len(dangerous_skips)
    # 变成“跳过 2”。
    assert "跳过 1（含静默跳过降级 1 个）" in text
    assert "跳过 2" not in text
    # S9：dangerous_skips 进了 engine.tasks（从而进历史与报告）。
    assert len(engine.tasks) == 2
    assert any(t.status == InstallStatus.SKIPPED for t in engine.tasks)
    assert report_path.exists()
    html = report_path.read_text(encoding="utf-8")
    # 报告按设备汇总：跳过的 app1 进“缺了哪个包”，成功的 app2 不单列；
    # 表头汇总写“共 2 个任务：成功 1 · … · 跳过 1”。
    assert "app1.apk" in html
    assert "共 2 个任务：成功 1" in html
    assert "跳过 1" in html


# ---------------------------------------------------------------------------
# P2-19：端口数超 5 个给上限/耗时提示
# ---------------------------------------------------------------------------
def test_p2_19_scan_ports_warning_and_estimate():
    assert scan_ports_warning((2121, 21)) is None
    assert scan_ports_warning((2121, 21, 5555, 5554, 8022)) is None
    warn = scan_ports_warning((2121, 21, 5555, 5554, 8022, 2222))
    assert warn is not None and "6" in warn
    # 估算：254 台 × 6 端口 × 0.5 秒 / 64 线程 ≈ 12 秒。
    est = estimate_scan_seconds(254, 6, 64, 0.5)
    assert 11.0 < est < 13.0
    assert "最坏耗时约" in (scan_ports_warning((2121,) * 6, host_count=254)
                          or "")


# ---------------------------------------------------------------------------
# P2-11：全坏导入退出码 2 + 覆盖了谁
# ---------------------------------------------------------------------------
def test_p2_11_import_all_bad_exits_2_and_overwritten_reported(
        tmp_path, capsys, monkeypatch):
    from adbinstall import __main__ as cli_main
    from adbinstall.core.bundle import BUNDLE_FORMAT, BUNDLE_VERSION

    def _bundle(presets):
        return {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
                "presets": presets, "history": []}

    # 全坏：两个预设都损坏（options 不是对象 → from_dict 抛错；
    # 42 不是对象），0 导入 → 退出码 2。
    # 注意：夹具必须真的导不进去——"devices": "not-a-list" 这类
    # 只会被 from_dict 逐字符过滤成空列表，反而会当成空预设导入，
    # 还会污染默认 presets.json（2026-11-29 已踩过一次）。
    # _import_presets 内部自己建 store，先用 monkeypatch 把默认
    # store 指向 tmp 目录，测试绝不碰真实默认目录。
    store_path = tmp_path / "presets.json"
    hist_path = tmp_path / "history.json"
    monkeypatch.setattr("adbinstall.core.presets.PresetStore",
                        lambda: PresetStore(store_path))
    monkeypatch.setattr("adbinstall.core.history.HistoryStore",
                        lambda: HistoryStore(path=hist_path))
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_bundle({
        "坏1": {"options": "not-a-dict"},
        "坏2": 42,
    }), ensure_ascii=False), encoding="utf-8")
    code = cli_main._import_presets(str(bad))
    assert code == 2
    assert PresetStore(store_path).list_names() == []

    # 同名不同内容 → 覆盖，打印“覆盖了谁”，退出码 0。
    good1 = tmp_path / "good1.json"
    good1.write_text(json.dumps(_bundle({
        "P1": {"name": "P1", "devices": [{"device_id": "d1", "remark": ""}],
               "apks": [], "options": {}, "mode": "mixed"},
    }), ensure_ascii=False), encoding="utf-8")
    assert cli_main._import_presets(str(good1)) == 0
    good2 = tmp_path / "good2.json"
    good2.write_text(json.dumps(_bundle({
        "P1": {"name": "P1",
               "devices": [{"device_id": "d2", "remark": ""}],
               "apks": [], "options": {}, "mode": "mixed"},
    }), ensure_ascii=False), encoding="utf-8")
    assert cli_main._import_presets(str(good2)) == 0
    out = capsys.readouterr().out
    assert "已覆盖同名预设：P1" in out
    assert PresetStore(store_path).get("P1").devices[0].device_id == "d2"


# ---------------------------------------------------------------------------
# P1-1：ensure_groups
# ---------------------------------------------------------------------------
def test_p1_1_ensure_groups_creates_missing():
    settings = Settings()
    settings.groups = []
    out = ensure_groups(settings, ["门店", " 仓库 ", "门店", ""])
    assert out == ["门店", "仓库"]
    assert "门店" in list_dev_groups(settings)
    assert "仓库" in list_dev_groups(settings)
    # 已定义的直接返回规范名，不重复建组。
    out2 = ensure_groups(settings, ["门店"])
    assert out2 == ["门店"]
    assert list_dev_groups(settings).count("门店") == 1


# ---------------------------------------------------------------------------
# M1：断网/断电续跑快照
# ---------------------------------------------------------------------------


def _snapshot_tasks():
    tasks = build_tasks([_dev("D1"), _dev("D2")],
                        [_apk("/a.apk"), _apk("/b.apk")])
    return tasks


def test_m1_resume_round_trip_and_crash_stays_pending(tmp_path):
    tasks = _snapshot_tasks()
    opts = InstallOptions(replace=True, auto_retry_failed=True,
                          timeout_multiplier=1.0)
    snap = build_snapshot(tasks, opts)
    assert snap["version"] == 1
    assert "created_at" in snap
    assert len(snap["tasks"]) == 4
    assert all(t["state"] == "pending" for t in snap["tasks"])
    assert all(t["attempts"] == 0 for t in snap["tasks"])
    assert snapshot_has_pending(snap) is True
    assert pending_count(snap) == 4
    path = tmp_path / "resume_snapshot.json"
    save_snapshot(path, snap)
    loaded = load_snapshot(path)
    assert loaded is not None and loaded["version"] == 1
    # 完成一个、失败一个，崩溃时正在跑的仍是 pending（不是成功）。
    first_key = loaded["tasks"][0]["key"]
    assert mark_task_done(loaded, first_key) is True
    loaded["tasks"][1]["state"] = "failed"
    save_snapshot(path, loaded)
    reloaded = load_snapshot(path)
    assert pending_count(reloaded) == 2
    assert snapshot_has_pending(reloaded) is True
    assert reloaded["tasks"][0]["state"] == "done"
    assert reloaded["tasks"][1]["state"] == "failed"
    assert reloaded["tasks"][2]["state"] == "pending"
    # 损坏的快照返回 None 不抛错；缺失返回 None。
    path.write_text("{not json", encoding="utf-8")
    assert load_snapshot(path) is None
    assert load_snapshot(tmp_path / "nope.json") is None


def test_m1_snapshot_options_strip_secrets():
    tasks = _snapshot_tasks()
    snap = build_snapshot(tasks, {
        "preset": "门店标配", "replace": True,
        "ftp_password": "hunter2", "pairing_code": "999999",
        "adb_path": "C:/x/adb.exe",
    })
    text = json.dumps(snap, ensure_ascii=False)
    assert "hunter2" not in text and "999999" not in text
    assert "C:/x/adb.exe" not in text
    assert snap["options"]["replace"] is True


def test_m1_batch_engine_writes_and_clears_snapshot(tmp_path):
    class _OkEngine:
        def __init__(self):
            self.tasks = []
            self.on_task = None
            self.options = InstallOptions()
            self._global_sem = threading.Semaphore(8)

        def run(self, tasks, preset_name=None):
            self.tasks = list(tasks)
            for t in tasks:
                t.status = InstallStatus.SUCCESS
                t.message = "安装成功"
                if self.on_task is not None:
                    from adbinstall.core.events import TaskEvent
                    self.on_task(TaskEvent(t.id, InstallStatus.SUCCESS,
                                           "安装成功"))
            return RunSummary(total=len(tasks), success=len(tasks),
                              started_at=0.0, ended_at=1.0)

    hist = HistoryStore(path=tmp_path / "history.json")
    engine = BatchEngine(_OkEngine(), _OkEngine(), history_store=hist)
    tasks = build_tasks([_dev("D1")], [_apk("/a.apk")])
    snap_path = tmp_path / "resume_snapshot.json"
    summary = engine.run(tasks, preset_name="门店标配")
    assert summary.success == 1
    # 全部跑完清快照。
    assert not snap_path.exists()
    # 快照在运行中确实写过：运行开始时快照已存在且全 pending。

    class _WatchEngine(_OkEngine):
        def run(self, tasks, preset_name=None):
            assert snap_path.exists()
            mid = load_snapshot(snap_path)
            assert mid is not None
            assert all(t["state"] == "pending" for t in mid["tasks"])
            return super().run(tasks, preset_name)

    engine2 = BatchEngine(_WatchEngine(), _WatchEngine(), history_store=hist)
    engine2.run(build_tasks([_dev("D1")], [_apk("/a.apk")]),
                preset_name="门店标配")
    assert not snap_path.exists()


# ---------------------------------------------------------------------------
# M5：APK 组
# ---------------------------------------------------------------------------
def test_m5_apk_groups_crud_and_resolve(tmp_path):
    store = tmp_path / "apk_groups.json"
    assert list_groups(store) == []
    assert create_group(store, "门店标配") is True
    assert create_group(store, "门店标配") is False  # 已存在
    apk1 = _make_minimal_apk(tmp_path, "app1.apk")
    apk2 = _make_minimal_apk(tmp_path, "app2.apk",
                             package="com.example.other")
    assert add_apk_to_group(store, "门店标配", str(apk1)) is True
    assert add_apk_to_group(store, "门店标配", str(apk1)) is False  # 去重
    assert add_apk_to_group(store, "新组", str(apk2)) is True  # 自动建组
    groups = list_groups(store)
    assert [g["name"] for g in groups] == ["新组", "门店标配"]
    # 按包名匹配：文件换文件夹也能找到。
    moved_dir = tmp_path / "moved"
    moved_dir.mkdir()
    moved = moved_dir / "app1.apk"
    moved.write_bytes(apk1.read_bytes())
    apk1.unlink()
    resolved = resolve_group_files(store, "门店标配", [tmp_path])
    assert len(resolved) == 1
    assert resolved[0]["found"] is True
    assert resolved[0]["path"] == str(moved)
    assert resolved[0]["package"] == "com.example.min"
    # 挪走找不到了：found=False，不静默跳过。
    moved.unlink()
    resolved = resolve_group_files(store, "门店标配", [tmp_path])
    assert resolved[0]["found"] is False
    # 改名/删 APK/删组。
    assert rename_group(store, "门店标配", "门店新版") is True
    assert rename_group(store, "门店新版", "新组") is False  # 目标已存在
    assert remove_apk_from_group(store, "门店新版", str(apk1)) is True
    assert remove_apk_from_group(store, "门店新版", str(apk1)) is False
    assert delete_group(store, "门店新版") is True
    assert delete_group(store, "门店新版") is False
    assert [g["name"] for g in list_groups(store)] == ["新组"]
    # 损坏的存储文件隔离后按空处理，不抛错。
    store.write_text("{bad", encoding="utf-8")
    assert list_groups(store) == []


# ---------------------------------------------------------------------------
# M6：统计仪表盘
# ---------------------------------------------------------------------------
def _run_dict(total, success, tasks, ended_at):
    return {"total": total, "success": success, "tasks": tasks,
            "ended_at": ended_at, "started_at": ended_at - 60}


def test_m6_dashboard_empty_and_counts():
    assert compute_stats([]) == {
        "total_installs": 0, "success_rate": 0.0,
        "top_apks": [], "top_devices": [], "daily_30d": []}
    now = time.time()
    runs = [
        _run_dict(3, 2, [
            {"package": "com.a", "device_name": "客厅", "status": "SUCCESS"},
            {"package": "com.a", "device_name": "客厅", "status": "FAILED"},
            {"package": "com.b", "device_name": "仓库", "status": "SUCCESS"},
        ], now),
        _run_dict(2, 2, [
            {"package": "com.a", "device_name": "仓库", "status": "SUCCESS"},
            {"package": "com.c", "device_id": "D9", "status": "SUCCESS"},
        ], now - 86400),
        # 40 天前的运行不进 daily_30d，但计入累计。
        _run_dict(1, 0, [
            {"package": "com.old", "device_name": "旧机", "status": "FAILED"},
        ], now - 40 * 86400),
    ]
    stats = compute_stats(runs)
    assert stats["total_installs"] == 6
    assert stats["success_rate"] == pytest.approx(4 / 6)
    assert stats["top_apks"][0] == {"package": "com.a", "count": 3}
    assert stats["top_devices"][0] == {"device": "客厅", "count": 2}
    assert len(stats["daily_30d"]) == 2  # 今天 + 昨天，40 天前的不在内
    assert stats["daily_30d"][0]["total"] == 2
    assert stats["daily_30d"][1]["total"] == 3


# ---------------------------------------------------------------------------
# M7：扫描去重
# ---------------------------------------------------------------------------
def test_m7_fingerprint_merge_same_device_two_ips():
    a = {"host": "192.168.1.101", "port": 2121, "banner": "220 FTP",
         "matched_device_id": "emulator-5554"}
    b = {"host": "192.168.1.107", "port": 2121, "banner": "220 ftp",
         "matched_device_id": "emulator-5554"}
    assert fingerprint_from_probe(a) == fingerprint_from_probe(b)
    merged = merge_scan_results([a, b])
    assert len(merged) == 1
    assert merged[0]["merged"] is True
    assert set(merged[0]["ips"]) == {"192.168.1.101", "192.168.1.107"}
    # 指纹不一致不合并；取不到身份字段（banner 相同也不行）不合并。
    c = {"host": "192.168.1.108", "port": 2121, "banner": "220 FTP",
         "matched_device_id": "other-1"}
    assert len(merge_scan_results([a, c])) == 2
    d = {"host": "192.168.1.109", "port": 2121, "banner": "220 FTP"}
    e = {"host": "192.168.1.110", "port": 2121, "banner": "220 FTP"}
    assert fingerprint_from_probe(d) is None
    assert len(merge_scan_results([d, e])) == 2
    assert "ips" not in merge_scan_results([d, e])[0]


# ---------------------------------------------------------------------------
# M8：并发自动调
# ---------------------------------------------------------------------------
def test_m8_suggest_concurrency():
    # manual 原样返回。
    assert suggest_concurrency(10, 5.0, 4, 8, "manual") == (4, "手动模式，未调整并发")
    # auto：设备多、装得快 → +1。
    new, reason = suggest_concurrency(10, 5.0, 4, 8, "auto")
    assert new == 5
    # auto：设备比并发少 → -1。
    new, _ = suggest_concurrency(2, 5.0, 4, 8, "auto")
    assert new == 3
    # auto：每次最多 ±1（目标 8 也只挪 1）。
    new, _ = suggest_concurrency(16, 5.0, 4, 8, "auto")
    assert new == 5
    # auto：历史平均 >60 秒 → 目标再减一档：当前 7、在线 10 台时，
    # 装得快目标 8（→8），装得慢目标 7（→7，不升）。
    new, _ = suggest_concurrency(10, 5.0, 7, 8, "auto")
    assert new == 8
    new, _ = suggest_concurrency(10, 90.0, 7, 8, "auto")
    assert new == 7
    # 永不超过上限；已超上限直接降到上限（不受 ±1 限制）。
    assert suggest_concurrency(16, 5.0, 12, 8, "auto")[0] == 8
    assert suggest_concurrency(16, 5.0, 9, 8, "auto")[0] == 8
    # 无在线设备不调。
    assert suggest_concurrency(0, 5.0, 4, 8, "auto")[0] == 4


def test_m8_batch_engine_auto_applies_and_logs(caplog):
    class _OkEngine:
        def __init__(self):
            self.tasks = []
            self.on_task = None
            self.options = InstallOptions()
            self._global_sem = threading.Semaphore(8)

        def run(self, tasks, preset_name=None):
            self.tasks = list(tasks)
            return RunSummary(total=len(tasks), started_at=0.0, ended_at=1.0)

    adb_eng, ftp_eng = _OkEngine(), _OkEngine()
    opts = InstallOptions(global_concurrency=8, concurrency_mode="auto")
    adb_eng.options = opts
    engine = BatchEngine(adb_eng, ftp_eng, history_store=None)
    with caplog.at_level(logging.INFO):
        engine.run(build_tasks([_dev("D1")], [_apk("/a.apk")]))
    # 1 台在线设备、当前 8 → 目标 1，±1 后为 7。
    assert engine.last_concurrency is not None
    assert engine.last_concurrency[0] == 7
    assert any("并发自动调" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# M9：预演命令（核心 plan_run + CLI --dry-run / --check-preset）
# ---------------------------------------------------------------------------
def _dryrun_preset(tmp_path):
    sdir = tmp_path / "preset"
    sdir.mkdir(exist_ok=True)
    apk_ok = _make_minimal_apk(tmp_path, "ok.apk")
    preset = Preset(
        name="门店标配",
        devices=[PresetDevice(device_id="D1", remark=""),
                 PresetDevice(device_id="D2", remark=""),
                 PresetDevice(device_id="D3", remark="")],
        apks=[PresetApk(package_name="com.example.min", version_code=7,
                        version_name="1.2", path=str(apk_ok)),
              PresetApk(package_name="com.example.missing", version_code=1,
                        version_name="1.0", path=str(tmp_path / "no.apk"))],
        options={"replace": True}, mode="mixed")
    return preset


def test_m9_plan_run_three_lists(tmp_path):
    preset = _dryrun_preset(tmp_path)
    d1 = _dev("D1", model="客厅", free_space_bytes=10 * 1024 * 1024)
    d2 = _dev("D2", model="仓库", free_space_bytes=10)  # 空间不够（APK 几百字节）
    d3 = _dev("D3", model="离线机", is_online=False,
              status=DeviceStatus.OFFLINE)
    apks = [parse_apk(str(tmp_path / "ok.apk"))]
    plan = plan_run(preset, [d1, d2, d3], apks, Settings())
    install_keys = [(i["device"], i["apk"]) for i in plan["install"]]
    fail_keys = [(i["device"], i["apk"]) for i in plan["fail"]]
    # 清单里的设备/APK 用显示名：设备是 model/备注，APK 是“应用名 版本”。
    assert ("客厅", "Mini 1.2") in install_keys
    assert ("", "com.example.missing") in fail_keys  # APK 文件不存在
    assert ("仓库", "Mini 1.2") in fail_keys  # 空间不足
    assert ("离线机", "Mini 1.2") in fail_keys  # 设备离线


def test_m9_plan_run_signature_conflict_skips(tmp_path):
    # 两份同包不同签名、不同版本码的 APK（match_apk 按包名+版本码匹配，
    # 同包同版本的两条预设只会匹配到同一份，进不了 apks_ok）。
    _make_minimal_apk(tmp_path, "ok.apk")
    ok2 = tmp_path / "ok2.apk"
    ok2.write_bytes((tmp_path / "ok.apk").read_bytes())
    a = parse_apk(str(tmp_path / "ok.apk"))
    b = parse_apk(str(ok2))
    b.version_code = 8
    a.signature_sha256 = "cafebabe" * 8
    b.signature_sha256 = "deadbeef" * 8
    preset = Preset(
        name="冲突预设",
        devices=[PresetDevice(device_id="D1", remark="")],
        apks=[PresetApk(package_name="com.example.min", version_code=7,
                        version_name="1.2",
                        path=str(tmp_path / "ok.apk")),
              PresetApk(package_name="com.example.min", version_code=8,
                        version_name="1.3", path=str(ok2))],
        options={"replace": True}, mode="mixed")
    plan = plan_run(preset, [_dev("D1")], [a, b], Settings())
    assert any(i["apk"] == "Mini 1.2" and "签名" in i["reason"]
               for i in plan["skip"])


def test_m9_dry_run_and_check_preset_cli(tmp_path, capsys):
    sdir = tmp_path / "preset"
    sdir.mkdir()
    store = PresetStore(tmp_path / "presets.json")
    apk_ok = _make_minimal_apk(tmp_path, "ok.apk")
    preset = Preset(
        name="门店标配",
        devices=[PresetDevice(device_id="D1", remark="")],
        apks=[PresetApk(package_name="com.example.min", version_code=7,
                        version_name="1.2", path=str(apk_ok))],
        options={"replace": True}, mode="mixed")
    store.put(preset)

    def _parser(p):
        return parse_apk(p)

    code = cli._dry_run("门店标配", preset_store=store,
                        device_source=lambda: [_dev("D1")],
                        apk_parser=_parser, settings=Settings())
    assert code == 0
    out = capsys.readouterr().out
    assert "【可安装】1 个" in out
    assert "0 安装 0 传输" in out
    # 预设不存在 → 2。
    assert cli._dry_run("没有这个预设", preset_store=store,
                        device_source=lambda: [], apk_parser=_parser,
                        settings=Settings()) == 2
    # --check-preset：好的预设 0；坏预设（APK 文件不存在）2 且说清哪项坏。
    assert cli._check_preset("门店标配", preset_store=store,
                             apk_parser=_parser) == 0
    bad = Preset(
        name="坏预设",
        devices=[PresetDevice(device_id="D1", remark="")],
        apks=[PresetApk(package_name="com.x", version_code=1,
                        version_name="1.0",
                        path=str(tmp_path / "gone.apk"))],
        options={}, mode="mixed")
    store.put(bad)
    code = cli._check_preset("坏预设", preset_store=store, apk_parser=_parser)
    assert code == 2
    out = capsys.readouterr().out
    assert "gone.apk" in out


# ---------------------------------------------------------------------------
# S1：签名去重提示 + FTP 续传后 SIZE 对不上自动从头重传
# ---------------------------------------------------------------------------
def test_s1_duplicate_same_package_version_different_path_warns():
    a = _apk("/dir1/app.apk", package_name="com.example.app",
             version_code=42, signature_sha256="aa" * 32)
    b = _apk("/dir2/app.apk", package_name="com.example.app",
             version_code=42, signature_sha256="aa" * 32)
    warns = check_signature_conflicts([a, b])
    assert len(warns) == 1
    assert "疑似重复" in warns[0]
    assert "com.example.app" in warns[0]


class _V6FakeFtpServer(threading.Thread):
    """tests/test_ftp.py 的假 FTP 服务精简版 + ignore_rest 开关。

    ignore_rest=True：REST 返回 350 但 STOR 无视偏移从头写
    （模拟“服务端忽略 REST”的设备）；wrong_size=True：SIZE 恒报大 1。
    """

    def __init__(self, ignore_rest=False, wrong_size=False):
        super().__init__(daemon=True)
        self.ignore_rest = ignore_rest
        self.wrong_size = wrong_size
        self.files: dict[str, bytes] = {}
        self.stor_count = 0
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._sock.settimeout(0.2)

    def run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def _handle(self, conn):
        data_sock = None
        rest = 0
        rename_from = None
        f = conn.makefile("rwb", buffering=0)
        f.write(b"220 FakeFTP ready\r\n")
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                parts = line.decode("utf-8", errors="replace").strip().split(" ", 1)
                cmd = parts[0].upper()
                arg = parts[1] if len(parts) > 1 else ""
                if cmd == "USER":
                    f.write(b"331 Need password\r\n")
                elif cmd == "PASS":
                    f.write(b"230 Logged in\r\n")
                elif cmd in ("SYST", "NOOP", "TYPE"):
                    f.write(b"200 OK\r\n")
                elif cmd == "PASV":
                    ls = socket.socket()
                    ls.bind(("127.0.0.1", 0))
                    ls.listen(1)
                    ls.settimeout(10)
                    p = ls.getsockname()[1]
                    data_sock = ls
                    f.write(f"227 Entering Passive Mode (127,0,0,1,{p >> 8},{p & 0xFF})\r\n".encode())
                elif cmd == "SIZE":
                    if arg not in self.files:
                        f.write(b"550 Not found\r\n")
                    else:
                        n = len(self.files[arg])
                        if self.wrong_size:
                            n += 1
                        f.write(f"213 {n}\r\n".encode())
                elif cmd == "REST":
                    rest = int(arg)
                    f.write(b"350 Restarting\r\n")
                elif cmd == "STOR":
                    self.stor_count += 1
                    f.write(b"150 Opening data connection\r\n")
                    ds, _ = data_sock.accept()
                    data_sock.close()
                    chunks = []
                    while True:
                        chunk = ds.recv(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    ds.close()
                    data = b"".join(chunks)
                    if self.ignore_rest:
                        self.files[arg] = data
                    else:
                        old = self.files.get(arg, b"")
                        self.files[arg] = old[:rest] + data if rest else data
                    rest = 0
                    f.write(b"226 Transfer complete\r\n")
                elif cmd == "RNFR":
                    rename_from = arg
                    f.write(b"350 Ready\r\n")
                elif cmd == "RNTO":
                    if rename_from in self.files:
                        self.files[arg] = self.files.pop(rename_from)
                    f.write(b"250 Renamed\r\n")
                elif cmd == "DELE":
                    self.files.pop(arg, None)
                    f.write(b"250 Deleted\r\n")
                elif cmd in ("CWD", "MKD"):
                    f.write(b"250 OK\r\n")
                elif cmd == "QUIT":
                    f.write(b"221 Bye\r\n")
                    break
                else:
                    f.write(b"502 Unknown\r\n")
        except (OSError, ValueError):
            pass
        finally:
            try:
                f.close()
                conn.close()
            except OSError:
                pass


def _v6_ftp_conn(srv):
    return FtpConnection(FtpEndpoint(host="127.0.0.1", port=srv.port))


def test_s1_supports_rest_accepts_350():
    """v6 S1 修正：标准服务端对 REST 回 350（已接受断点），
    supports_rest 应返回 True（旧实现用 voidcmd 只认 2xx，
    续传路径对标准服务端是死代码，v3 的续传测试因此空心通过）。"""
    srv = _V6FakeFtpServer()
    srv.start()
    try:
        conn = _v6_ftp_conn(srv)
        conn.connect()
        try:
            assert conn.supports_rest(50) is True
        finally:
            conn.close()
    finally:
        srv.stop()


def test_s1_ftp_ignores_rest_retries_from_scratch_once(tmp_path, caplog):
    srv = _V6FakeFtpServer(ignore_rest=True)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        content = b"x" * 100
        local.write_bytes(content)
        # 预埋 50 字节的断点：续传探测会认出它，REST 也通过，
        # 但服务端无视 REST，写完只有 50 字节 → SIZE 对不上 → 从头重传。
        srv.files["app.apk.part-fixed2"] = b"x" * 50
        conn = _v6_ftp_conn(srv)
        conn.connect()
        try:
            with caplog.at_level(logging.WARNING):
                name = conn.upload(local, "app.apk", tmp_suffix="fixed2")
        finally:
            conn.close()
        assert name == "app.apk"
        assert srv.files["app.apk"] == content
        assert srv.stor_count == 2  # 续传一次 + 从头重传一次
        assert any("自动从头重传一次" in r.message for r in caplog.records)
    finally:
        srv.stop()


def test_s1_ftp_size_mismatch_twice_fails_loudly(tmp_path):
    srv = _V6FakeFtpServer(wrong_size=True)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"y" * 100)
        conn = _v6_ftp_conn(srv)
        conn.connect()
        try:
            with pytest.raises(TransferOutcomeUncertain) as excinfo:
                conn.upload(local, "app.apk", tmp_suffix="fixed3")
        finally:
            conn.close()
        assert "从头重传一次后仍对不上" in str(excinfo.value)
        assert srv.stor_count == 2  # 只重传一次，不无限循环
    finally:
        srv.stop()


def test_s1_ftp_bad_part_size_deleted_and_uploaded_from_scratch(
        tmp_path, caplog):
    srv = _V6FakeFtpServer()
    srv.start()
    try:
        local = tmp_path / "app.apk"
        content = b"z" * 100
        local.write_bytes(content)
        # .part 大小 9999 ≥ 本地 100：对不上的断点，删掉从头传。
        srv.files["app.apk.part-fixed4"] = b"z" * 9999
        conn = _v6_ftp_conn(srv)
        conn.connect()
        try:
            with caplog.at_level(logging.WARNING):
                name = conn.upload(local, "app.apk", tmp_suffix="fixed4")
        finally:
            conn.close()
        assert name == "app.apk"
        assert srv.files["app.apk"] == content
        assert "app.apk.part-fixed4" not in srv.files
        assert any("断点续传跳过" in r.message for r in caplog.records)
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# S2：预检——电量与空间
# ---------------------------------------------------------------------------
def _precheck_dev(id_, battery=None, **kw):
    return SimpleNamespace(id=id_, display_name=f"设备{id_}",
                           battery_level=battery, is_selected=True, **kw)


def test_s2_assess_precheck_battery_and_space():
    dev_low = _precheck_dev("D1", battery=10)
    dev_ok = _precheck_dev("D2", battery=80)
    dev_unknown = _precheck_dev("D3", battery=None)
    apk = SimpleNamespace(file_size=1000, is_selected=True)
    # 电量：<15% 提示，<5% 加重，未知不提示。
    assert check_battery(dev_low) is not None
    assert "10%" in check_battery(dev_low)
    assert check_battery(dev_ok) is None
    assert check_battery(dev_unknown) is None
    assert "极低" in (check_battery(_precheck_dev("D4", battery=3)) or "")
    # 空间：总量 > 剩余才报；剩余未知放行。
    assert len(check_space([dev_ok], [apk], free_space_fn=lambda d: 500)) == 1
    assert check_space([dev_ok], [apk], free_space_fn=lambda d: 5000) == []
    assert check_space([dev_ok], [apk], free_space_fn=lambda d: None) == []
    # warn 模式进 warnings；block 模式进 blocks。
    # 1 条电量低（D1）+ 2 条空间不足（D1、D2 各 1 条）= 3 条。
    warn = assess_precheck([dev_low, dev_ok], [apk], Settings(),
                           free_space_fn=lambda d: 500)
    assert len(warn["warnings"]) == 3 and warn["blocks"] == []
    settings = Settings()
    settings.precheck_mode = "block"
    blocked = assess_precheck([dev_low, dev_ok], [apk], settings,
                              free_space_fn=lambda d: 500)
    assert len(blocked["blocks"]) == 3 and blocked["warnings"] == []


# ---------------------------------------------------------------------------
# S3：APK 解析缓存预热 + 失效
# ---------------------------------------------------------------------------
def test_s3_prewarm_and_invalidation(tmp_path):
    cache = ApkCache(cache_file=tmp_path / "apk_cache.json")
    p1 = tmp_path / "a.apk"
    p2 = tmp_path / "b.apk"
    p1.write_bytes(b"aaa")
    p2.write_bytes(b"bbb")
    calls = {"n": 0}

    def fake_parser(path):
        calls["n"] += 1
        return ApkInfo(path=str(path), file_name=Path(path).name,
                       file_size=Path(path).stat().st_size,
                       package_name="com.example.pre",
                       parse_status=ParseStatus.OK)

    assert cache.prewarm([p1, p2], parser=fake_parser) == 2
    assert calls["n"] == 2
    assert cache.get(p1) is not None
    assert cache.get(p1).package_name == "com.example.pre"
    # 已命中不再解析。
    assert cache.prewarm([p1, p2], parser=fake_parser) == 0
    assert calls["n"] == 2
    # 文件改了（大小/mtime 变）→ 缓存失效，自动重解析。
    p1.write_bytes(b"aaaaaaa")
    assert cache.get(p1) is None
    assert cache.prewarm([p1], parser=fake_parser) == 1
    assert cache.get(p1) is not None
    # 后台预热同样生效（失败静默：不存在的文件不抛错）。
    t = cache.prewarm_async([p2, tmp_path / "gone.apk"],
                            parser=fake_parser)
    t.join(timeout=5)
    assert cache.get(p2) is not None


# ---------------------------------------------------------------------------
# S4：设备上下线历史
# ---------------------------------------------------------------------------
def test_s4_device_history_unstable(tmp_path):
    store = tmp_path / "device_events.json"
    assert record_event(store, "D1", "online") is True
    assert record_event(store, "D1", "bogus") is False
    assert record_event(store, "", "online") is False
    # 10 次里掉线 3 次 → 不算不稳定；再掉 1 次（4 次）→ 不稳定。
    for _ in range(3):
        record_event(store, "D1", "offline")
        record_event(store, "D1", "online")
    assert is_unstable(store, "D1") is False
    record_event(store, "D1", "offline")
    record_event(store, "D1", "online")
    record_event(store, "D1", "offline")
    record_event(store, "D1", "offline")
    assert is_unstable(store, "D1") is True
    recent = recent_events(store, "D1", limit=3)
    assert len(recent) == 3
    assert recent[-1]["event"] == "offline"
    assert all("at" in e and "device_id" in e for e in recent)
    # 损坏的存储文件隔离后按空处理。
    store.write_text("{bad", encoding="utf-8")
    assert recent_events(store, "D1") == []
    assert is_unstable(store, "D1") is False


# ---------------------------------------------------------------------------
# S5：扫描结果钉住已知设备
# ---------------------------------------------------------------------------
def test_s5_pin_known_and_ip_change():
    known = [{"host": "192.168.1.101", "port": 2121,
              "matched_device_id": "emulator-5554", "banner": "220 FTP"}]
    current = [
        {"host": "192.168.1.200", "port": 2121, "banner": "220 FTP"},
        {"host": "192.168.1.107", "port": 2121,
         "matched_device_id": "emulator-5554", "banner": "220 FTP"},
    ]
    pinned = pin_known_devices(current, known)
    assert pinned[0]["host"] == "192.168.1.107"  # 已知设备置顶
    assert pinned[0]["known"] is True
    assert pinned[0]["ip_changed"] == {"from": "192.168.1.101",
                                       "to": "192.168.1.107"}
    assert pinned[1]["known"] is False
    changes = detect_ip_changes(known, current)
    assert changes == {"emulator-5554": {"from": "192.168.1.101",
                                         "to": "192.168.1.107"}}


# ---------------------------------------------------------------------------
# S6：分包失败明确下一步
# ---------------------------------------------------------------------------
def test_s6_missing_bundletool_message_has_concrete_dir():
    msg = missing_bundletool_message("app.apks")
    assert "github.com/google/bundletool/releases" in msg
    msg2 = missing_bundletool_message(
        "app.apks", adb_path="/opt/platform-tools/adb")
    assert "/opt/platform-tools" in msg2
    assert "bundletool.jar" in msg2


def _make_apks_no_base(tmp_path: Path, name: str = "app.apks") -> Path:
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("config.arm64.apk", b"fake-split-1")
        zf.writestr("config.en.apk", b"fake-split-2")
    return p


def test_s6_apks_without_base_blocked_before_install(tmp_path):
    apks_path = _make_apks_no_base(tmp_path)
    apk = _apk(str(apks_path), package_name="com.example.min",
               is_split=True, split_kind="apks")
    task = build_tasks([_dev("D1")], [apk])[0]
    engine = InstallEngine("adb", InstallOptions())
    ok, message, _raw = engine._execute_split(task, None)
    assert ok is False
    assert "缺 base APK" in message
    # 容器损坏同样装前拦住。
    bad = tmp_path / "bad.apks"
    bad.write_bytes(b"not a zip at all")
    apk2 = _apk(str(bad), package_name="com.example.min",
                is_split=True, split_kind="apks")
    task2 = build_tasks([_dev("D1")], [apk2])[0]
    ok2, message2, _ = engine._execute_split(task2, None)
    assert ok2 is False
    assert "损坏" in message2


# ---------------------------------------------------------------------------
# S10：APK 详情 SHA-256 与渠道推断
# ---------------------------------------------------------------------------
def test_s10_sha256_and_channel(tmp_path):
    import hashlib
    apk_path = _make_minimal_apk(tmp_path, "test_官网_v1.apk")
    apk = parse_apk(apk_path)
    assert apk.sha256 == hashlib.sha256(apk_path.read_bytes()).hexdigest()
    assert apk.channel == "官网"
    assert infer_channel("weixin_官网.apk") == "官网"
    assert infer_channel("coolapk_app.apk") == "酷安"
    assert infer_channel("xiaomi_store.apk") == "小米应用商店"
    assert infer_channel("plain_app_v1.0.apk") == "未知渠道"
    rows = dict(detail_rows(apk))
    assert rows["文件 SHA-256"] == apk.sha256
    assert rows["渠道"] == "官网"


# ---------------------------------------------------------------------------
# S11：缓存健壮性
# ---------------------------------------------------------------------------
def test_s11_cache_corrupt_flag_and_nondict_entry(tmp_path):
    cache_file = tmp_path / "apk_cache.json"
    cache_file.write_text("{bad json", encoding="utf-8")
    cache = ApkCache(cache_file=cache_file)
    assert cache.corrupted is True
    assert cache.corruption_message == "缓存损坏，已重建"
    assert cache.get(tmp_path / "x.apk") is None
    # 损坏文件被隔离（.corrupt.时间戳），原地不再是坏文件。
    assert not cache_file.exists() or cache_file.read_text(
        encoding="utf-8") != "{bad json"
    # 条目不是对象时 get() 返 None 不抛错。
    p = tmp_path / "a.apk"
    p.write_bytes(b"aaa")
    key, _meta = ApkCache._key(p)
    cache_file.write_text(json.dumps({key: "not-a-dict"}),
                          encoding="utf-8")
    cache2 = ApkCache(cache_file=cache_file)
    assert cache2.corrupted is False
    assert cache2.get(p) is None


def test_s11_cache_atexit_flush_and_timer_cleared(tmp_path):
    cache_file = tmp_path / "apk_cache.json"
    cache = ApkCache(cache_file=cache_file)
    apk = ApkInfo(path=str(tmp_path / "a.apk"), file_name="a.apk",
                  file_size=3, package_name="com.example.a",
                  parse_status=ParseStatus.OK)
    (tmp_path / "a.apk").write_bytes(b"aaa")
    cache.put(apk)
    cache.put(apk)  # 2 秒内第二次 put 可能走防抖 timer
    cache.flush()
    assert cache._save_timer is None  # 刷盘后 timer 引用清零
    assert cache_file.exists()
    # atexit 钩子：脏了才写，不脏是空操作，不抛错。
    cache._atexit_flush()
    cache2 = ApkCache(cache_file=cache_file)
    assert cache2.get(tmp_path / "a.apk") is not None
