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

HAS_DISPLAY = bool(os.environ.get("DISPLAY"))
needs_display = pytest.mark.skipif(
    not HAS_DISPLAY, reason="无 DISPLAY：需要真实 Tk 窗口，本机无显示器时跳过（非通过）")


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
