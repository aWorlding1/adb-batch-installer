# -*- coding: utf-8 -*-
"""v4 M3：Qt/Tk 预设与历史统一存储。

覆盖：
  ① Tk 侧写入的预设/历史能被核心 PresetStore/HistoryStore（以及 Qt 适配器）
     读到，反之亦然；
  ② 旧 tk_state.json 数据迁移后不丢失且去重正确（同名预设以核心为准，
     历史按 (started_at, ended_at, mode) 去重）；
  ③ 迁移幂等；
  ④ 损坏文件隔离行为与核心一致（只走核心的隔离逻辑，Tk 侧不另写一套）。
只测桥接层（adbinstall.tk_app.core_bridge），不实例化 Tk 界面。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from adbinstall.core.history import HistoryStore, build_run_record
from adbinstall.core.presets import Preset, PresetStore
from adbinstall.models import (
    ApkInfo,
    DeviceInfo,
    InstallMode,
    InstallStatus,
    InstallTask,
    RunSummary,
)
from adbinstall.tk_app import core_bridge as bridge


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
@pytest.fixture()
def sdir(tmp_path: Path) -> Path:
    """一个“设置目录”：settings.json 旁边就是 presets/history/tk_state。"""
    return tmp_path


@pytest.fixture()
def settings_path(sdir: Path) -> Path:
    return sdir / "settings.json"


def _devices():
    return [DeviceInfo(id="emulator-5554", model="Pixel 8", remark="柜台1号",
                       is_selected=True),
            DeviceInfo(id="192.168.1.10:5555", wifi_ip="192.168.1.10",
                       remark="柜台2号", is_selected=True)]


def _apks():
    return [ApkInfo(path="/tmp/app1.apk", file_name="app1.apk",
                    package_name="com.example.app1", version_code=42,
                    version_name="1.2", is_selected=True),
            ApkInfo(path="/tmp/app2.apk", file_name="app2.apk",
                    package_name="com.example.app2", version_code=7,
                    version_name="0.7", is_selected=True)]


def _write_legacy_tk_state(sdir: Path, presets=None, history=None,
                           extra=None) -> Path:
    data = dict(extra or {})
    if presets is not None:
        data["presets"] = presets
    if history is not None:
        data["history"] = history
    path = sdir / "tk_state.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def _legacy_preset(device_ids=("emulator-5554",), apk_keys=("com.example.app1|42|/tmp/app1.apk",),
                   mode="ADB", options=None):
    return {"mode": mode, "device_ids": list(device_ids),
            "apk_keys": list(apk_keys),
            "options": options or {"replace": True, "grant": True,
                                   "downgrade": False, "test_only": False,
                                   "launch_after": False}}


def _legacy_history(ended_at, duration=60.0, mode="ADB", success=2, failed=0,
                    device_ids=("emulator-5554",),
                    apk_keys=("com.example.app1|42|/tmp/app1.apk",)):
    return {"ended_at": ended_at, "mode": mode,
            "devices": ["柜台1号"], "apks": ["app1 1.2"],
            "success": success, "pushed": 0, "failed": failed, "skipped": 0,
            "duration": duration, "device_ids": list(device_ids),
            "apk_keys": list(apk_keys)}


# ---------------------------------------------------------------------------
# ① Tk 写入 ↔ 核心读到（反之亦然）；Qt 适配器同文件
# ---------------------------------------------------------------------------
def test_tk_preset_visible_to_core_store(settings_path, sdir):
    bridge.save_preset_from_selection(
        "门店标配", _devices(), _apks(),
        {"replace": True, "grant": True}, "adb", settings_path)
    store = PresetStore(sdir / "presets.json")
    assert "门店标配" in store.list_names()
    p = store.get("门店标配")
    assert p is not None
    assert [d.device_id for d in p.devices] == ["emulator-5554", "192.168.1.10:5555"]
    assert [a.package_name for a in p.apks] == ["com.example.app1", "com.example.app2"]
    assert p.apks[0].version_code == 42
    assert p.options["replace"] is True


def test_core_preset_visible_to_tk_bridge(settings_path, sdir):
    PresetStore(sdir / "presets.json").put(
        Preset(name="核心预设",
               devices=[], apks=[], options={"replace": False}, mode="ftp"))
    assert bridge.load_preset("核心预设", settings_path)["options"]["replace"] is False
    assert "核心预设" in bridge.list_preset_names(settings_path)
    assert bridge.delete_preset("核心预设", settings_path) is True
    assert PresetStore(sdir / "presets.json").get("核心预设") is None


def test_tk_preset_visible_to_qt_adapter(settings_path, sdir, monkeypatch):
    from adbinstall.qt_app import core_adapter as qt

    monkeypatch.setattr(qt, "PRESETS_PATH", sdir / "presets.json")
    monkeypatch.setattr(qt, "HISTORY_PATH", sdir / "history.json")
    bridge.save_preset_from_selection(
        "跨界面", _devices(), _apks(), {"replace": True}, "adb", settings_path)
    names = [p["name"] for p in qt.list_presets()]
    assert "跨界面" in names
    assert qt.load_preset("跨界面")["apks"][0]["package_name"] == "com.example.app1"
    # 反向：Qt 存的预设，Tk 能看到、能 resolve。
    qt.save_preset({"name": "Qt存的", "mode": "adb",
                    "devices": [{"device_id": "emulator-5554", "wifi_ip": "",
                                 "remark": "柜台1号"}],
                    "apks": [{"package_name": "com.example.app1",
                              "version_code": 42, "version_name": "1.2",
                              "path": "/tmp/app1.apk"}],
                    "options": {}})
    assert "Qt存的" in bridge.list_preset_names(settings_path)
    res = bridge.resolve_preset(bridge.load_preset("Qt存的", settings_path),
                                _devices(), _apks(), settings_path)
    assert [d.id for d in res["devices"]] == ["emulator-5554"]
    assert [a.package_name for a in res["apks"]] == ["com.example.app1"]
    assert res["missing_devices"] == [] and res["missing_apks"] == []


def test_tk_history_visible_to_core_store(settings_path, sdir):
    now = time.time()
    record = {"started_at": now - 60, "ended_at": now, "duration": 60.0,
              "mode": "adb", "preset": "", "total": 2, "success": 2,
              "pushed": 0, "failed": 0, "skipped": 0, "verified": 0,
              "mismatch": 0, "unverified": 0, "cancelled": False,
              "by_mode": {}, "tasks": []}
    bridge.record_history_run(record, settings_path)
    runs = HistoryStore(sdir / "history.json").list_runs()
    assert len(runs) == 1 and runs[0]["success"] == 2
    # 反向：核心记的，Tk 能读到；核心删的，Tk 也看不到。
    # （第二条记录的 ended_at 不同，删除按 (started_at, ended_at, mode)
    # 匹配才不会误删它。）
    HistoryStore(sdir / "history.json").record_run(
        dict(record, success=1, started_at=now - 30, ended_at=now + 1))
    assert len(bridge.list_history(100, settings_path)) == 2
    assert bridge.delete_history_entry(runs[0], settings_path) is True
    assert len(HistoryStore(sdir / "history.json").list_runs()) == 1


def test_tk_history_build_run_record_roundtrip(settings_path, sdir):
    """Tk 用核心 build_run_record 记的完整记录，核心能原样读回。"""
    now = time.time()
    tasks = [InstallTask(id="t1", device=_devices()[0], apk=_apks()[0],
                         mode=InstallMode.ADB, status=InstallStatus.SUCCESS,
                         started_at=now - 12.5, ended_at=now)]
    summary = RunSummary(mode=InstallMode.ADB, total=1, success=1,
                         started_at=time.time() - 12.5, ended_at=time.time())
    record = bridge.build_run_record(summary, tasks)
    record["mode"] = "adb"
    bridge.record_history_run(record, settings_path)
    runs = HistoryStore(sdir / "history.json").list_runs()
    assert len(runs) == 1
    assert runs[0]["tasks"][0]["package"] == "com.example.app1"
    assert runs[0]["tasks"][0]["device_id"] == "emulator-5554"


def test_qt_adapter_history_visible_to_tk_bridge(settings_path, sdir, monkeypatch):
    from adbinstall.qt_app import core_adapter as qt

    monkeypatch.setattr(qt, "PRESETS_PATH", sdir / "presets.json")
    monkeypatch.setattr(qt, "HISTORY_PATH", sdir / "history.json")
    qt.record_history({"started_at": time.time() - 30, "ended_at": time.time(),
                       "duration": 30.0, "mode": "adb", "preset": "",
                       "total": 1, "success": 1, "pushed": 0, "failed": 0,
                       "skipped": 0, "verified": 0, "mismatch": 0,
                       "unverified": 0, "cancelled": False, "by_mode": {},
                       "tasks": []})
    runs = bridge.list_history(100, settings_path)
    assert len(runs) == 1 and runs[0]["success"] == 1


# ---------------------------------------------------------------------------
# ② 迁移：不丢失 + 去重正确
# ---------------------------------------------------------------------------
def test_migrate_legacy_state_no_loss_and_core_wins(settings_path, sdir):
    now = time.time()
    # 核心里已有一个同名预设（内容不同）——迁移时以核心为准。
    PresetStore(sdir / "presets.json").put(
        Preset(name="门店标配", devices=[], apks=[],
               options={"replace": False}, mode="ftp"))
    _write_legacy_tk_state(
        sdir,
        presets={"门店标配": _legacy_preset(),
                 "旧预设": _legacy_preset(device_ids=("192.168.1.10:5555",),
                                        apk_keys=("com.example.app2|7|/tmp/app2.apk",),
                                        mode="FTP")},
        history=[_legacy_history(now, duration=60.0)])
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_presets"] == 1
    assert summary["skipped_presets"] == ["门店标配"]
    assert summary["migrated_history"] == 1
    assert summary["renamed_to"] is not None
    # 同名预设：核心的原样保留（options.replace 仍为 False）。
    assert PresetStore(sdir / "presets.json").get("门店标配").options["replace"] is False
    # 新预设完整迁入。
    p = PresetStore(sdir / "presets.json").get("旧预设")
    assert p is not None
    assert [d.device_id for d in p.devices] == ["192.168.1.10:5555"]
    assert p.apks[0].package_name == "com.example.app2"
    assert p.apks[0].version_code == 7
    assert p.options["test_only"] is False
    # 历史完整迁入：计数、起止时间、重跑用字段都在。
    runs = HistoryStore(sdir / "history.json").list_runs()
    assert len(runs) == 1
    assert runs[0]["success"] == 2 and runs[0]["total"] == 2
    assert runs[0]["ended_at"] == pytest.approx(now)
    assert runs[0]["started_at"] == pytest.approx(now - 60.0)
    assert runs[0]["device_ids"] == ["emulator-5554"]
    assert runs[0]["apk_keys"] == ["com.example.app1|42|/tmp/app1.apk"]
    # 旧文件已改名 .bak，内容还在（不删除）。
    assert not (sdir / "tk_state.json").exists()
    bak = Path(summary["renamed_to"])
    assert bak.exists() and bak.name == "tk_state.json.bak"
    assert json.loads(bak.read_text(encoding="utf-8"))["presets"]["旧预设"]["mode"] == "FTP"


def test_migrate_history_dedup(settings_path, sdir):
    now = time.time()
    existing = {"started_at": now - 60, "ended_at": now, "duration": 60.0,
                "mode": "ADB", "preset": "", "total": 2, "success": 2,
                "pushed": 0, "failed": 0, "skipped": 0, "verified": 0,
                "mismatch": 0, "unverified": 0, "cancelled": False,
                "by_mode": {}, "tasks": []}
    HistoryStore(sdir / "history.json").record_run(dict(existing))
    _write_legacy_tk_state(
        sdir, history=[_legacy_history(now, duration=60.0),   # 与核心重复
                       _legacy_history(now - 3600, duration=30.0, success=1)])
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_history"] == 1
    assert summary["skipped_history"] == 1
    assert len(HistoryStore(sdir / "history.json").list_runs()) == 2


def test_migrate_skips_unparseable_record(settings_path, sdir):
    now = time.time()
    _write_legacy_tk_state(
        sdir,
        presets={"好预设": _legacy_preset()},
        history=[{"ended_at": "不是时间", "mode": "ADB", "success": 1},
                 _legacy_history(now, duration=10.0)])
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_presets"] == 1
    assert summary["migrated_history"] == 1
    assert summary["skipped_history"] == 1
    assert len(HistoryStore(sdir / "history.json").list_runs()) == 1


# ---------------------------------------------------------------------------
# ③ 迁移幂等
# ---------------------------------------------------------------------------
def test_migrate_idempotent(settings_path, sdir):
    now = time.time()
    _write_legacy_tk_state(
        sdir,
        presets={"旧预设": _legacy_preset()},
        history=[_legacy_history(now, duration=60.0)])
    first = bridge.migrate_legacy_tk_state(settings_path)
    assert first["migrated_presets"] == 1 and first["migrated_history"] == 1
    # 第二次：源文件已改名，无旧数据可迁。
    second = bridge.migrate_legacy_tk_state(settings_path)
    assert second == {"migrated_presets": 0, "skipped_presets": [],
                      "migrated_history": 0, "skipped_history": 0,
                      "renamed_to": None}
    assert len(PresetStore(sdir / "presets.json").list_names()) == 1
    assert len(HistoryStore(sdir / "history.json").list_runs()) == 1
    # 即使把 .bak 内容恢复成 tk_state.json 再迁一次，去重规则也阻止重复导入。
    bak = Path(first["renamed_to"])
    (sdir / "tk_state.json").write_text(bak.read_text(encoding="utf-8"),
                                        encoding="utf-8")
    third = bridge.migrate_legacy_tk_state(settings_path)
    assert third["migrated_presets"] == 0 and third["migrated_history"] == 0
    assert third["skipped_presets"] == ["旧预设"]
    assert third["skipped_history"] == 1
    assert len(PresetStore(sdir / "presets.json").list_names()) == 1
    assert len(HistoryStore(sdir / "history.json").list_runs()) == 1


def test_migrate_only_flag_file_untouched(settings_path, sdir):
    """只有 Tk 专属状态（如 dont_show_ftp_warning）时不迁移、不改名。"""
    _write_legacy_tk_state(sdir, extra={"dont_show_ftp_warning": True})
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["renamed_to"] is None
    assert (sdir / "tk_state.json").exists()
    assert bridge.load_tk_state(settings_path)["dont_show_ftp_warning"] is True


def test_migrate_corrupt_tk_state_kept(settings_path, sdir):
    (sdir / "tk_state.json").write_text("{不是 json", encoding="utf-8")
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_presets"] == 0 and summary["migrated_history"] == 0
    assert summary["renamed_to"] is None
    assert (sdir / "tk_state.json").exists()  # 损坏的旧文件保留，不删不改名
    assert not (sdir / "presets.json").exists()
    assert not (sdir / "history.json").exists()


# ---------------------------------------------------------------------------
# ④ 损坏隔离与核心一致（Tk 只走核心的隔离逻辑，不另写一套）
# ---------------------------------------------------------------------------
def test_corrupt_presets_isolated_like_core(settings_path, sdir):
    (sdir / "presets.json").write_text("{损坏", encoding="utf-8")
    # 核心直读：隔离 + 恢复空。
    core_store = PresetStore(sdir / "presets.json")
    assert core_store.list_names() == []
    corrupt = list(sdir.glob("presets.corrupt.*.json"))
    assert len(corrupt) == 1 and not (sdir / "presets.json").exists()
    # Tk 侧再读同一份损坏文件：行为完全一致（同样隔离、同样恢复空）。
    # 注：核心隔离文件名的时间戳只到秒，同一秒内两次损坏会落到同一个
    # *.corrupt.*.json（后一次覆盖前一次）——这是核心既有行为，两边一致。
    (sdir / "presets.json").write_text("[1, 2", encoding="utf-8")
    assert bridge.list_preset_names(settings_path) == []
    corrupt = list(sdir.glob("presets.corrupt.*.json"))
    assert len(corrupt) >= 1 and not (sdir / "presets.json").exists()
    assert corrupt[0].read_text(encoding="utf-8") == "[1, 2"
    # 隔离后仍可正常写入。
    bridge.save_preset({"name": "灾后", "devices": [], "apks": [],
                        "options": {}, "mode": "mixed"}, settings_path)
    assert PresetStore(sdir / "presets.json").get("灾后") is not None


def test_corrupt_history_isolated_like_core(settings_path, sdir):
    (sdir / "history.json").write_text("不是 json", encoding="utf-8")
    assert HistoryStore(sdir / "history.json").list_runs() == []
    assert len(list(sdir.glob("history.corrupt.*.json"))) == 1
    (sdir / "history.json").write_text('{"顶层": "不是数组"}', encoding="utf-8")
    assert bridge.list_history(100, settings_path) == []
    corrupt = list(sdir.glob("history.corrupt.*.json"))
    assert len(corrupt) >= 1 and not (sdir / "history.json").exists()
    assert corrupt[0].read_text(encoding="utf-8") == '{"顶层": "不是数组"}'


# ---------------------------------------------------------------------------
# 静态守卫：Tk 主窗口不再从 tk_state 读预设/历史
# ---------------------------------------------------------------------------
def test_main_window_no_tk_state_presets_history():
    # 静态守卫：Tk 主窗口不再从 tk_state 读预设/历史（只走 bridge 的
    # list_preset_names / list_history）。v6 新 P1-2 的导入预览读的是
    # bundle 文件的 preview dict（preview.get("presets")），不是 tk_state，
    # 所以守卫只拦非 preview 的 presets/history 读取。
    text = (Path(__file__).resolve().parent.parent
            / "adbinstall" / "tk_app" / "main_window.py").read_text(encoding="utf-8")
    for pat in ('get("presets"', 'get("history"', '["presets"]',
                '["history"]'):
        for line in text.splitlines():
            if pat in line:
                assert "preview" in line, (
                    f"疑似从 tk_state 读预设/历史：{line.strip()}")
    assert "bridge.list_preset_names" in text
    assert "bridge.list_history" in text
    assert "migrate_legacy_tk_state" in text
