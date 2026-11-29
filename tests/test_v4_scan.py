"""v4 M2/P2-16 回归：扫描段错误根因修复（核心层预热）+ 阶段一取消响应。

- 连续扫描 50 次不崩：fake _probe_host（无真实网络），scan_subnet /
  scan_with_cache 各跑 50 次，0 异常。
- 预热只做一次、且在线程池创建前发生在调用线程；核心不 import Qt/Tk。
- 缓存第二次扫描命中且先回传缓存结果。
- 阶段一取消立即返回已确认的部分结果，不等全部探完。
- 扫描耗时宽松上限：50 次 fake 扫描 < 5 秒（见 test_scan_50_times_* 计时断言；
  与 v3 的实测对比见任务汇报）。
"""
import socket
import threading
import time

import pytest

from adbinstall.ftp import scanner
from adbinstall.ftp.scanner import ScanCache, scan_subnet, scan_with_cache
from adbinstall.models import FtpScanResult


@pytest.fixture(autouse=True)
def _fake_network(monkeypatch):
    """所有测试都不碰真实网络：local_ip 置空，_probe_host 由各用例再定制。"""
    monkeypatch.setattr(scanner, "local_ip", lambda: None)


def _fake_probe(results_for):
    """_probe_host 替身：results_for 是 {host: FtpScanResult}，其余返回 None。"""
    def _probe(host, ports, tcp_timeout):
        r = results_for.get(host)
        if r is None:
            return None
        return FtpScanResult(host=r.host, port=ports[0], banner=r.banner,
                             auth_required=r.auth_required)
    return _probe


# --- M2：核心预热 -----------------------------------------------------------
def test_warmup_runs_once_before_pool(monkeypatch):
    """预热只做一次 getaddrinfo，且第一次扫描就已预热（第二次不再调）。"""
    calls = []
    real_getaddrinfo = socket.getaddrinfo

    def counting(*args, **kwargs):
        calls.append(args)
        return real_getaddrinfo(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", counting)
    monkeypatch.setattr(scanner, "_SOCKET_WARMED_UP", False)
    monkeypatch.setattr(scanner, "_probe_host",
                        _fake_probe({"192.168.1.1": FtpScanResult(
                            host="192.168.1.1", port=2121, banner="220 x")}))
    assert scan_subnet("192.168.1.0/30", workers=4) != []
    assert len(calls) >= 1, "第一次扫描前核心没有做 getaddrinfo 预热"
    n_first = len(calls)
    assert scan_subnet("192.168.1.0/30", workers=4) != []
    assert len(calls) == n_first, "预热应只做一次，第二次扫描又调了 getaddrinfo"


def test_core_scanner_imports_no_qt_tk():
    """核心不 import Qt/Tk（预热下沉不能把界面依赖带进核心）。"""
    from pathlib import Path
    src = Path(scanner.__file__).read_text(encoding="utf-8")
    for banned in ("PySide", "PyQt", "tkinter", "Tkinter"):
        assert banned not in src, f"核心 scanner.py 不应出现 {banned}"
    assert hasattr(scanner, "warm_up_socket")


# --- M2：连续扫描 50 次不崩 -------------------------------------------------
def test_scan_subnet_50_times_no_crash(monkeypatch):
    monkeypatch.setattr(scanner, "_probe_host",
                        _fake_probe({"192.168.1.1": FtpScanResult(
                            host="192.168.1.1", port=2121, banner="220 x")}))
    t0 = time.monotonic()
    for _ in range(50):
        results = scan_subnet("192.168.1.0/30", workers=4)
        assert len(results) == 1 and results[0].host == "192.168.1.1"
    dt = time.monotonic() - t0
    assert dt < 5.0, f"50 次 fake 扫描用了 {dt:.2f}s，超过宽松上限 5s"


def test_scan_with_cache_50_times_no_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(scanner, "_probe_host",
                        _fake_probe({"127.0.0.1": FtpScanResult(
                            host="127.0.0.1", port=2121, banner="220 x")}))
    cache = ScanCache(cache_file=tmp_path / "scan.json")
    t0 = time.monotonic()
    for _ in range(50):
        results = scan_with_cache("127.0.0.1/32", cache, ports=(2121,),
                                  workers=4)
        assert len(results) == 1 and results[0].host == "127.0.0.1"
    dt = time.monotonic() - t0
    assert dt < 5.0, f"50 次带缓存 fake 扫描用了 {dt:.2f}s，超过宽松上限 5s"


# --- M9：第二次扫描先回传缓存结果 -------------------------------------------
def test_cache_second_scan_returns_cached_first(monkeypatch, tmp_path):
    calls = []          # (host, ports) 按调用顺序
    batches = []        # on_result 收到的每批
    base = {"192.168.1.1": FtpScanResult(host="192.168.1.1", port=2121,
                                         banner="220 cached"),
            "192.168.1.2": FtpScanResult(host="192.168.1.2", port=2121,
                                         banner="220 new")}

    def _probe(host, ports, tcp_timeout):
        calls.append((host, ports))
        r = base.get(host)
        if r is None:
            return None
        return FtpScanResult(host=r.host, port=ports[0], banner=r.banner)

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    cache = ScanCache(cache_file=tmp_path / "scan.json")
    cache.put(FtpScanResult(host="192.168.1.1", port=2121, banner="220 cached"))

    results = scan_with_cache("192.168.1.0/30", cache, ports=(2121, 21),
                              workers=4,
                              on_result=lambda b: batches.append(list(b)))
    assert {r.host for r in results} == {"192.168.1.1", "192.168.1.2"}
    # 阶段一先于阶段二：第一次探针就是单端口确认缓存条目
    assert calls[0] == ("192.168.1.1", (2121,))
    # 第一批回传的就是缓存确认结果（不是等全扫完才一起回）
    assert batches and [r.host for r in batches[0]] == ["192.168.1.1"]
    assert len(cache.get_fresh()) == 2  # 新设备也写回缓存


# --- P2-16：阶段一取消立即返回已确认的部分结果 ------------------------------
def test_phase1_cancel_returns_confirmed_immediately(monkeypatch, tmp_path):
    cache = ScanCache(cache_file=tmp_path / "scan.json")
    for i in range(1, 9):
        cache.put(FtpScanResult(host=f"192.168.1.{i}", port=2121,
                                banner="220 x"))
    batches = []

    def _probe(host, ports, tcp_timeout):
        if host == "192.168.1.1":
            return FtpScanResult(host=host, port=ports[0], banner="220 x")
        time.sleep(2.0)  # 其余 7 条每条慢 2 秒：旧 ex.map 要等 ~2 秒才返回
        return FtpScanResult(host=host, port=ports[0], banner="220 x")

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    cancel_event = threading.Event()
    threading.Timer(0.3, cancel_event.set).start()
    t0 = time.monotonic()
    results = scan_with_cache("192.168.1.0/30", cache, ports=(2121,),
                              workers=8, cancel_event=cancel_event,
                              on_result=lambda b: batches.extend(b))
    dt = time.monotonic() - t0
    assert dt < 1.5, f"取消后 {dt:.2f}s 才返回，阶段一没有立即响应取消"
    # 已确认的不丢：瞬间探完的 .1 在结果里，也已回传
    assert [r.host for r in results] == ["192.168.1.1"]
    assert [r.host for r in batches] == ["192.168.1.1"]


def test_phase1_cancel_before_start_probes_nothing(monkeypatch, tmp_path):
    calls = []

    def _probe(host, ports, tcp_timeout):
        calls.append(host)
        return FtpScanResult(host=host, port=ports[0], banner="220 x")

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    cache = ScanCache(cache_file=tmp_path / "scan.json")
    cache.put(FtpScanResult(host="192.168.1.1", port=2121, banner="220 x"))
    cancel_event = threading.Event()
    cancel_event.set()  # 开始前已取消
    t0 = time.monotonic()
    results = scan_with_cache("192.168.1.0/30", cache, ports=(2121,),
                              workers=4, cancel_event=cancel_event)
    assert time.monotonic() - t0 < 0.5
    assert results == []
    assert calls == []
