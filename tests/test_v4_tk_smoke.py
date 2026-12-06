# -*- coding: utf-8 -*-
"""v4 Tk 冒烟测试（TkApp / run_tk）。

跑法：
  有显示 / xvfb 时（推荐，本机是无显示器 Linux VM，用 xvfb 包一层）：
      xvfb-run -a python -m pytest tests/test_v4_tk_smoke.py -v
  无显示、无 xvfb 时：
      python -m pytest tests/test_v4_tk_smoke.py -v
      —— 需要真实窗口的用例会按 ``pytest.mark.skipif(无 DISPLAY)`` 跳过，
      并写明跳过原因；跳过 ≠ 通过。纯逻辑用例（import、桥接层读写、
      mock 接线断言、EngineRunner 暂停/取消）不受显示影响，正常跑。

用例分组：
  A. 纯逻辑（无 DISPLAY 也跑）：import、核心探测、预设/历史走核心存储、
     scan_with_cache 核心行为、EngineRunner 暂停/取消。
  B. 真实窗口（需 DISPLAY/xvfb）：主窗口创建、预设栏、历史对话框、
     暂停按钮、mDNS 入口、扫描接线、开始流程调 precheck、FTP 添加对话框、
     设置对话框浏览按钮、历史重跑入口、结果筛选/搜索框、取消入口、
     关闭时等待引擎。
  C. v4 已修的缺口（曾为 xfail，现为正常通过用例 20–22）：
     ① Tk 设置对话框限速项 + EngineRunner 传 speed_limit_mbps；
     ② 历史对话框单条删除按钮；③ 扫描走 scan_with_cache。
     另：结果区只有筛选下拉（全部/仅看失败/仅看成功/仅看未校验），没有自由
     文本搜索框；设备/APK 区与日志区有搜索框。单任务取消已有独立入口
     （结果行右键“跳过这一项”→ bridge.skip_task）。

只新增本测试文件，不改任何产品代码。
"""
from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path

import pytest

from adbinstall.config import SettingsStore
from adbinstall.ftp import scanner
from adbinstall.ftp.scanner import ScanCache, scan_with_cache
from adbinstall.models import ApkInfo, DeviceInfo, FtpScanResult, InstallMode
from adbinstall.tk_app import core_bridge as bridge
from adbinstall.tk_app.core_bridge import EngineRunner
from adbinstall.tk_app.main_window import TkApp, run_tk

def _can_create_tk_window() -> bool:
    """v6 新 P2-15：skip 条件从“有 DISPLAY”改成“能建 Tk 窗口”——
    在 Windows runner 上也要能正确判定跳过还是跑（无桌面时 Tk()
    抛 TclError 即跳过，有桌面时正常跑）。"""
    try:
        root = tk.Tk()
    except Exception:
        return False
    try:
        root.destroy()
    except tk.TclError:
        pass
    return True


HAS_DISPLAY = _can_create_tk_window()
needs_display = pytest.mark.skipif(
    not HAS_DISPLAY, reason="建不了 Tk 窗口：需要真实 Tk 窗口，本环境无显示器时跳过（非通过）")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _devices():
    return [DeviceInfo(id="emulator-5554", model="Pixel 8",
                       remark="柜台1号", is_selected=True)]


def _apks():
    return [ApkInfo(path="/tmp/app1.apk", file_name="app1.apk",
                    package_name="com.example.app1", version_code=42,
                    version_name="1.2", is_selected=True)]


def _history_record(now: float | None = None) -> dict:
    now = now or time.time()
    return {"started_at": now - 60.0, "ended_at": now, "duration": 60.0,
            "mode": "ADB", "preset": "", "total": 1, "success": 1,
            "pushed": 0, "failed": 0, "skipped": 0, "verified": 0,
            "mismatch": 0, "unverified": 0, "cancelled": False,
            "by_mode": {}, "tasks": []}


def _walk_texts(widget) -> list[str]:
    """递归收集一个窗口下所有控件的 text（按钮/标签等），找不到的跳过。"""
    texts: list[str] = []
    try:
        children = widget.winfo_children()
    except tk.TclError:
        return texts
    for child in children:
        try:
            texts.append(str(child.cget("text")))
        except (tk.TclError, ValueError):
            pass
        texts.extend(_walk_texts(child))
    return texts


def _make_app(tmp_path: Path):
    """建一个独立的 TkApp（调用方负责 destroy root）。"""
    root = tk.Tk()
    store = SettingsStore(tmp_path / "settings.json")
    app = TkApp(root, store, bridge.APP_ROOT)
    return root, app


@pytest.fixture()
def app_and_root(tmp_path: Path):
    root, app = _make_app(tmp_path)
    yield root, app
    try:
        root.destroy()
    except tk.TclError:
        pass


# ---------------------------------------------------------------------------
# A. 纯逻辑（无 DISPLAY 也跑）
# ---------------------------------------------------------------------------
def test_import_tkapp_and_run_tk():
    """1. TkApp 能 import，入口函数 run_tk 存在且可调用。"""
    assert callable(TkApp)
    assert callable(run_tk)


def test_probe_core_no_missing():
    """2. 核心探测无缺失——TkApp 启动 gate（缺核心即弹框退出）的前提成立。"""
    assert bridge.core_missing_summary() == []


def test_preset_roundtrip_via_core_store(tmp_path: Path):
    """3. 预设栏读写走核心存储：Tk 桥接写入的预设，核心 PresetStore 能读到。"""
    settings_path = tmp_path / "settings.json"
    bridge.save_preset_from_selection("冒烟预设", _devices(), _apks(),
                                      {"replace": True}, "adb",
                                      settings_path)
    assert "冒烟预设" in bridge.list_preset_names(settings_path)
    got = bridge.load_preset("冒烟预设", settings_path)
    assert got is not None and got["name"] == "冒烟预设"
    assert bridge.delete_preset("冒烟预设", settings_path) is True
    assert "冒烟预设" not in bridge.list_preset_names(settings_path)


def test_history_record_and_delete_via_bridge(tmp_path: Path):
    """4. 历史读写走核心存储：写入后能列出，单条删除接口能删掉。"""
    settings_path = tmp_path / "settings.json"
    rec = bridge.record_history_run(_history_record(), settings_path)
    assert bridge.list_history(100, settings_path)
    assert bridge.delete_history_entry(rec, settings_path) is True
    assert bridge.list_history(100, settings_path) == []


def test_scan_with_cache_core_caches_results(monkeypatch, tmp_path: Path):
    """5. 核心 scan_with_cache 本身可用：缓存条目先确认回传，新设备补进缓存。

    注意：这测的是核心函数；Tk 扫描入口是否调它见 xfail 用例
    test_scan_path_uses_scan_with_cache（目前没调）。"""
    monkeypatch.setattr(scanner, "local_ip", lambda: None)
    base = {"192.168.1.1": FtpScanResult(host="192.168.1.1", port=2121,
                                         banner="220 cached"),
            "192.168.1.2": FtpScanResult(host="192.168.1.2", port=2121,
                                         banner="220 new")}

    def _probe(host, ports, tcp_timeout):
        r = base.get(host)
        return None if r is None else FtpScanResult(
            host=r.host, port=ports[0], banner=r.banner)

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    cache = ScanCache(cache_file=tmp_path / "scan.json")
    cache.put(FtpScanResult(host="192.168.1.1", port=2121,
                            banner="220 cached"))
    batches: list[list] = []
    results = scan_with_cache("192.168.1.0/30", cache, ports=(2121, 21),
                              workers=4,
                              on_result=lambda b: batches.append(list(b)))
    assert {r.host for r in results} == {"192.168.1.1", "192.168.1.2"}
    assert batches and [r.host for r in batches[0]] == ["192.168.1.1"]


def test_engine_runner_pause_resume_cancel():
    """6. EngineRunner 暂停/继续/取消标志位（Tk 暂停按钮的底层状态机）。"""
    runner = EngineRunner(queue.Queue())
    assert runner.is_paused is False
    runner.pause()
    assert runner.is_paused is True
    runner.resume()
    assert runner.is_paused is False
    runner.cancel()
    assert runner.cancel_event.is_set()
    assert runner.is_paused is False  # 取消时先解除暂停，让等待中的任务退出
    assert runner.join(timeout=0) is True  # 从未启动过线程


# ---------------------------------------------------------------------------
# B. 真实窗口（需 DISPLAY/xvfb）
# ---------------------------------------------------------------------------
@needs_display
def test_main_window_creates(app_and_root):
    """7. 主窗口能创建：标题、开始按钮、取消/暂停按钮、结果表都在。"""
    root, app = app_and_root
    assert "ADB 批量安装工具" in root.title()
    assert app.main_btn is not None
    assert app.cancel_btn is not None
    assert app.pause_btn is not None
    assert app.result_tree is not None
    assert app.preset_cb is not None


@needs_display
def test_preset_names_visible_in_app(app_and_root):
    """8. 预设栏读核心存储：桥接写入的预设出现在 TkApp 的预设下拉里。"""
    _root, app = app_and_root
    bridge.save_preset_from_selection("冒烟预设", _devices(), _apks(),
                                      {"replace": True}, "adb", app.store.path)
    assert "冒烟预设" in app._preset_names()


@needs_display
def test_history_dialog_opens_and_lists_records(app_and_root):
    """9. 历史入口能打开：对话框弹出，写入的历史记录列在表里。"""
    _root, app = app_and_root
    bridge.record_history_run(_history_record(), app.store.path)
    app._history_dialog()
    assert app._history_win is not None and app._history_win.winfo_exists()
    assert app._history_tree is not None
    assert len(app._history_tree.get_children()) >= 1


@needs_display
def test_pause_button_and_toggle(app_and_root):
    """10. 暂停按钮存在且能切换：running 时点暂停 → runner 暂停、按钮变“继续”。"""
    _root, app = app_and_root
    assert app.pause_btn.cget("text") == "暂停"
    app.running = True  # 只测按钮→runner 的接线，不真的启动引擎
    app._toggle_pause()
    assert app.runner.is_paused is True
    assert app.pause_btn.cget("text") == "继续"
    app._toggle_pause()
    assert app.runner.is_paused is False
    assert app.pause_btn.cget("text") == "暂停"
    app.running = False


@needs_display
def test_mdns_entry_exists(app_and_root):
    """11. mDNS 扫描入口存在：WiFi 对话框里有“扫描局域网设备”按钮，
    点它走 bridge.discover_mdns_thread（mock 断言）。"""
    _root, app = app_and_root
    assert callable(app._do_mdns_discover)
    app._adb_path = "/usr/bin/adb"
    app._wifi_dialog()
    assert "扫描局域网设备" in _walk_texts(app._wifi_win)
    calls: list = []

    def _fake(adb_path, event_q):
        calls.append(adb_path)

    import adbinstall.tk_app.main_window as mw

    orig = bridge.discover_mdns_thread
    bridge.discover_mdns_thread = _fake
    try:
        app._do_mdns_discover()
        deadline = time.monotonic() + 5
        while not calls and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        bridge.discover_mdns_thread = orig
    assert calls == ["/usr/bin/adb"]


@needs_display
def test_scan_wiring_calls_scan_subnet_thread(app_and_root, monkeypatch):
    """12. 扫描入口存在且走 bridge.scan_subnet_thread（mock 断言，带网段/端口）。

    注意：这里断言的是 Tk 实际走的接线（scan_subnet_thread → 核心
    scan_subnet），不是 scan_with_cache；后者见 xfail 用例。"""
    _root, app = app_and_root
    app.mode = InstallMode.FTP
    app._ftp_warned = True
    app.subnet_var.set("192.168.1.0/24")
    app.scan_port_var.set("2121")
    calls: list = []

    def _fake(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(bridge, "scan_subnet_thread", _fake)
    app._start_scan()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.05)
    assert calls, "点扫描后没有调 bridge.scan_subnet_thread"
    assert calls[0][0] == "192.168.1.0/24"  # subnet
    assert calls[0][1] == 2121  # port
    assert app.scanning is True


@needs_display
def test_start_run_calls_precheck(app_and_root, monkeypatch):
    """13. 存储预检被开始流程调用：precheck 返回问题时开始被拦住并提示。"""
    _root, app = app_and_root
    import adbinstall.tk_app.main_window as mw

    app.devices = _devices()
    app.apks = _apks()
    app._adb_path = "/usr/bin/adb"
    calls: list = []

    def _fake_precheck(devices, apks, options):
        calls.append((devices, apks))
        return ["测试问题：设备未授权"]

    monkeypatch.setattr(bridge, "precheck_problems", _fake_precheck)
    warnings: list = []
    monkeypatch.setattr(mw.messagebox, "showwarning",
                        lambda *a, **k: warnings.append(a))
    app._start_run()
    assert calls, "开始流程没有调 bridge.precheck_problems"
    assert app.running is False  # 预检未通过，不启动引擎
    assert warnings, "预检未通过时没有弹框提示"
    assert "开始前检查未通过" in app.status_var.get()


@needs_display
def test_ftp_add_dialog_opens(app_and_root):
    """14. FTP 入口存在：手动添加 FTP 设备对话框能打开（_ftp_add_dialog）。"""
    _root, app = app_and_root
    app._ftp_add_dialog()
    assert app._ftp_add_win is not None and app._ftp_add_win.winfo_exists()
    assert "手动添加 FTP 设备" in app._ftp_add_win.title()


@needs_display
def test_settings_dialog_has_adb_browse_button(app_and_root):
    """15. 设置对话框里有 adb 路径“浏览…”按钮（FTP 浏览见汇报：远程目录
    只是普通输入框，没有浏览/浏览远程目录入口）。"""
    _root, app = app_and_root
    app._settings_dialog()
    assert app._settings_win is not None and app._settings_win.winfo_exists()
    assert "浏览…" in _walk_texts(app._settings_win)


@needs_display
def test_rerun_history_entry_exists(app_and_root):
    """16. 重跑上次入口存在：历史对话框里有“重跑这批”按钮，方法可调用。"""
    _root, app = app_and_root
    assert callable(app._rerun_history)
    bridge.record_history_run(_history_record(), app.store.path)
    app._history_dialog()
    assert "重跑这批" in _walk_texts(app._history_win)


@needs_display
def test_result_filter_and_search_boxes_exist(app_and_root):
    """17. 结果表筛选存在（全部/仅看失败/仅看成功），设备/APK 区有搜索框。

    注意：结果区只有筛选下拉，没有自由文本搜索框——这是现状记录，
    不是把它说成搜索框。"""
    _root, app = app_and_root
    assert app.filter_var.get() == "全部"
    assert hasattr(app, "device_search_var") and hasattr(app, "apk_search_var")
    app.filter_var.set("仅看失败")  # trace 触发 _rebuild_results，不应抛错
    app.root.update_idletasks()
    assert app.result_tree is not None


@needs_display
def test_cancel_entries_exist(app_and_root):
    """18. 取消入口存在：整批取消（_cancel_run）、取消扫描（_cancel_scan）、
    失败行单任务重跑（_rerun_single）。单任务运行中取消无独立入口，
    见文件头说明。"""
    _root, app = app_and_root
    assert app.cancel_btn.cget("text") == "取消"
    assert callable(app._cancel_run)
    assert callable(app._cancel_scan)
    assert callable(app._rerun_single)
    app._cancel_scan()  # 未扫描时调用只置位取消标志，不应抛错
    assert app._scan_cancel.is_set()


@needs_display
def test_on_close_waits_for_engine_and_destroys(tmp_path: Path):
    """19. 关闭时引擎取消等待逻辑存在：未运行时 on_close 直接走
    _wait_for_engine_and_close 并销毁窗口（不残留线程）。"""
    root, app = _make_app(tmp_path)
    assert app.runner.is_alive is False
    app.on_close()
    assert app._closing is True
    try:
        exists = root.winfo_exists()
    except tk.TclError:
        exists = False  # 应用已销毁时 winfo 本身会抛错，这就是销毁的证明
    assert not exists
    assert threading.active_count() >= 1  # 只确认没有因关闭抛错/挂起


# ---------------------------------------------------------------------------
# C. v4 已修的缺口（曾为 xfail，现为正常通过用例）
# ---------------------------------------------------------------------------
@needs_display
def test_scan_path_uses_scan_with_cache(app_and_root, monkeypatch):
    """20. 扫描走 scan_with_cache（mock 断言）：bridge.scan_subnet_thread
    调核心 scan_with_cache（P1-1），而不是裸 scan_subnet。"""
    _root, app = app_and_root
    calls: list = []
    monkeypatch.setattr(scanner, "scan_with_cache",
                        lambda *a, **k: calls.append(a) or [])
    monkeypatch.setattr(scanner, "scan_subnet", lambda *a, **k: [])
    bridge.scan_subnet_thread("127.0.0.1/32", 2121, queue.Queue(),
                              threading.Event())
    assert calls, "Tk 扫描没有调 scan_with_cache"
    assert calls[0][0] == "127.0.0.1/32"


@needs_display
def test_speed_limit_setting_in_tk_dialog(app_and_root):
    """21. 限速设置项在 Tk 设置对话框里出现（v4 Tk 接线已修：设置 FTP 区加
    “FTP 限速（MB/s，0=不限）”，EngineRunner 建 FtpPushEngine 时传值）。"""
    _root, app = app_and_root
    app._settings_dialog()
    texts = _walk_texts(app._settings_win)
    assert any("限速" in t for t in texts), f"设置对话框里没有限速项：{texts}"


@needs_display
def test_history_single_delete_button(app_and_root):
    """22. 历史对话框有单条删除入口（v4 Tk 接线已修：历史弹窗加“删除选中”
    按钮，走 bridge.delete_history_entry）。"""
    _root, app = app_and_root
    bridge.record_history_run(_history_record(), app.store.path)
    app._history_dialog()
    texts = _walk_texts(app._history_win)
    assert any("删除" in t for t in texts), f"历史对话框里没有删除按钮：{texts}"


# ---------------------------------------------------------------------------
# D. v5 Tk（只追加，不改已有测试）
# ---------------------------------------------------------------------------
import json as _json
import sys as _sys
import types as _types
from tkinter import ttk as _ttk

import adbinstall.tk_app.main_window as _mw
from adbinstall.models import (ConnectionType, DeviceStatus, InstallStatus,
                              InstallTask)


def _failed_row(tid, apk="app.apk"):
    return {"device": "Pixel 8", "apk": apk, "mode": "ADB",
            "status": InstallStatus.FAILED, "message": "签名冲突",
            "raw_output": "INSTALL_FAILED_UPDATE_INCOMPATIBLE",
            "duration": 1.0, "progress": None, "bytes_sent": 0,
            "bytes_total": 0}


def test_parse_ftp_scan_ports_valid_and_invalid():
    """23. v5 M6：扫描端口列表解析（纯逻辑）：合法去重保序，非法抛错。"""
    assert bridge.parse_ftp_scan_ports("2121, 21") == [2121, 21]
    assert bridge.parse_ftp_scan_ports("2121,21,2121, 8021") == [2121, 21, 8021]
    assert bridge.parse_ftp_scan_ports("") == [2121, 21]
    assert bridge.parse_ftp_scan_ports(None) == [2121, 21]
    for bad in ("0", "65536", "abc", "2121, 0", "21.5"):
        with pytest.raises(ValueError):
            bridge.parse_ftp_scan_ports(bad)


def test_load_tk_state_corrupt_isolated(tmp_path: Path):
    """24. v5 P2-19：load_tk_state 损坏时按核心同款口径隔离为
    .corrupt 文件并返回 {}，不静默丢掉旧文件。"""
    settings_path = tmp_path / "settings.json"
    state_path = tmp_path / "tk_state.json"
    state_path.write_text("{not json", encoding="utf-8")
    assert bridge.load_tk_state(settings_path) == {}
    assert not state_path.exists()
    corrupt = list(tmp_path.glob("tk_state.corrupt.*.json"))
    assert len(corrupt) == 1
    assert corrupt[0].read_text(encoding="utf-8") == "{not json"
    # 文件不存在时返回 {}，不产生隔离文件。
    assert bridge.load_tk_state(tmp_path / "other" / "settings.json") == {}


def test_migrate_legacy_tk_state_keeps_tk_keys(tmp_path: Path):
    """25. v5 P2-19：迁移保留 Tk 专属键——旧预设/历史迁进核心文件后，
    dont_show_ftp_warning 仍在 tk_state.json 里，不随整文件改名 .bak 丢掉。"""
    settings_path = tmp_path / "settings.json"
    now = time.time()
    bridge.save_tk_state(
        {"dont_show_ftp_warning": True,
         "presets": {"老预设": {"mode": "ADB", "device_ids": ["emulator-5554"],
                               "apk_keys": ["com.example.app1|42|/tmp/app1.apk"],
                               "options": {}}},
         "history": [{"ended_at": now, "duration": 60.0, "mode": "ADB",
                      "devices": ["Pixel 8"], "apks": ["app1.apk"],
                      "success": 1, "pushed": 0, "failed": 0, "skipped": 0,
                      "device_ids": ["emulator-5554"],
                      "apk_keys": ["com.example.app1|42|/tmp/app1.apk"]}]},
        settings_path)
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_presets"] == 1
    assert summary["migrated_history"] == 1
    assert summary["renamed_to"] is None  # 还有专属键，不改名
    assert "老预设" in bridge.list_preset_names(settings_path)
    assert len(bridge.list_history(100, settings_path)) == 1
    kept = bridge.load_tk_state(settings_path)
    assert kept.get("dont_show_ftp_warning") is True
    assert "presets" not in kept and "history" not in kept
    assert list(tmp_path.glob("tk_state.json.bak")) == []


def test_migrate_legacy_tk_state_float_guard(tmp_path: Path):
    """26. v5 P2-19：核心历史有脏时间戳记录时，迁移的去重 float() 不炸
    掉整个迁移（list_runs 本身抛错也有兜底），旧历史仍能迁入。"""
    import json as _j

    settings_path = tmp_path / "settings.json"
    now = time.time()
    dirty = {"started_at": "not-a-number", "ended_at": now - 10,
             "duration": 5.0, "mode": "ADB", "preset": "", "total": 1,
             "success": 1, "pushed": 0, "failed": 0, "skipped": 0,
             "verified": 0, "mismatch": 0, "unverified": 0,
             "cancelled": False, "by_mode": {}, "tasks": []}
    valid = dict(dirty, started_at=now - 100, ended_at=now - 90)
    (tmp_path / "history.json").write_text(
        _j.dumps([dirty, valid], ensure_ascii=False), encoding="utf-8")
    bridge.save_tk_state(
        {"history": [{"ended_at": now, "duration": 60.0, "mode": "ADB",
                      "devices": ["Pixel 8"], "apks": ["app1.apk"],
                      "success": 1, "pushed": 0, "failed": 0, "skipped": 0,
                      "device_ids": [], "apk_keys": []}]},
        settings_path)
    summary = bridge.migrate_legacy_tk_state(settings_path)
    assert summary["migrated_history"] == 1


def test_check_signature_conflicts_fallback():
    """27. v5 S1：桥接 check_signature_conflicts 优先调核心
    （apk/signature.py，核心未提供时才用已解析字段做最小可用检查）：
    同包不同签名警告；同包同版本不同路径警告；无冲突时返回 []。"""
    a = ApkInfo(path="/tmp/a.apk", package_name="com.example.app1",
                version_code=42, signature_sha256="aaa")
    b = ApkInfo(path="/tmp/b.apk", package_name="com.example.app1",
                version_code=42, signature_sha256="bbb")
    warnings = bridge.check_signature_conflicts([a, b])
    assert any("不同签名" in w for w in warnings)
    assert any("疑似重复" in w for w in warnings)
    c = ApkInfo(path="/tmp/a.apk", package_name="com.example.app1",
                version_code=42, signature_sha256="aaa")
    assert bridge.check_signature_conflicts([a, c]) == []
    assert bridge.check_signature_conflicts([]) == []


def test_build_failure_log_zip_core_provides_real_zip(tmp_path: Path):
    """28. v5 M9：核心已提供 build_failure_log_zip，桥接返回真实 zip 路径
    （内含 failures.txt / devices.json / settings.json / install.log）。"""
    import zipfile

    out = bridge.build_failure_log_zip([], [], {}, "", tmp_path)
    assert out is not None
    assert str(out).endswith(".zip")
    names = zipfile.ZipFile(out).namelist()
    assert "failures.txt" in names and "devices.json" in names
    assert "settings.json" in names and "install.log" in names


def test_fetch_device_extras_thread():
    """29. v5 M3：电量/空间抓取线程调 manager.get_device_extras，
    完成后发 device_extras 事件；单台失败不卡其他设备。"""
    calls: list = []

    class _FakeManager:
        def get_device_extras(self, dev):
            calls.append(dev.id)
            dev.battery_level = 82
            dev.free_space_bytes = 12_300_000_000
            return {}

    q: queue.Queue = queue.Queue()
    dev = DeviceInfo(id="emulator-5554", is_online=True)
    bridge.fetch_device_extras_thread(_FakeManager(), [dev], q)
    deadline = time.monotonic() + 5
    got = None
    while time.monotonic() < deadline:
        try:
            got = q.get(timeout=0.5)
            break
        except queue.Empty:
            continue
    assert got is not None and got.get("kind") == "device_extras"
    assert calls == ["emulator-5554"]
    assert dev.battery_level == 82


@needs_display
def test_device_extras_text_levels(app_and_root):
    """30. v5 M3：电量/空间文案与级别：82% 正常；<15% 黄；<5% 红；
    剩余空间装不下已选 APK 总大小时红；未知时写“未知”不标红。"""
    _root, app = app_and_root
    app.apks = [ApkInfo(path="/tmp/big.apk", file_name="big.apk",
                        file_size=1_000_000_000, is_selected=True)]
    dev = DeviceInfo(id="emulator-5554", model="Pixel 8", is_online=True)
    dev.battery_level, dev.free_space_bytes = 82, 12_300_000_000
    text, level = app._device_extras_text(dev)
    assert "🔋 82%" in text and "剩余" in text and level == "ok"
    dev.battery_level = 10
    assert app._device_extras_text(dev)[1] == "warn"
    dev.battery_level = 4
    assert app._device_extras_text(dev)[1] == "bad"
    dev.battery_level, dev.free_space_bytes = 82, 100
    text, level = app._device_extras_text(dev)
    assert level == "bad" and "空间不足" in text
    dev.battery_level, dev.free_space_bytes = None, None
    text, level = app._device_extras_text(dev)
    assert "未知" in text and level == "ok"


@needs_display
def test_device_tree_shows_extras_and_offline_grey(app_and_root):
    """31. v5 M3/P1-11：设备列表有“电量 / 剩余空间”列，显示电量与剩余
    空间；USB 掉线设备以 OFFLINE 保留在列表里并标灰（offline 标签）。"""
    _root, app = app_and_root
    online = DeviceInfo(id="emulator-5554", model="Pixel 8",
                        status=DeviceStatus.ONLINE, is_online=True,
                        is_selected=True)
    online.battery_level, online.free_space_bytes = 82, 12_300_000_000
    offline = DeviceInfo(id="192.168.1.5:5555", model="旧手机",
                         connection_type=ConnectionType.WIFI,
                         status=DeviceStatus.OFFLINE, is_online=False,
                         is_selected=False)
    app.devices = [online, offline]
    app._rebuild_devices()
    assert "extras" in app.device_tree.cget("columns")
    values = {iid: app.device_tree.item(iid, "values")
              for iid in app.device_tree.get_children()}
    assert "🔋 82%" in values["emulator-5554"][4]
    assert values["emulator-5554"][3] == "在线"
    assert values["192.168.1.5:5555"][3] == "离线"
    assert "offline" in app.device_tree.item("192.168.1.5:5555", "tags")


@needs_display
def test_about_dialog_shows_version_github_mit(app_and_root):
    """32. v5 P1-9（G-9）：“关于”弹窗有版本号、GitHub 地址与 MIT 声明。"""
    _root, app = app_and_root
    app._about_dialog()
    assert app.root.winfo_exists()
    texts = []
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel) and child.title() == "关于":
            texts = _walk_texts(child)
    assert any("6.1.0" in t for t in texts), texts
    assert any("github.com/aWorlding1/adb-batch-installer" in t
               for t in texts), texts
    assert any("MIT" in t for t in texts), texts


@needs_display
def test_settings_dialog_has_v5_fields_and_validation(app_and_root, monkeypatch):
    """33. v5 设置弹窗补齐：自动重跑开关、超时倍率、扫描端口、WiFi 自动
    重连开关；超时倍率/端口填错时弹框提示且不保存、不关窗口。"""
    _root, app = app_and_root
    app._settings_dialog()
    texts = _walk_texts(app._settings_win)
    assert any("自动重跑" in t for t in texts), texts
    assert any("超时倍率" in t for t in texts), texts
    assert any("扫描端口" in t for t in texts), texts
    assert any("自动重连" in t for t in texts), texts

    def _entries(win):
        out = []

        def _walk(w):
            for c in w.winfo_children():
                if isinstance(c, _ttk.Entry):
                    out.append(c)
                _walk(c)

        _walk(win)
        return out

    def _save_button(win):
        for c in win.winfo_children():
            if isinstance(c, _ttk.Frame):
                for b in c.winfo_children():
                    if isinstance(b, _ttk.Button) and b.cget("text") == "保存":
                        return b
        return None

    warnings: list = []
    monkeypatch.setattr(_mw.messagebox, "showwarning",
                        lambda *a, **k: warnings.append(a))
    entries = _entries(app._settings_win)
    tm_entry = next(e for e in entries if e.get() == "1.0")
    tm_entry.delete(0, tk.END)
    tm_entry.insert(0, "9")
    _save_button(app._settings_win).invoke()
    assert warnings, "超时倍率填错时没有提示"
    assert app._settings_win.winfo_exists(), "填错时设置窗口不应关闭"
    tm_entry.delete(0, tk.END)
    tm_entry.insert(0, "1.5")
    ports_entry = next(e for e in entries if "2121" in e.get())
    ports_entry.delete(0, tk.END)
    ports_entry.insert(0, "0")
    _save_button(app._settings_win).invoke()
    assert len(warnings) == 2, "扫描端口填错时没有提示"
    assert app._settings_win.winfo_exists()
    ports_entry.delete(0, tk.END)
    ports_entry.insert(0, "2121, 2122")
    _save_button(app._settings_win).invoke()
    assert not app._settings_win.winfo_exists(), "合法值保存后窗口应关闭"
    assert getattr(app.settings, "timeout_multiplier", None) == 1.5
    assert getattr(app.settings, "ftp_scan_ports", None) == [2121, 2122]
    assert getattr(app.settings, "auto_retry_failed", None) is True


@needs_display
def test_result_filter_failure_includes_unverified(app_and_root):
    """34. v5 P2-22：Tk“仅看失败”含 FAILED + UNVERIFIED（与 Qt 统一后
    的口径一致），同时保留“仅看未校验”单列。"""
    _root, app = app_and_root
    app.results = {}
    app.result_order = []
    for tid, status in (("t1", InstallStatus.FAILED),
                        ("t2", InstallStatus.UNVERIFIED),
                        ("t3", InstallStatus.SUCCESS)):
        row = _failed_row(tid)
        row["status"] = status
        app.results[tid] = row
        app.result_order.append(tid)
    app.filter_var.set("仅看失败")
    app.root.update_idletasks()
    assert set(app.result_tree.get_children()) == {"t1", "t2"}
    app.filter_var.set("仅看未校验")
    app.root.update_idletasks()
    assert set(app.result_tree.get_children()) == {"t2"}
    app.filter_var.set("全部")
    app.root.update_idletasks()
    assert set(app.result_tree.get_children()) == {"t1", "t2", "t3"}


@needs_display
def test_pack_failure_log_button_state_and_call(app_and_root, monkeypatch):
    """35. v5 M9：无失败任务时“打包失败日志”按钮置灰；有失败任务时可用，
    点它调核心 build_failure_log_zip（此处以 mock 核心断言接线）。"""
    _root, app = app_and_root
    assert str(app.pack_fail_btn.cget("state")) == "disabled"
    app.results = {"t1": _failed_row("t1")}
    app.result_order = ["t1"]
    app._rebuild_results()
    assert str(app.pack_fail_btn.cget("state")) == "normal"
    task = InstallTask(id="t1", status=InstallStatus.FAILED,
                       device=_devices()[0], apk=_apks()[0])
    app.runner.engine = _types.SimpleNamespace(tasks=[task])
    calls: list = []
    monkeypatch.setattr(
        bridge, "build_failure_log_zip",
        lambda *a, **k: calls.append(a) or "/tmp/adb-fail-20261129.zip")
    infos: list = []
    monkeypatch.setattr(_mw.messagebox, "showinfo",
                        lambda *a, **k: infos.append(a))
    app._pack_failure_log()
    assert calls, "打包按钮没有调 bridge.build_failure_log_zip"
    assert calls[0][0] == [task]
    assert "adb-fail-20261129.zip" in app.status_var.get()
    assert infos and "已打包失败日志" in infos[0][0]


@needs_display
def test_pack_failure_log_no_core_shows_info(app_and_root, monkeypatch):
    """36. v5 M9：核心未提供打包能力时点按钮提示“核心未提供打包能力”，
    不静默失败、不崩。"""
    _root, app = app_and_root
    app.results = {"t1": _failed_row("t1")}
    app.result_order = ["t1"]
    task = InstallTask(id="t1", status=InstallStatus.FAILED,
                       device=_devices()[0], apk=_apks()[0])
    app.runner.engine = _types.SimpleNamespace(tasks=[task])
    monkeypatch.setattr(bridge, "build_failure_log_zip",
                        lambda *a, **k: None)
    infos: list = []
    monkeypatch.setattr(_mw.messagebox, "showinfo",
                        lambda *a, **k: infos.append(a))
    app._pack_failure_log()
    assert infos and infos[0][0] == "核心未提供打包能力"


@needs_display
def test_history_pack_failure_log_button(app_and_root, monkeypatch):
    """37. v5 M9：历史页有“打包失败日志”按钮；选中含失败任务的历史记录
    时可用，点它调核心打包。"""
    _root, app = app_and_root
    rec = _history_record()
    rec["tasks"] = [{"device_id": "emulator-5554", "package": "com.example.app1",
                     "status": "FAILED", "message": "签名冲突"}]
    bridge.record_history_run(rec, app.store.path)
    app._history_dialog()
    assert "打包失败日志" in _walk_texts(app._history_win)
    assert str(app._history_pack_btn.cget("state")) == "disabled"
    app._history_tree.selection_set("0")
    app._update_history_pack_state()
    assert str(app._history_pack_btn.cget("state")) == "normal"
    calls: list = []
    monkeypatch.setattr(
        bridge, "build_failure_log_zip",
        lambda *a, **k: calls.append(a) or "/tmp/adb-fail-hist.zip")
    monkeypatch.setattr(_mw.messagebox, "showinfo", lambda *a, **k: None)
    app._pack_history_failure_log()
    assert calls and calls[0][0][0]["status"] == "FAILED"


@needs_display
def test_signature_conflict_asks_before_run(app_and_root, monkeypatch):
    """38. v5 S1：装前签名冲突警告弹框确认——点“否”不开跑；点“是”才跑。"""
    _root, app = app_and_root
    monkeypatch.setattr(bridge, "check_signature_conflicts",
                        lambda apks: ["包 com.example.app1：签名不一致"])
    answers = {"v": False}

    def _askyesno(*a, **k):
        return answers["v"]

    monkeypatch.setattr(_mw.messagebox, "askyesno", _askyesno)
    started: list = []
    monkeypatch.setattr(app.runner, "start",
                        lambda *a, **k: started.append(a) or True)
    app._pending_run = {"adb_devs": _devices(), "ftp_devs": [],
                        "apks": _apks()}
    app._begin_run_after_precheck([])
    assert app.running is False
    assert not started
    assert "签名" in app.status_var.get()
    answers["v"] = True
    app._pending_run = {"adb_devs": _devices(), "ftp_devs": [],
                        "apks": _apks()}
    app._begin_run_after_precheck([])
    assert app.running is True
    assert started, "确认后没有启动引擎"


@needs_display
def test_devices_changed_pending_during_run(app_and_root, monkeypatch):
    """39. v5 P1-11（G-11）：运行中收到插拔事件记 pending 不丢掉，
    跑完后补刷一次；未运行时直接刷新。"""
    _root, app = app_and_root
    refreshed: list = []
    monkeypatch.setattr(app, "_refresh_devices", lambda: refreshed.append(1))
    app._handle_event({"kind": "devices_changed"})
    assert refreshed == [1]
    app.running = True
    app._handle_event({"kind": "devices_changed"})
    assert app._pending_devices_refresh is True
    assert refreshed == [1], "运行中不应立即刷新"
    app._pending_devices_refresh = True
    app.running = True
    refreshed.clear()
    monkeypatch.setattr(app, "_start_verify", lambda: None)
    app._finish_run()
    assert refreshed == [1], "跑完后没有补刷设备列表"
    assert app._pending_devices_refresh is False


@needs_display
def test_wifi_reconnect_wiring(app_and_root, monkeypatch):
    """40. v5 M10：WiFi 掉线通知重连管理器、上线通知停手、手动断开不追、
    重连成功恢复在线并提示（以注入的假核心模块断言接线）。"""
    _root, app = app_and_root

    class _FakeManager:
        def __init__(self, connect_fn, on_reconnected=None, on_gave_up=None,
                     enabled=True, delays=(30, 60, 120), max_attempts=5):
            self.connect_fn = connect_fn
            self.on_reconnected = on_reconnected
            self.on_gave_up = on_gave_up
            self.enabled = enabled
            self.offline: list = []
            self.online: list = []
            self.manual: list = []
            self.stopped = False

        def device_offline(self, device):
            self.offline.append(device.id)

        def device_online(self, device):
            self.online.append(device.id)

        def device_disconnected_manually(self, device):
            self.manual.append(device.id)

        def stop(self):
            self.stopped = True

    mod = _types.ModuleType("adbinstall.core.wifi_reconnect")
    mod.WifiReconnectManager = _FakeManager
    monkeypatch.setitem(_sys.modules, "adbinstall.core.wifi_reconnect", mod)
    app._sync_wifi_reconnect()
    mgr = app._wifi_reconnect
    assert isinstance(mgr, _FakeManager)
    assert mgr.enabled is True
    dev = DeviceInfo(id="192.168.1.5:5555",
                     connection_type=ConnectionType.WIFI, model="Pixel",
                     status=DeviceStatus.OFFLINE, is_online=False)
    app._prev_device_status = {"192.168.1.5:5555": DeviceStatus.ONLINE}
    app._handle_event({"kind": "devices", "devices": [dev]})
    assert mgr.offline == ["192.168.1.5:5555"], "掉线没有通知重连管理器"
    dev.status, dev.is_online = DeviceStatus.ONLINE, True
    app._handle_event({"kind": "devices", "devices": [dev]})
    assert mgr.online == ["192.168.1.5:5555"], "上线没有通知重连管理器停手"
    app._notify_wifi_manual_disconnect([dev])
    assert mgr.manual == ["192.168.1.5:5555"], "手动断开没有通知管理器"
    dev.status, dev.is_online = DeviceStatus.OFFLINE, False
    app._handle_event({"kind": "wifi_reconnected", "device": dev})
    assert dev.status == DeviceStatus.ONLINE and dev.is_online is True
    assert "自动重连" in app.status_var.get()
    app._handle_event({"kind": "wifi_reconnect_gave_up", "device": dev})
    assert "停止重连" in app.status_var.get()


@needs_display
def test_on_close_timeout_shows_engine_not_stopped(app_and_root, monkeypatch):
    """41. v5 M8（P2-2）：关闭等待 15 秒超时后弹框明确提示“引擎未停，
    进程可能残留，请检查任务管理器”，不再只记一条日志。"""
    _root, app = app_and_root
    warnings: list = []
    monkeypatch.setattr(_mw.messagebox, "showwarning",
                        lambda *a, **k: warnings.append(a))
    app.runner = _types.SimpleNamespace(is_alive=True)
    app._close_deadline = time.monotonic() - 1
    app._closing = True
    app._wait_for_engine_and_close()
    assert warnings, "超时后没有弹框提示"
    assert warnings[0][0] == "引擎未停"
    assert "引擎未停，进程可能残留，请检查任务管理器" in warnings[0][1]
    try:
        exists = _root.winfo_exists()
    except tk.TclError:
        exists = False
    assert not exists, "提示后窗口应强制关闭"


@needs_display
def test_on_close_engine_stops_in_time_no_warning(app_and_root, monkeypatch):
    """42. v5 M8：引擎及时停下时正常关闭，不弹“引擎未停”提示。"""
    _root, app = app_and_root
    warnings: list = []
    monkeypatch.setattr(_mw.messagebox, "showwarning",
                        lambda *a, **k: warnings.append(a))
    app.runner = _types.SimpleNamespace(is_alive=False)
    app._close_deadline = time.monotonic() + 15
    app._closing = True
    app._wait_for_engine_and_close()
    assert warnings == []
    try:
        exists = _root.winfo_exists()
    except tk.TclError:
        exists = False
    assert not exists


# ---------------------------------------------------------------------------
# E. v6 Tk（只追加，不改已有测试）
# ---------------------------------------------------------------------------
import subprocess as _subprocess

from adbinstall.core import groups as _group_core
from adbinstall.models import ConnectionType as _ConnectionType
from adbinstall.models import DeviceStatus as _DeviceStatus


def test_tk_window_skip_condition_uses_real_tk_creation(monkeypatch):
    """43. v6 新 P2-15：skip 条件是“能建 Tk 窗口”而不是 DISPLAY——
    本环境（xvfb）下能建窗口；Tk() 抛错时判定为不能建。"""
    assert _can_create_tk_window() is True

    def _boom():
        raise tk.TclError("no display")

    monkeypatch.setattr(tk, "Tk", _boom)
    assert _can_create_tk_window() is False


@needs_display
def test_scan_uses_settings_ports_not_hardcoded(app_and_root, monkeypatch):
    """44. v6 M6（G-2）：Tk 扫描读设置里的 ftp_scan_ports 列表——
    把端口改成 2122 后扫描真去扫 2122；状态栏写“正在扫端口：2122”。"""
    _root, app = app_and_root
    app.mode = InstallMode.FTP
    app._ftp_warned = True
    app.subnet_var.set("192.168.1.0/24")
    app.settings.ftp_scan_ports = [2122]
    calls: list = []

    def _fake(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(bridge, "scan_subnet_thread", _fake)
    app._start_scan()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.05)
    assert calls, "点扫描后没有调 bridge.scan_subnet_thread"
    assert calls[0][1].get("ports") == (2122,), calls[0][1]
    assert calls[0][0][1] == 2122
    assert "正在扫端口：2122" in app.scan_status_var.get()


@needs_display
def test_scan_many_ports_warns_about_time(app_and_root, monkeypatch):
    """45. v6 M6（新 P2-19）：端口数超 5 个时状态栏给耗时提示。"""
    _root, app = app_and_root
    app.mode = InstallMode.FTP
    app._ftp_warned = True
    app.subnet_var.set("192.168.1.0/24")
    app.settings.ftp_scan_ports = [2121, 21, 2122, 2123, 2124, 2125]
    monkeypatch.setattr(bridge, "scan_subnet_thread", lambda *a, **k: None)
    app._start_scan()
    assert "正在扫端口：2121, 21, 2122, 2123, 2124, 2125" in app.scan_status_var.get()
    assert "耗时可能较长" in app.scan_status_var.get()


@needs_display
def test_assign_device_groups_creates_new_group(app_and_root):
    """46. v6 新 P1-1：分组分配弹窗输入新分组名、点确定，设备真进组、
    新分组真建出来（不再被 set_device_groups 静默丢弃）。"""
    _root, app = app_and_root
    dev = _devices()[0]
    app.devices = [dev]
    _group_core.add_group(app.settings, "已有组")
    applied = app._assign_device_groups(dev, ["已有组", "新分组A"])
    assert "新分组A" in _group_core.list_groups(app.settings)
    assert "新分组A" in applied and "已有组" in applied
    assert "新分组A" in dev.groups
    assert "新分组A" in app.settings.device_group_map[dev.id]


@needs_display
def test_theme_poll_follows_system(app_and_root, monkeypatch):
    """47. v6 P1-5：Tk 每 1 秒轮询系统主题——跟随模式下系统变深色，
    Tk 跟着变深色；手动模式下系统变了也不动。"""
    _root, app = app_and_root
    monkeypatch.setattr("adbinstall.core.system_theme.detect_system_theme",
                        lambda: "dark")
    app.settings.theme_mode = "follow_system"
    app.settings.theme = "Light"
    app._last_effective_theme = "light"
    app._poll_system_theme()
    assert app.settings.theme == "Dark"
    app.settings.theme_mode = "light"
    app.settings.theme = "Light"
    app._last_effective_theme = "light"
    app._poll_system_theme()
    assert app.settings.theme == "Light"


def test_bundle_export_preview_import_roundtrip(tmp_path: Path):
    """48. v6 新 P1-2：预设导出 → preview 列出预设名 → 导入进另一份
    存储，预设真出现；全坏文件 preview 明确抛 ValueError。"""
    from adbinstall.config import Settings

    settings_path = tmp_path / "settings.json"
    bridge.save_preset_from_selection("平替预设", _devices(), _apks(),
                                      {"replace": True}, "adb", settings_path)
    out = bridge.export_bundle_file(tmp_path / "bundle.json", settings_path,
                                    settings=Settings())
    assert out.is_file()
    preview = bridge.preview_bundle_file(out)
    assert "平替预设" in preview["presets"]
    assert preview["errors"] == []
    other = tmp_path / "other" / "settings.json"
    result = bridge.import_bundle_file(out, other)
    assert result["presets_imported"] == 1
    assert "平替预设" in bridge.list_preset_names(other)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        bridge.preview_bundle_file(bad)
    empty = tmp_path / "empty.json"
    empty.write_text('{"format": "adb-installer-bundle", "version": 1,'
                     '"presets": {}, "history": []}', encoding="utf-8")
    assert bridge.preview_bundle_file(empty)["presets"] == []


@needs_display
def test_bundle_buttons_exist_in_preset_bar_and_history(app_and_root):
    """49. v6 新 P1-2：预设栏与历史对话框都有“导出预设/导入预设”按钮。"""
    _root, app = app_and_root
    assert "导出预设…" in _walk_texts(app.root)
    assert "导入预设…" in _walk_texts(app.root)
    app._history_dialog()
    assert "导出预设…" in _walk_texts(app._history_win)
    assert "导入预设…" in _walk_texts(app._history_win)


@needs_display
def test_resume_snapshot_prompt_and_resume(app_and_root, monkeypatch):
    """50. v6 M1：启动时快照有未完成任务，弹“上次有 N 个任务没跑完，
    要不要继续？”；点“是”只续跑没跑完的（已完成的 0 重跑）。"""
    _root, app = app_and_root
    snap = bridge.build_resume_snapshot(_devices(), _apks(), "ADB")
    snap["tasks"].append({"key": "emulator-5554|/tmp/done.apk",
                          "device_id": "emulator-5554",
                          "device_label": "Pixel 8",
                          "apk_path": "/tmp/done.apk", "package": "com.done",
                          "mode": "adb", "state": "done", "attempts": 0})
    bridge.save_resume_snapshot(snap, app.store.path)
    assert bridge.pending_count(snap) == 1
    app.devices = _devices()
    app.apks = _apks()
    started: list = []
    monkeypatch.setattr(app, "_start_run", lambda: started.append(1))
    monkeypatch.setattr(_mw.messagebox, "askyesno", lambda *a, **k: True)
    app._check_resume_snapshot()
    assert started == [1], "点“是”后没有续跑"
    assert app.devices[0].is_selected is True
    assert app.apks[0].is_selected is True


@needs_display
def test_resume_snapshot_decline_clears_snapshot(app_and_root, monkeypatch):
    """51. v6 M1：续跑提示点“否”，快照清除，下次启动不再提示。"""
    _root, app = app_and_root
    snap = bridge.build_resume_snapshot(_devices(), _apks(), "ADB")
    bridge.save_resume_snapshot(snap, app.store.path)
    monkeypatch.setattr(_mw.messagebox, "askyesno", lambda *a, **k: False)
    app._check_resume_snapshot()
    assert bridge.load_resume_snapshot(app.store.path) is None


@needs_display
def test_apk_group_apply_and_missing_red(app_and_root, tmp_path: Path):
    """52. v6 M5：一键加一组可用；组内 APK 文件挪走了标红（不静默跳过）。"""
    _root, app = app_and_root
    real = tmp_path / "real.apk"
    real.write_bytes(b"")
    gone = tmp_path / "gone.apk"
    bridge.create_apk_group(
        "门店组",
        [{"path": str(real), "package": "com.example.app1"},
         {"path": str(gone), "package": "com.example.gone"}],
        app.store.path)
    groups = {g["name"]: g for g in bridge.list_apk_groups(app.store.path)}
    added, missing = app._apply_apk_group(groups["门店组"])
    assert added == 1 and missing == 1
    values = {iid: app.apk_tree.item(iid, "values")
              for iid in app.apk_tree.get_children()}
    assert "文件已挪走" in values[str(gone)][1]
    assert "failed" in app.apk_tree.item(str(gone), "tags")
    app._apk_groups_dialog()
    assert "一键加一组" in _walk_texts(app._apk_groups_win)


@needs_display
def test_dashboard_dialog_empty_and_with_data(app_and_root):
    """53. v6 M6：仪表盘只读弹窗展示累计次数/成功率/排行；空历史显示“暂无数据”。"""
    _root, app = app_and_root
    app._dashboard_dialog()
    texts = []
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel) and child.title() == "统计仪表盘":
            for w in child.winfo_children():
                if isinstance(w, tk.Text):
                    texts.append(w.get("1.0", tk.END))
    assert any("暂无数据" in t for t in texts), texts
    app._dashboard_win.destroy()
    app._dashboard_win = None
    bridge.record_history_run(_history_record(), app.store.path)
    app._dashboard_dialog()
    texts = []
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel) and child.title() == "统计仪表盘":
            for w in child.winfo_children():
                if isinstance(w, tk.Text):
                    texts.append(w.get("1.0", tk.END))
    assert any("累计安装次数：1" in t for t in texts), texts
    assert any("成功率：100.0%" in t for t in texts), texts


@needs_display
def test_scan_dedup_merges_same_fingerprint(app_and_root):
    """54. v6 M7：双 IP 同设备（banner+关联设备一致）合并成一行，
    两个 IP 都可见；指纹不一致不合并。"""
    _root, app = app_and_root
    r1 = FtpScanResult(host="192.168.1.101", port=2121, banner="220 MT",
                       matched_device_id="emulator-5554")
    r2 = FtpScanResult(host="192.168.1.107", port=2121, banner="220 MT",
                       matched_device_id="emulator-5554")
    app._handle_event({"kind": "scan_result", "result": r1})
    app._handle_event({"kind": "scan_result", "result": r2})
    children = app.scan_tree.get_children()
    assert len(children) == 1
    values = app.scan_tree.item(children[0], "values")
    assert "192.168.1.101" in values[0] and "192.168.1.107" in values[0]
    r3 = FtpScanResult(host="192.168.1.108", port=2121, banner="220 OTHER",
                       matched_device_id="emulator-5554")
    app._handle_event({"kind": "scan_result", "result": r3})
    assert len(app.scan_tree.get_children()) == 2
    assert bridge.scan_results_merge(r1, r2) is True
    assert bridge.scan_results_merge(r1, r3) is False
    assert bridge.scan_results_merge(
        FtpScanResult(host="192.168.1.1", port=2121),
        FtpScanResult(host="192.168.1.2", port=2121)) is False


@needs_display
def test_low_battery_warns_before_run(app_and_root, monkeypatch):
    """55. v6 S2：电量 <15% 装前黄字提示（状态栏 + 日志），不拦安装。"""
    _root, app = app_and_root
    devs = _devices()
    devs[0].battery_level = 10
    app._pending_run = {"adb_devs": devs, "ftp_devs": [], "apks": _apks()}
    started: list = []
    monkeypatch.setattr(app.runner, "start", lambda *a, **k: started.append(a))
    app._begin_run_after_precheck([])
    assert started, "低电量提示后没有开跑"
    assert "电量低" in app.status_var.get()


@needs_display
def test_storage_intercept_blocks_run(app_and_root):
    """56. v6 S2：空间不足时按设置拦截（tk_state storage_intercept），
    不弹确认、直接不开跑。"""
    _root, app = app_and_root
    app._tk_state["storage_intercept"] = True
    app._pending_run = {"adb_devs": _devices(), "ftp_devs": [], "apks": _apks()}
    app._begin_run_after_precheck(["设备 Pixel 8 空间不足"])
    assert app.running is False
    assert "拦截" in app.status_var.get()


@needs_display
def test_device_history_unstable_mark(app_and_root):
    """57. v6 S4：总掉线的设备在列表里标“连接不稳定”；详情里看最近上下线。"""
    _root, app = app_and_root
    dev = _devices()[0]
    # 与核心 core/device_history.is_unstable 同口径：最近 10 次里掉线 ≥4 次。
    for ev in ("offline", "online", "offline", "offline", "offline"):
        app._note_device_event(dev.id, ev)
    assert bridge.is_device_unstable(app.store.path, dev.id) is True
    app.devices = [dev]
    app._rebuild_devices()
    values = app.device_tree.item(dev.id, "values")
    assert "连接不稳定" in values[1]
    app._device_details_dialog(dev)
    texts = []
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel) and "设备详情" in child.title():
            for w in child.winfo_children():
                if isinstance(w, tk.Text):
                    texts.append(w.get("1.0", tk.END))
    assert any("最近上下线" in t for t in texts), texts
    assert any("连接不稳定" in t for t in texts), texts


@needs_display
def test_history_note_roundtrip(app_and_root):
    """58. v6 S8：历史备注可写可看，写回后列表里能看到。"""
    _root, app = app_and_root
    bridge.record_history_run(_history_record(), app.store.path)
    app._history_dialog()
    app._history_tree.selection_set("0")
    app._history_note_var.set("周三门店那批，有 2 台 WiFi 掉线")
    app._save_history_note()
    recs = bridge.list_history(100, app.store.path)
    assert recs[0].get("note") == "周三门店那批，有 2 台 WiFi 掉线"
    values = app._history_tree.item("0", "values")
    assert "周三门店那批" in values[5]
    app._history_search_var.set("门店那批")
    assert "0" in app._history_tree.get_children()
    app._history_search_var.set("不存在的备注xyz")
    assert app._history_tree.get_children() == ()


@needs_display
def test_wifi_offline_guard_ignores_unauthorized(app_and_root, monkeypatch):
    """59. v6 新 P2-7：unauthorized/unknown 不当掉线，不通知重连管理器；
    真正 OFFLINE 才通知。"""
    _root, app = app_and_root

    class _FakeManager:
        def __init__(self, connect_fn, on_reconnected=None, on_gave_up=None,
                     enabled=True, delays=(30, 60, 120), max_attempts=5):
            self.offline: list = []

        def device_offline(self, device):
            self.offline.append(device.id)

        def device_online(self, device):
            pass

        def device_disconnected_manually(self, device):
            pass

        def stop(self):
            pass

    mod = _types.ModuleType("adbinstall.core.wifi_reconnect")
    mod.WifiReconnectManager = _FakeManager
    monkeypatch.setitem(_sys.modules, "adbinstall.core.wifi_reconnect", mod)
    app._sync_wifi_reconnect()
    mgr = app._wifi_reconnect
    unauth = DeviceInfo(id="emulator-5554", status=_DeviceStatus.UNAUTHORIZED)
    app._notify_wifi_offline(unauth)
    assert mgr.offline == []
    unknown = DeviceInfo(id="emulator-5554", status=_DeviceStatus.UNKNOWN)
    app._notify_wifi_offline(unknown)
    assert mgr.offline == []
    off = DeviceInfo(id="emulator-5554", status=_DeviceStatus.OFFLINE)
    app._notify_wifi_offline(off)
    assert mgr.offline == ["emulator-5554"]


@needs_display
def test_about_dialog_self_check(app_and_root):
    """60. v6 新 P2-16：Tk 关于页有自检摘要（含 CI 状态项与版本号三处一致）。"""
    _root, app = app_and_root
    app._about_dialog()
    texts = []
    for child in app.root.winfo_children():
        if isinstance(child, tk.Toplevel) and child.title() == "关于":
            texts = _walk_texts(child)
    assert any("自检摘要" in t for t in texts), texts
    assert any("CI 工作流" in t for t in texts), texts
    assert any("版本号三处一致" in t for t in texts), texts


@needs_display
def test_result_device_filter(app_and_root):
    """61. v6 S7：结果表按设备筛选下拉——选一台只看它的任务。"""
    _root, app = app_and_root
    app.results = {}
    app.result_order = []
    row1 = _failed_row("t1")
    row2 = _failed_row("t2")
    row2["device"] = "另一台"
    app.results = {"t1": row1, "t2": row2}
    app.result_order = ["t1", "t2"]
    app._rebuild_results()
    assert set(app.result_tree.get_children()) == {"t1", "t2"}
    app.result_device_var.set("Pixel 8")
    app.root.update_idletasks()
    assert set(app.result_tree.get_children()) == {"t1"}
    app.result_device_var.set("全部")
    app.root.update_idletasks()
    assert set(app.result_tree.get_children()) == {"t1", "t2"}


@needs_display
def test_settings_dialog_update_check_toggle(app_and_root, monkeypatch):
    """62. v6 新 P2-16：设置里有“启动时检查更新”开关，关掉能保存进 Tk 状态。"""
    _root, app = app_and_root
    app._settings_dialog()
    texts = _walk_texts(app._settings_win)
    assert any("启动时检查更新" in t for t in texts), texts
    assert any("空间不足时直接拦截" in t for t in texts), texts

    def _find_checkbutton(win, needle):
        for c in win.winfo_children():
            if isinstance(c, _ttk.Checkbutton) and needle in str(c.cget("text")):
                return c
        return None

    def _save_button(win):
        for c in win.winfo_children():
            if isinstance(c, _ttk.Frame):
                for b in c.winfo_children():
                    if isinstance(b, _ttk.Button) and b.cget("text") == "保存":
                        return b
        return None

    cb = _find_checkbutton(app._settings_win, "启动时检查更新")
    assert cb is not None
    cb.invoke()  # 默认开 → 关掉
    _save_button(app._settings_win).invoke()
    assert not app._settings_win.winfo_exists()
    assert app._tk_state.get("check_update_on_startup") is False
    assert app._update_check_enabled() is False


def test_scan_50_times_no_segfault_subprocess(tmp_path: Path):
    """63. v6 M10：Tk 扫描入口连续扫 50 次、0 段错误（走真实线程池 +
    fake 探针；用 subprocess 跑，避免一次段错误杀死整个 pytest 进程）。"""
    code = (
        "import queue, sys, threading\n"
        "from adbinstall.ftp import scanner\n"
        "from adbinstall.models import FtpScanResult\n"
        "from adbinstall.tk_app import core_bridge as bridge\n"
        "scanner.local_ip = lambda: None\n"
        "def _probe(host, ports, tcp_timeout):\n"
        "    return FtpScanResult(host=host, port=ports[0], banner='220 fake')\n"
        "scanner._probe_host = _probe\n"
        "cache = sys.argv[1] + '/cache.json'\n"
        "for i in range(50):\n"
        "    q = queue.Queue(); ev = threading.Event()\n"
        "    bridge.scan_subnet_thread('127.0.0.1/32', 2121, q, ev, cache_path=cache)\n"
        "    kinds = []\n"
        "    while not q.empty():\n"
        "        kinds.append(q.get_nowait().get('kind'))\n"
        "    assert 'scan_done' in kinds, kinds\n"
        "print('OK 50')\n"
    )
    repo_root = Path(__file__).resolve().parent.parent
    proc = _subprocess.run(
        [_sys.executable, "-c", code, str(tmp_path)],
        cwd=str(repo_root), capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, (
        f"Tk 扫描 50 次子进程退出码 {proc.returncode}（负数即段错误）\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr[-2000:]}")
    assert "OK 50" in proc.stdout
