# -*- coding: utf-8 -*-
"""v6 M10：扫描回归——CLI 一路 + 核心一路，各连续扫 50 次，0 段错误。

CLI 一路：subprocess 跑 ``run.py --selftest-scan 50``，按退出码判定
（段错误时进程直接死，返回码为负）；核心一路：真实线程池 + fake 探针，
50 次 scan_subnet + 50 次 scan_with_cache，每次都断言结果正确。
耗时断言：不比 v5 慢 10% 以上——基线为
tests/test_v5_core.py::test_p2_5_cli_scan_50_times_no_crash（50 次、
fake 探针，约 1.09 秒），本测试上限取 1.1 倍 ≈ 1.20 秒。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from adbinstall.ftp import scanner
from adbinstall.ftp.scanner import (
    FtpScanResult, ScanCache, scan_subnet, scan_with_cache)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_m10_cli_selftest_scan_50_times_no_crash():
    """CLI 一路：run.py --selftest-scan 50，退出码 0 且打印 OK。"""
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, "run.py", "--selftest-scan", "50"],
        cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=120,
        env=env)
    # 段错误时进程直接死，returncode 为负（-11），不是 0。
    assert proc.returncode == 0, (
        f"自测扫描进程异常退出（returncode={proc.returncode}）："
        f"{proc.stdout[-500:]} {proc.stderr[-500:]}")
    assert "OK" in proc.stdout


def test_m10_core_scan_50_times_no_crash_and_not_slower(monkeypatch, tmp_path):
    """核心一路：真实线程池 + fake 探针，50 次 scan_subnet +
    50 次 scan_with_cache，结果每次都对，耗时 < 1.20 秒。

    基线：tests/test_v5_core.py::test_p2_5_cli_scan_50_times_no_crash
    （同款 fake 探针，50 次约 1.09 秒）；上限取基线的 1.1 倍。
    """
    monkeypatch.setattr(scanner, "local_ip", lambda: None)

    def _probe(host, ports, tcp_timeout):
        if host == "192.168.1.1":
            return FtpScanResult(host=host, port=2121, banner="ready",
                                 auth_required=False)
        return None

    monkeypatch.setattr(scanner, "_probe_host", _probe)
    start = time.monotonic()
    for _ in range(50):
        results = scan_subnet("192.168.1.0/30", workers=2)
        assert len(results) == 1 and results[0].host == "192.168.1.1"
    cache = ScanCache(tmp_path / "scan.json")
    for _ in range(50):
        results = scan_with_cache("192.168.1.0/30", cache, workers=2)
        assert len(results) == 1 and results[0].host == "192.168.1.1"
    elapsed = time.monotonic() - start
    assert elapsed < 1.20, f"50 次扫描耗时 {elapsed:.2f} 秒，超过基线 1.09 秒的 1.1 倍"
