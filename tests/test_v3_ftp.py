"""v3 FTP 回归：P0-1 改名丢包、P0-2 SIZE 不可用、P1-16 随机临时名、
P2-12 REST <n> 探测、S8 远程目录浏览、S12 限速、P1-18 测试连接验可写。
本地 socket 假 FTP 服务（带可配置的“坏服务端”行为）。"""
import socket
import threading
import time

import pytest

from adbinstall.core.ftp_engine import FtpPushEngine
from adbinstall.errors import FtpError, TransferOutcomeUncertain
from adbinstall.ftp.client import FtpConnection
from adbinstall.models import (DeviceInfo, FtpEndpoint, InstallMode,
                               InstallStatus, InstallTask, ApkInfo)


class FakeFtpServer(threading.Thread):
    """支持 USER/PASS、SYST、NOOP、TYPE、PASV、SIZE、REST、STOR、RNFR/RNTO、
    DELE、CWD、MKD、NLST、QUIT；MLSD 固定 502（测 NLST 回落）。"""

    def __init__(self, host="127.0.0.1", port=0, support_size=True,
                 wrong_size=False, rest0_reject=False, rename_fail=False,
                 reject_overwrite=False, stor_fail=False):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.support_size = support_size
        self.wrong_size = wrong_size
        self.rest0_reject = rest0_reject
        self.rename_fail = rename_fail
        self.reject_overwrite = reject_overwrite
        self.stor_fail = stor_fail
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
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
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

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
                self.commands.append(f"{cmd} {arg}".strip())
                if cmd == "USER":
                    f.write(b"331 Need password\r\n")
                elif cmd == "PASS":
                    f.write(b"230 Logged in\r\n")
                elif cmd in ("SYST", "NOOP", "TYPE", "CWD", "MKD"):
                    f.write(b"200 OK\r\n")
                elif cmd == "MLSD":
                    f.write(b"502 MLSD not supported\r\n")
                elif cmd == "NLST":
                    f.write(b"150 Listing\r\n")
                    # 数据连接：NLST 也要走 PASV，先占一个（测试里先发 PASV）
                    ds, _ = data_sock.accept()
                    data_sock.close()
                    ds.sendall(b"app.apk\r\nsubdir\r\n")
                    ds.close()
                    f.write(b"226 Done\r\n")
                elif cmd == "PASV":
                    ls = socket.socket()
                    ls.bind((self.host, 0))
                    ls.listen(1)
                    ls.settimeout(10)
                    p = ls.getsockname()[1]
                    data_sock = ls
                    f.write(f"227 Entering Passive Mode (127,0,0,1,{p >> 8},{p & 0xFF})\r\n".encode())
                elif cmd == "SIZE":
                    if not self.support_size or arg not in self.files:
                        f.write(b"550 Not found\r\n")
                    else:
                        n = len(self.files[arg]) + (1 if self.wrong_size else 0)
                        f.write(f"213 {n}\r\n".encode())
                elif cmd == "REST":
                    if self.rest0_reject and arg == "0":
                        f.write(b"502 REST 0 not supported\r\n")
                    else:
                        rest = int(arg)
                        f.write(b"350 Restarting\r\n")
                elif cmd == "STOR":
                    if self.stor_fail:
                        f.write(b"550 Permission denied\r\n")
                        continue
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
                    old = self.files.get(arg, b"")
                    self.files[arg] = old[:rest] + data if rest else data
                    rest = 0
                    f.write(b"226 Transfer complete\r\n")
                elif cmd == "RNFR":
                    rename_from = arg
                    f.write(b"350 Ready\r\n")
                elif cmd == "RNTO":
                    if self.rename_fail:
                        f.write(b"550 Rename failed\r\n")
                    elif self.reject_overwrite and arg in self.files:
                        f.write(b"550 Target exists\r\n")
                    else:
                        if rename_from in self.files:
                            self.files[arg] = self.files.pop(rename_from)
                        f.write(b"250 Renamed\r\n")
                elif cmd == "DELE":
                    self.files.pop(arg, None)
                    f.write(b"250 Deleted\r\n")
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


@pytest.fixture()
def srv():
    s = FakeFtpServer(port=0)
    s.start()
    yield s
    s.stop()


def _conn(s, **kw):
    return FtpConnection(FtpEndpoint(host="127.0.0.1", port=s.port, **kw))


# --- P0-1：改名失败时正式文件必须还在 --------------------------------------
def test_rename_failure_keeps_final_file(srv, tmp_path):
    local = tmp_path / "app.apk"
    local.write_bytes(b"N" * 5000)
    srv.files["app.apk"] = b"O" * 4000  # 设备上已有的旧文件
    bad = FakeFtpServer(port=0, rename_fail=True)
    bad.start()
    try:
        bad.files["app.apk"] = b"O" * 4000
        conn = _conn(bad)
        conn.connect()
        with pytest.raises(FtpError):
            conn.upload(str(local), "app.apk")
        # 正式文件还在，内容是旧的；不是“两边都没有”
        assert bad.files["app.apk"] == b"O" * 4000
        conn.close()
    finally:
        bad.stop()


def test_second_push_overwrites_via_backup(srv, tmp_path):
    # 服务端拒绝覆盖式改名：第二次推送仍要成功，且最终文件是新内容
    s2 = FakeFtpServer(port=0, reject_overwrite=True)
    s2.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"A" * 3000)
        conn = _conn(s2)
        conn.connect()
        conn.upload(str(local), "app.apk")
        assert s2.files["app.apk"] == b"A" * 3000
        local.write_bytes(b"B" * 3000)
        conn.upload(str(local), "app.apk")
        assert s2.files["app.apk"] == b"B" * 3000
        assert not [k for k in s2.files if ".bak-" in k]  # 备份已删干净
        conn.close()
    finally:
        s2.stop()


# --- P0-2：SIZE 不可用 -> 未校验，不报“已送达” -----------------------------
def test_size_unavailable_is_uncertain(tmp_path):
    s = FakeFtpServer(port=0, support_size=False)
    s.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"C" * 3000)
        conn = _conn(s)
        conn.connect()
        with pytest.raises(TransferOutcomeUncertain):
            conn.upload(str(local), "app.apk")
        conn.close()
    finally:
        s.stop()


def test_engine_marks_size_unavailable_unverified_not_pushed(tmp_path):
    s = FakeFtpServer(port=0, support_size=False)
    s.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"C" * 3000)
        dev = DeviceInfo(id="127.0.0.1:2121", ftp_endpoint_key="127.0.0.1:2121")
        apk = ApkInfo(path=str(local), file_name="app.apk", file_size=3000)
        ep = FtpEndpoint(host="127.0.0.1", port=s.port)
        engine = FtpPushEngine(endpoints={"127.0.0.1:2121": ep},
                               connection_factory=lambda _ep: _conn(s))
        tasks = [InstallTask(id="t1", device=dev, apk=apk, mode=InstallMode.FTP)]
        summary = engine.run(tasks)
        assert tasks[0].status == InstallStatus.UNVERIFIED
        assert "未校验" in tasks[0].message
        assert summary.pushed == 0
        assert summary.unverified == 1
    finally:
        s.stop()


# --- P1-16：临时名随机后缀；同任务固定后缀可续传 ---------------------------
def test_tmp_name_has_random_suffix(srv, tmp_path):
    local = tmp_path / "a.apk"
    local.write_bytes(b"X" * 2000)
    local2 = tmp_path / "b.apk"
    local2.write_bytes(b"Y" * 2000)
    conn = _conn(srv)
    conn.connect()
    conn.upload(str(local), "a.apk")
    conn.upload(str(local2), "b.apk")
    stors = [c for c in srv.commands if c.startswith("STOR")]
    assert len(stors) == 2
    assert stors[0] != stors[1]
    assert ".part-" in stors[0] and ".part-" in stors[1]
    assert "a.apk.part" not in srv.files and "b.apk.part" not in srv.files
    conn.close()


def test_resume_uses_same_tmp_suffix(srv, tmp_path):
    data = bytes(range(256)) * 40  # 10240 字节
    local = tmp_path / "app.apk"
    local.write_bytes(data)
    srv.files["app.apk.part-fixed1"] = data[:6000]
    conn = _conn(srv)
    conn.connect()
    conn.upload(str(local), "app.apk", tmp_suffix="fixed1")
    assert srv.files["app.apk"] == data
    conn.close()


# --- P2-12：REST 探测用 REST <n>，不用 REST 0 ------------------------------
def test_rest_probe_uses_offset_not_zero(tmp_path):
    s = FakeFtpServer(port=0, rest0_reject=True)
    s.start()
    try:
        data = bytes(range(256)) * 40
        local = tmp_path / "app.apk"
        local.write_bytes(data)
        s.files["app.apk.part-r1"] = data[:4000]
        conn = _conn(s)
        conn.connect()
        conn.upload(str(local), "app.apk", tmp_suffix="r1")
        assert s.files["app.apk"] == data  # 续传成功（REST 4000 被接受）
        rest_cmds = [c for c in s.commands if c.startswith("REST")]
        assert rest_cmds and all(c != "REST 0" for c in rest_cmds)
        assert "REST 4000" in rest_cmds
        conn.close()
    finally:
        s.stop()


# --- S8：远程目录浏览 -------------------------------------------------------
def test_list_remote_dir_via_nlst(srv):
    conn = _conn(srv)
    conn.connect()
    srv.files["app.apk"] = b"Z" * 100
    entries = conn.list_remote_dir()
    by_name = {e["name"]: e for e in entries}
    assert by_name["app.apk"]["size"] == 100
    assert by_name["app.apk"]["is_dir"] is False
    assert by_name["subdir"]["is_dir"] is True  # SIZE 取不到 -> 按目录处理
    conn.close()


# --- S12：FTP 限速 ----------------------------------------------------------
def test_upload_speed_limit(srv, tmp_path):
    local = tmp_path / "big.apk"
    local.write_bytes(b"L" * 120000)
    conn = _conn(srv)
    conn.connect()
    t0 = time.monotonic()
    conn.upload(str(local), "big.apk", speed_limit_bps=60 * 1024)
    dt = time.monotonic() - t0
    assert dt >= 1.5, f"限速 60KB/s 传 120KB 只用了 {dt:.2f}s，限速没生效"
    assert srv.files["big.apk"] == b"L" * 120000
    conn.close()


# --- P1-18：测试连接顺带 CWD + 验可写 ---------------------------------------
def test_test_connection_verifies_writable_dir(srv):
    conn = _conn(srv, remote_dir="/Download")
    ok, msg = conn.test_connection()
    assert ok
    assert "可写" in msg


def test_test_connection_unwritable_dir(tmp_path):
    s = FakeFtpServer(port=0, stor_fail=True)
    s.start()
    try:
        conn = _conn(s, remote_dir="/Download")
        ok, msg = conn.test_connection()
        assert not ok
        assert "不可写" in msg
    finally:
        s.stop()
