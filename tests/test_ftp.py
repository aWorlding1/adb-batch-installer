"""FTP 客户端 + 扫描器测试：本地 socket 假 FTP 服务。

假 FTP 服务支持：USER/PASS、SYST、NOOP、TYPE、PASV、SIZE、REST、
STOR、RNFR/RNTO、DELE、CWD、MKD、QUIT。
"""
import socket
import threading
import time

import pytest

from adbinstall.errors import TransferOutcomeUncertain
from adbinstall.ftp.client import FtpConnection
from adbinstall.ftp.scanner import scan_subnet
from adbinstall.models import FtpEndpoint


class FakeFtpServer(threading.Thread):
    def __init__(self, host="127.0.0.1", port=0, require_auth=False,
                 support_rest=True, support_size=True, wrong_size=False):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.require_auth = require_auth
        self.support_rest = support_rest
        self.support_size = support_size
        self.wrong_size = wrong_size
        self.files: dict[str, bytes] = {}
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
                    if self.require_auth and arg != "secret":
                        f.write(b"530 Login incorrect\r\n")
                    else:
                        f.write(b"230 Logged in\r\n")
                elif cmd == "SYST":
                    f.write(b"215 UNIX Type: L8\r\n")
                elif cmd == "NOOP":
                    f.write(b"200 OK\r\n")
                elif cmd == "TYPE":
                    f.write(b"200 Type set\r\n")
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
                        n = len(self.files[arg])
                        if self.wrong_size:
                            n += 1
                        f.write(f"213 {n}\r\n".encode())
                elif cmd == "REST":
                    if not self.support_rest:
                        f.write(b"502 REST not supported\r\n")
                    else:
                        rest = int(arg)
                        f.write(b"350 Restarting\r\n")
                elif cmd == "STOR":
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


@pytest.fixture()
def ftp_server():
    srv = FakeFtpServer(port=0)  # 临时端口，避免多测试抢 2121
    srv.start()
    yield srv
    srv.stop()


def _conn(srv, **kw):
    ep = FtpEndpoint(host="127.0.0.1", port=srv.port, **kw)
    return FtpConnection(ep)


def test_upload_tmp_rename_and_size(ftp_server, tmp_path):
    local = tmp_path / "app.apk"
    local.write_bytes(b"A" * 100000)
    conn = _conn(ftp_server)
    conn.connect()
    seen = []
    name = conn.upload(str(local), "app.apk",
                       progress_cb=lambda s, t: seen.append((s, t)))
    assert name == "app.apk"  # 只返回 str 远程名，不是 tuple
    assert isinstance(name, str)
    assert ftp_server.files["app.apk"] == b"A" * 100000
    assert "app.apk.part" not in ftp_server.files  # 临时文件已改名
    assert seen and seen[-1] == (100000, 100000)  # 真实字节进度到 100%
    conn.close()


def test_upload_resume(ftp_server, tmp_path):
    local = tmp_path / "app.apk"
    data = bytes(range(256)) * 400  # 102400 字节
    local.write_bytes(data)
    ftp_server.files["app.apk.part"] = data[:60000]  # 已传一半
    conn = _conn(ftp_server)
    conn.connect()
    conn.upload(str(local), "app.apk")
    assert ftp_server.files["app.apk"] == data  # 续传后完整
    conn.close()


def test_upload_no_rest_falls_back(ftp_server, tmp_path):
    srv = FakeFtpServer(port=0, support_rest=False)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"B" * 5000)
        conn = _conn(srv)
        conn.connect()
        conn.upload(str(local), "app.apk")
        assert srv.files["app.apk"] == b"B" * 5000
        conn.close()
    finally:
        srv.stop()


def test_upload_size_mismatch_is_uncertain(tmp_path):
    srv = FakeFtpServer(port=0, wrong_size=True)
    srv.start()
    try:
        local = tmp_path / "app.apk"
        local.write_bytes(b"C" * 3000)
        conn = _conn(srv)
        conn.connect()
        with pytest.raises(TransferOutcomeUncertain):
            conn.upload(str(local), "app.apk")
        conn.close()
    finally:
        srv.stop()


def test_test_connection_ok(ftp_server):
    conn = _conn(ftp_server)
    ok, msg = conn.test_connection()
    assert ok
    assert "连接正常" in msg


def test_test_connection_refused():
    ep = FtpEndpoint(host="127.0.0.1", port=59999)
    conn = FtpConnection(ep)
    ok, msg = conn.test_connection()
    assert not ok
    assert "没开" in msg or "超时" in msg


# --- 扫描器 ---------------------------------------------------------------
def test_scanner_finds_local_ftp(ftp_server):
    results = scan_subnet("127.0.0.1/32", ports=(ftp_server.port,), workers=4)
    assert len(results) == 1
    assert results[0].host == "127.0.0.1"
    assert results[0].port == ftp_server.port
    assert results[0].banner.startswith("220")
    assert results[0].auth_required is False


def test_scanner_auth_required_flag():
    srv = FakeFtpServer(port=0, require_auth=True)
    srv.start()
    try:
        results = scan_subnet("127.0.0.1/32", ports=(srv.port,), workers=4)
        assert len(results) == 1
        assert results[0].auth_required is True  # 530 仍记为 FTP 设备
    finally:
        srv.stop()


def test_scanner_dedup_and_cancel(ftp_server):
    seen_batches = []
    results = scan_subnet("127.0.0.1/32", ports=(ftp_server.port,), workers=4,
                          on_result=lambda b: seen_batches.append(b))
    assert len(results) == 1
    assert len({r.key for r in results}) == 1
    # 取消：预先置位 -> 0 结果
    cancel = threading.Event()
    cancel.set()
    results2 = scan_subnet("127.0.0.0/24", ports=(ftp_server.port,), workers=8,
                           cancel_event=cancel)
    assert results2 == []


def test_scanner_254_addresses_fast(ftp_server):
    t0 = time.monotonic()
    results = scan_subnet("127.0.0.0/24", ports=(ftp_server.port,), workers=64)
    dt = time.monotonic() - t0
    assert results and results[0].host == "127.0.0.1"
    assert dt < 8, f"254 地址扫描用了 {dt:.1f}s，超过 8s 上限"


def test_scanner_matches_adb_device(ftp_server):
    from adbinstall.models import DeviceInfo
    dev = DeviceInfo(id="192.168.1.10:5555", wifi_ip="127.0.0.1", model="Pixel 8")
    results = scan_subnet("127.0.0.1/32", ports=(ftp_server.port,), workers=4,
                          adb_devices=[dev])
    assert results[0].matched_device_id == "192.168.1.10:5555"
