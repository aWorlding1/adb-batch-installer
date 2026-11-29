"""adb parser / process 测试：假 adb 脚本测解析、超时、取消、杀进程。"""
import os
import subprocess
import sys
import threading
import time

import pytest

from adbinstall.adb import parser
from adbinstall.adb.process import run_adb
from adbinstall.errors import AdbCancelledError, AdbTimeoutError
from conftest import FAKE_ADB


@pytest.fixture()
def fake_adb(tmp_path):
    p = tmp_path / "adb"
    p.write_text(FAKE_ADB)
    p.chmod(0o755)
    return str(p)


def test_parse_devices_three_states():
    out = ("List of devices attached\n"
           "emulator-5554\tdevice\n"
           "R5C123ABC\tunauthorized\n"
           "OFFLINE1\toffline\n\n")
    devs = dict(parser.parse_devices(out))
    assert devs["emulator-5554"].value == "ONLINE"
    assert devs["R5C123ABC"].value == "UNAUTHORIZED"  # 未授权单独展示
    assert devs["OFFLINE1"].value == "OFFLINE"


def test_parse_getprop():
    out = ("[ro.product.model]: [Pixel 8]\n"
           "[ro.product.manufacturer]: [Google]\n"
           "[ro.build.version.sdk]: [34]\n"
           "[ro.build.version.release]: [14]\n")
    props = parser.parse_getprop(out)
    assert props["ro.product.model"] == "Pixel 8"
    assert props["ro.build.version.sdk"] == "34"


def test_parse_ip_addr_dedup():
    out = ("2: wlan0: <UP> inet 192.168.1.10/24\n"
           "3: wifi0: <UP> inet 192.168.1.10/24\n"
           "4: eth0: <UP> inet 10.0.0.5/24\n")
    assert parser.parse_ip_addr(out) == ["192.168.1.10", "10.0.0.5"]


def test_parse_install_success_and_failure():
    ok, _ = parser.parse_install_output(0, "Success", "")
    assert ok
    ok, _ = parser.parse_install_output(0, "Success", "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]")
    assert not ok  # stderr 的 Failure 优先于 stdout
    ok, _ = parser.parse_install_output(1, "", "Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]")
    assert not ok


def test_parse_mdns_instance_with_spaces():
    out = ("List of mdns services\n"
           "Xiaomi 14 Pro\t_adb-tls-connect._tcp.\t192.168.1.10:5555\n"
           "Xiaomi 14 Pro\t_adb-tls-pairing._tcp.\t192.168.1.10:37123\n")
    devs = parser.parse_mdns_services(out)
    assert len(devs) == 2
    assert devs[0].instance_name == "Xiaomi 14 Pro"  # 实例名含空格不错位
    assert devs[0].host == "192.168.1.10" and devs[0].port == 5555
    assert not devs[0].is_pairing
    assert devs[1].is_pairing


def test_parse_dumpsys_version():
    out = "versionCode=12345 targetSdk=34\n  versionName=8.0.55\n"
    vn, vc = parser.parse_dumpsys_version(out)
    assert vn == "8.0.55" and vc == 12345


def test_run_adb_devices(fake_adb):
    res = run_adb(fake_adb, ["devices"])
    assert res.exit_code == 0
    assert "emulator-5554" in res.stdout


def test_run_adb_list_args_with_spaces(fake_adb, tmp_path):
    # 列表传参：含空格路径不被错误切分
    spaced = tmp_path / "my apk dir"
    spaced.mkdir()
    res = run_adb(fake_adb, ["-s", "emulator-5554", "install", str(spaced / "OK.apk")])
    assert "Success" in res.stdout


def test_run_adb_timeout_is_not_cancel(fake_adb):
    with pytest.raises(AdbTimeoutError):
        run_adb(fake_adb, ["sleep"], timeout=0.5)


def test_run_adb_cancel_is_not_timeout(fake_adb):
    cancel = threading.Event()

    def _cancel():
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=_cancel, daemon=True).start()
    with pytest.raises(AdbCancelledError):
        run_adb(fake_adb, ["sleep"], timeout=30, cancel=cancel)


def test_run_adb_pair_prompt_then_code(fake_adb):
    # 读到提示再写码：假 adb 收到正确码才报成功
    code_written = threading.Event()

    def _prompt(proc, line):
        if "Enter pairing code" in line and not code_written.is_set():
            code_written.set()
            proc.stdin.write(b"123456\n")
            proc.stdin.flush()

    res = run_adb(fake_adb, ["pair", "192.168.1.10:37123"],
                  timeout=10, prompt_callback=_prompt)
    assert code_written.is_set()
    assert "Successfully paired" in res.stdout


def test_fake_adb_process_does_not_linger(fake_adb):
    run_adb(fake_adb, ["devices"])
    # 超时后进程应被杀掉，不留 sleep 进程
    with pytest.raises(AdbTimeoutError):
        run_adb(fake_adb, ["sleep"], timeout=0.5)
    time.sleep(0.2)
    out = subprocess.run(["pgrep", "-f", "fake_adb|adb.*sleep"], capture_output=True,
                         text=True).stdout
    assert "sleep" not in out
