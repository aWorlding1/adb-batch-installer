# -*- coding: utf-8 -*-
"""v4 核心缺口（M6/M9/M10 + 顺手修）回归测试。

覆盖：
  ① M6 HTML 导出：单文件无外部依赖、20 台×5 包报告含缺包行、失败标红/失败原因；
  ② M6 聚合口径：summarize_by_device 与 results_view.summary_rows 同口径；
  ③ M9 track-devices：插拔事件、去抖、掉线（新一批快照不再含该设备）、
     进程退出后重建恢复、adb 找不到时明确报错；
  ④ M10 系统主题检测：读不到不崩、跟随模式回落 light、手动模式直返；
  ⑤ split 计数 merged 透传（含 finished 事件字典）；
  ⑥ CLI 历史预设名透传；
  ⑦ 损坏隔离文件名同一秒两次不覆盖（presets/history，毫秒戳）；
  ⑧ S8 设备信息扩展：电量+剩余空间+版本+上次在线时间，单台超时 5 秒；
  ⑨ config 新增项默认值与 clamp。
全部用 fake/mock，不依赖真机、真 adb、真 Qt 调色板。
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import pytest

from adbinstall.adb.parser import parse_battery_level
from adbinstall.config import Settings, SettingsStore
from adbinstall.core.batch_engine import BatchEngine
from adbinstall.core.device_manager import DeviceManager
from adbinstall.core.device_watcher import DeviceWatcher, parse_track_line
from adbinstall.core.export import export_html, summarize_by_device
from adbinstall.core.history import HistoryStore
from adbinstall.core.presets import PresetStore
from adbinstall.core.system_theme import detect_system_theme, effective_theme
from adbinstall.models import (
    ApkInfo, DeviceInfo, DeviceStatus, InstallMode, InstallStatus, RunSummary,
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _dev(id_: str, remark: str = "") -> DeviceInfo:
    return DeviceInfo(id=id_, model="Pixel 8", remark=remark,
                      status=DeviceStatus.ONLINE, is_online=True,
                      is_selected=True)


def _apk(name: str, package: str = "com.example.app") -> ApkInfo:
    return ApkInfo(path=f"/x/{name}", file_name=name, package_name=package,
                   version_name="1.0", version_code=1)


def _task(dev: DeviceInfo, apk: ApkInfo, status: InstallStatus,
          message: str = "", mode: InstallMode = InstallMode.ADB):
    from adbinstall.models import InstallTask
    return InstallTask(id=f"{dev.id}|{apk.path}|{mode.value}", device=dev,
                       apk=apk, mode=mode, status=status, message=message)


def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# M6：HTML 导出
# ---------------------------------------------------------------------------
def test_m6_html_is_single_file_without_external_deps(tmp_path):
    tasks = [
        _task(_dev("emulator-5554", "柜台1"), _apk("a.apk"), InstallStatus.SUCCESS),
        _task(_dev("emulator-5554", "柜台1"), _apk("b.apk"),
              InstallStatus.FAILED, "Failure [INSTALL_FAILED_ALREADY_EXISTS]"),
        _task(_dev("R5C1", "柜台2"), _apk("a.apk"), InstallStatus.PUSHED),
    ]
    out = export_html(tasks, tmp_path / "report.html")
    text = out.read_text(encoding="utf-8")
    assert out.exists()
    # 无外部依赖：没有外链、没有 script/link/src 引用
    assert "<link" not in text.lower()
    assert "<script" not in text.lower()
    assert "src=" not in text.lower()
    assert "http://" not in text and "https://" not in text
    # 内联样式在场
    assert "<style>" in text
    # 失败行标红、失败原因在场
    assert 'class="failed"' in text
    assert "INSTALL_FAILED_ALREADY_EXISTS" in text
    assert "柜台1" in text and "柜台2" in text


def test_m6_html_20_devices_5_packages_missing_rows(tmp_path):
    tasks = []
    for i in range(20):
        dev = _dev(f"dev-{i:02d}", f"手机{i:02d}")
        # 每台 5 个包：3 成功、1 失败、1 跳过 -> 缺 2 个
        for j in range(3):
            tasks.append(_task(dev, _apk(f"app{j}.apk", f"com.example.app{j}"),
                               InstallStatus.SUCCESS))
        tasks.append(_task(dev, _apk("app3.apk", "com.example.app3"),
                           InstallStatus.FAILED, "Failure [INSTALL_FAILED_NO_MATCHING_ABIS]"))
        tasks.append(_task(dev, _apk("app4.apk", "com.example.app4"),
                           InstallStatus.SKIPPED, "已是最新，跳过"))
    out = export_html(tasks, tmp_path / "report20.html")
    text = out.read_text(encoding="utf-8")
    rows = summarize_by_device(tasks)
    assert len(rows) == 20
    for row in rows:
        assert row["total"] == 5 and row["success"] == 3 and row["failed"] == 1
        assert len(row["missing"]) == 2  # 失败 + 跳过都进缺包
        assert "app3.apk" in row["missing"] and "app4.apk" in row["missing"]
    assert text.count('class="failed"') == 20
    assert "app3.apk" in text and "INSTALL_FAILED_NO_MATCHING_ABIS" in text
    assert "共 100 个任务" in text


def test_m6_html_escapes_device_and_apk_names(tmp_path):
    dev = _dev("evil-1", "<script>alert(1)</script>")
    tasks = [_task(dev, _apk("a<b>.apk"), InstallStatus.FAILED, "<b>oops</b>")]
    out = export_html(tasks, tmp_path / "evil.html")
    text = out.read_text(encoding="utf-8")
    assert "<script>alert" not in text
    assert "&lt;script&gt;" in text
    assert "&lt;b&gt;oops&lt;/b&gt;" in text


def test_m6_summary_rows_unverified_counts_as_failed():
    """v5 P1-7：聚合口径与 results_view.summary_rows 一致：UNVERIFIED 计入
    失败并进缺包，同时单列 unverified；SKIPPED 进缺包；失败设备排前面。"""
    dev_ok = _dev("ok-1", "好的")
    dev_bad = _dev("bad-1", "坏的")
    tasks = [
        _task(dev_ok, _apk("a.apk"), InstallStatus.SUCCESS),
        _task(dev_ok, _apk("b.apk"), InstallStatus.UNVERIFIED, "SIZE 不可用"),
        _task(dev_bad, _apk("a.apk"), InstallStatus.FAILED, "失败"),
        _task(dev_bad, _apk("b.apk"), InstallStatus.SKIPPED, "跳过"),
    ]
    rows = summarize_by_device(tasks)
    assert rows[0]["device_id"] == "bad-1"  # 失败设备排前
    assert rows[1]["device_id"] == "ok-1"
    ok_row = rows[1]
    assert ok_row["total"] == 2 and ok_row["success"] == 1
    assert ok_row["failed"] == 1 and ok_row["unverified"] == 1
    assert ok_row["missing"] == ["b.apk"]


def test_m6_html_empty_tasks(tmp_path):
    out = export_html([], tmp_path / "empty.html")
    assert "没有任务" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# M9：track-devices 监听（mock adb 进程输出，不依赖真机）
# ---------------------------------------------------------------------------
class _FakeStdout:
    """读完脚本行后返回空行（忽略），绝不返回 EOF，避免误触发重建。"""

    def __init__(self, lines: list[str], delay: float = 0.02):
        self._lines = list(lines)
        self._delay = delay

    def readline(self) -> str:
        if self._lines:
            time.sleep(self._delay)
            return self._lines.pop(0)
        time.sleep(0.02)
        return "\n"


class _FakeProc:
    def __init__(self, lines, delay: float = 0.02):
        self.stdout = _FakeStdout(lines, delay)
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


class _EofProc:
    """首行即 EOF：模拟 adb server 重启导致监听进程退出。"""

    def __init__(self):
        self.stdout = _EofStdout()
        self.terminated = False

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0


class _EofStdout:
    def readline(self):
        return ""


def test_m9_parse_track_line():
    assert parse_track_line("emulator-5554\tdevice") == ("emulator-5554", "device")
    assert parse_track_line("R5C1 offline") == ("R5C1", "offline")
    assert parse_track_line("X unauthorized") == ("X", "unauthorized")
    assert parse_track_line("X something-else") == ("X", "unknown")
    assert parse_track_line("") is None
    assert parse_track_line("List of devices attached") is None
    assert parse_track_line("only-one-token") is None


def test_m9_plug_event_debounced_into_one_emit():
    events: list[dict] = []
    watcher = DeviceWatcher(
        "adb", on_change=events.append, debounce_seconds=0.2,
        process_factory=lambda _p: _FakeProc(
            ["emulator-5554\tdevice\n", "R5C1\tdevice\n"]))
    watcher.start()
    try:
        assert _wait_until(lambda: len(events) >= 1, timeout=3.0)
        time.sleep(0.4)  # 去抖窗口后再确认没有第二次 emit
        assert len(events) == 1  # 两行连续变化只发一次
        assert events[0] == {"emulator-5554": "device", "R5C1": "device"}
    finally:
        watcher.stop()


def test_m9_unplug_removes_device_from_snapshot():
    lines_q: list[str] = ["A1\tdevice\n", "B2\tdevice\n"]
    events: list[dict] = []
    holder: dict = {}

    def factory(_p):
        proc = _FakeProc([])
        holder["proc"] = proc
        return proc

    watcher = DeviceWatcher("adb", on_change=events.append,
                            debounce_seconds=0.2, process_factory=factory)
    watcher.start()
    try:
        # 第一批：两台上线（直接调内部 _on_line 模拟 adb 连续输出，
        # 避免 fake 进程时序抖动；进程本身只负责保活）
        watcher._on_line("A1", "device")
        watcher._on_line("B2", "device")
        assert _wait_until(lambda: len(events) >= 1 and len(events[0]) == 2,
                           timeout=3.0)
        # 第二批（隔 > 去抖间隔）：只有 A1，B2 已拔线
        time.sleep(0.4)
        watcher._on_line("A1", "device")
        assert _wait_until(lambda: len(events) >= 2, timeout=3.0)
        assert events[-1] == {"A1": "device"}
        assert watcher.snapshot() == {"A1": "device"}
    finally:
        watcher.stop()


def test_m9_process_exit_restarts_and_recovers():
    events: list[dict] = []
    errors: list[str] = []
    calls = {"n": 0}

    def factory(_p):
        calls["n"] += 1
        if calls["n"] == 1:
            return _EofProc()  # 第一次立刻 EOF：模拟 adb server 重启
        return _FakeProc(["emulator-5554\tdevice\n"])

    watcher = DeviceWatcher("adb", on_change=events.append,
                            on_error=errors.append, debounce_seconds=0.2,
                            max_restarts=3, process_factory=factory)
    watcher.start()
    try:
        assert _wait_until(lambda: len(events) >= 1, timeout=5.0)
        assert events[0] == {"emulator-5554": "device"}
        assert watcher.restarts == 1
        assert errors == []  # 重建成功，不报错
    finally:
        watcher.stop()


def test_m9_adb_missing_reports_error_and_stops():
    errors: list[str] = []

    def factory(_p):
        raise FileNotFoundError("adb not found")

    watcher = DeviceWatcher("adb", on_error=errors.append,
                            debounce_seconds=0.1, process_factory=factory)
    watcher.start()
    assert _wait_until(lambda: len(errors) >= 1, timeout=3.0)
    assert "adb" in errors[0].lower() or "track-devices" in errors[0]
    watcher.stop()
    assert not watcher.is_running


def test_m9_stop_stops_thread():
    watcher = DeviceWatcher("adb", debounce_seconds=0.2,
                            process_factory=lambda _p: _FakeProc([]))
    watcher.start()
    assert _wait_until(lambda: watcher.is_running, timeout=3.0)
    watcher.stop()
    assert not watcher.is_running


# ---------------------------------------------------------------------------
# M10：系统主题检测
# ---------------------------------------------------------------------------
def test_m10_detect_returns_none_or_valid_without_crashing(monkeypatch):
    monkeypatch.delenv("GTK_THEME", raising=False)
    monkeypatch.delenv("QT_QPA_PLATFORMTHEME", raising=False)
    monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)
    result = detect_system_theme()
    assert result in (None, "light", "dark")


def test_m10_detect_reads_gtk_theme_env(monkeypatch):
    monkeypatch.setenv("GTK_THEME", "Adwaita-dark")
    assert detect_system_theme() == "dark"
    monkeypatch.setenv("GTK_THEME", "Adwaita-light")
    assert detect_system_theme() == "light"


def test_m10_effective_theme_follow_system_falls_back_light(monkeypatch):
    import adbinstall.core.system_theme as st
    monkeypatch.setattr(st, "detect_system_theme", lambda: None)
    assert effective_theme("follow_system") == "light"
    monkeypatch.setattr(st, "detect_system_theme", lambda: "dark")
    assert effective_theme("follow_system") == "dark"
    monkeypatch.setattr(st, "detect_system_theme", lambda: "light")
    assert effective_theme("follow_system") == "light"


def test_m10_effective_theme_manual_and_invalid():
    assert effective_theme("dark") == "dark"
    assert effective_theme("light") == "light"
    assert effective_theme("Dark") == "dark"  # 大小写容忍
    assert effective_theme("bogus") == "light"
    assert effective_theme("") == "light"


def test_m10_qt_theme_wrapper_does_not_crash_without_app():
    from adbinstall.qt_app.theme import detect_system_theme as qt_detect
    from adbinstall.qt_app.theme import effective_theme as qt_effective
    assert qt_detect() in (None, "light", "dark")
    assert qt_effective("follow_system") in ("light", "dark")
    assert qt_effective("dark") == "dark"


def test_m10_config_defaults_and_clamp():
    s = Settings()
    assert s.theme_mode == "light"  # 默认 light，保持 v3 行为
    assert s.track_devices_enabled is False  # M9 默认关闭
    bad = Settings(theme_mode="bogus")
    bad.clamp()
    assert bad.theme_mode == "light"
    follow = Settings(theme_mode="FOLLOW_SYSTEM")
    follow.clamp()
    assert follow.theme_mode == "follow_system"
    store = SettingsStore()
    assert store.settings.theme_mode == "light"


# ---------------------------------------------------------------------------
# split 计数 merged 透传 + CLI 历史预设名
# ---------------------------------------------------------------------------
class _FakeSubEngine:
    """只返回既定汇总的假子引擎（BatchEngine 合并层测试用）。"""

    def __init__(self, summary: RunSummary):
        self._summary = summary
        self.on_task = None
        self.on_log = None
        self.tasks = []

    def run(self, tasks):
        self.tasks = list(tasks)
        return self._summary

    def cancel(self):
        pass

    def pause(self):
        pass

    def resume(self):
        pass

    @property
    def is_paused(self):
        return False

    def retry_failed(self):
        return []


def _split_summaries():
    adb_sum = RunSummary(mode=InstallMode.ADB, total=3, success=2, failed=1,
                         split_success=2, split_failed=1,
                         started_at=100.0, ended_at=101.0)
    ftp_sum = RunSummary(mode=InstallMode.FTP, total=1, pushed=1,
                         started_at=100.0, ended_at=101.0)
    return adb_sum, ftp_sum


def test_split_counts_merge_into_merged_summary():
    # v6 G-10（新 P2-13）：合并只用任务终态重算，子引擎自报的 split 计数
    # 不再采信——两个普通 APK 任务成功，split 计数为 0；旧断言
    # split_success==2/split_failed==1/failed==1（无失败任务却计 1 次失败）
    # 正是被修掉的多计 bug。
    adb_sum, ftp_sum = _split_summaries()
    batch = BatchEngine(_FakeSubEngine(adb_sum), _FakeSubEngine(ftp_sum))
    tasks = [_task(_dev("USB1"), _apk("a.apk"), InstallStatus.SUCCESS),
             _task(_dev("USB1"), _apk("b.apk"), InstallStatus.SUCCESS,
                   mode=InstallMode.FTP)]
    merged = batch.run(tasks)
    assert merged.split_success == 0
    assert merged.split_failed == 0
    # 总数口径不变：分包已计入 success/failed，不重复加
    assert merged.success == 2 and merged.failed == 0 and merged.pushed == 0
    assert merged.total == 2


def test_split_counts_in_finished_engine_event():
    adb_sum, ftp_sum = _split_summaries()
    seen: list[dict] = []
    batch = BatchEngine(_FakeSubEngine(adb_sum), _FakeSubEngine(ftp_sum),
                        on_engine=lambda ev: seen.append(ev.summary))
    batch.run([_task(_dev("USB1"), _apk("a.apk"), InstallStatus.SUCCESS)])
    assert seen and seen[0]["split_success"] == 0
    assert seen[0]["split_failed"] == 0


def test_cli_history_keeps_preset_name(tmp_path):
    adb_sum, ftp_sum = _split_summaries()
    store = HistoryStore(path=tmp_path / "history.json")
    batch = BatchEngine(_FakeSubEngine(adb_sum), _FakeSubEngine(ftp_sum),
                        history_store=store)
    tasks = [_task(_dev("USB1"), _apk("a.apk"), InstallStatus.SUCCESS)]
    batch.run(tasks, preset_name="门店标配")
    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0]["preset"] == "门店标配"
    # 构造时传预设名、_record_history 单次覆盖也透传
    batch2 = BatchEngine(_FakeSubEngine(adb_sum), _FakeSubEngine(ftp_sum),
                         history_store=store, preset_name="默认预设")
    batch2.run(tasks)
    assert store.list_runs()[0]["preset"] == "默认预设"
    batch2._record_history(preset_name="临时覆盖")
    assert store.list_runs()[0]["preset"] == "临时覆盖"


# ---------------------------------------------------------------------------
# 损坏隔离文件名：同一秒两次不覆盖
# ---------------------------------------------------------------------------
def test_quarantine_filenames_do_not_collide_within_same_second(tmp_path):
    path = tmp_path / "presets.json"
    path.write_text("{ not json", encoding="utf-8")
    store = PresetStore(path=path)
    first = sorted(tmp_path.glob("presets.corrupt.*.json"))
    assert len(first) == 1
    path.write_text("{ still not json", encoding="utf-8")
    store.load()
    second = sorted(tmp_path.glob("presets.corrupt.*.json"))
    assert len(second) == 2
    assert len({p.name for p in second}) == 2
    assert re.match(r"presets\.corrupt\.\d{8}_\d{6}_\d{3}_[0-9a-f]{4}\.json",
                    second[-1].name)


def test_history_quarantine_filenames_do_not_collide(tmp_path):
    path = tmp_path / "history.json"
    path.write_text("[ broken", encoding="utf-8")
    store = HistoryStore(path=path)
    assert len(list(tmp_path.glob("history.corrupt.*.json"))) == 1
    path.write_text("[ broken again", encoding="utf-8")
    store.load()
    names = [p.name for p in tmp_path.glob("history.corrupt.*.json")]
    assert len(names) == 2 and len(set(names)) == 2


# ---------------------------------------------------------------------------
# S8：设备信息扩展
# ---------------------------------------------------------------------------
def test_parse_battery_level():
    sample = ("Current Battery Service state:\n"
              "  AC powered: false\n  level: 87\n  scale: 100\n")
    assert parse_battery_level(sample) == 87
    assert parse_battery_level("no level here") is None
    assert parse_battery_level("  level: 120\n") is None


class _FakeExtrasClient:
    def battery_level(self, device_id, cancel=None, timeout=5.0):
        return 87

    def free_space_bytes(self, device_id, cancel=None, timeout=10.0):
        return 123_456_789

    def get_prop(self, device_id, prop, cancel=None):
        return "14"


def test_s8_device_extras_parallel():
    dev = _dev("emulator-5554")
    dev.last_seen_at = 1_700_000_000.0
    mgr = DeviceManager(client=_FakeExtrasClient())
    out = mgr.get_device_extras(dev)
    assert out["battery_level"] == 87
    assert out["free_space_bytes"] == 123_456_789
    assert out["android_version"] == "14"
    assert out["last_seen_at"] == 1_700_000_000.0
    # 写回设备对象，供 UI 层直接读
    assert dev.battery_level == 87
    assert dev.free_space_bytes == 123_456_789
    assert dev.android_version == "14"


def test_s8_device_extras_uses_cached_android_version():
    dev = _dev("emulator-5554")
    dev.android_version = "13"

    class _Client(_FakeExtrasClient):
        def get_prop(self, device_id, prop, cancel=None):
            raise AssertionError("已有版本时不应再调 get_prop")

    mgr = DeviceManager(client=_Client())
    out = mgr.get_device_extras(dev)
    assert out["android_version"] == "13"


class _SlowSpaceClient(_FakeExtrasClient):
    def free_space_bytes(self, device_id, cancel=None, timeout=10.0):
        time.sleep(2.0)
        return 999


def test_s8_device_extras_single_device_timeout():
    dev = _dev("emulator-5554")
    mgr = DeviceManager(client=_SlowSpaceClient())
    started = time.monotonic()
    out = mgr.get_device_extras(dev, timeout_per_device=0.3)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0  # 单台超时 0.3 秒即返回，不等慢的那一路
    assert out["free_space_bytes"] is None
    assert out["battery_level"] == 87  # 快的那一路照常拿到
