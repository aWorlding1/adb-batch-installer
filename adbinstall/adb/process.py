"""adb 进程封装：本包唯一允许 import subprocess 的地方。

规则：参数一律列表传参；流式读 stdout/stderr（防管道死锁）；
超时分级：通用 30s / 安装上限 600s（实际值见 adaptive_install_timeout）/
配对 60s；取消先 terminate 再 kill（Windows 补 taskkill /T /F）；
超时与取消分属不同异常。
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass

from ..errors import AdbCancelledError, AdbTimeoutError
from ..logging_setup import get_logger

log = get_logger(__name__)

TIMEOUT_GENERAL = 30.0
# v5 M5：安装超时上限（不再是唯一值）。实际超时由
# adb.installer.adaptive_install_timeout() 按 APK 大小/连接类型/倍率
# 动态算出，绝不超过本值；小 APK 只等 60 秒左右，不再全批等 300 秒。
TIMEOUT_INSTALL = 600.0
TIMEOUT_INSTALL_CAP = TIMEOUT_INSTALL
TIMEOUT_PAIR = 60.0
TIMEOUT_CONNECT = 30.0


@dataclass
class AdbResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def combined(self) -> str:
        return (self.stdout + "\n" + self.stderr).strip()


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5)
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def run_adb(adb_path: str, args: list[str], timeout: float = TIMEOUT_GENERAL,
            cancel: threading.Event | None = None,
            on_line=None, stdin_text: str | None = None,
            prompt_callback=None) -> AdbResult:
    """运行一次 adb。

    on_line(line, stream): 流式回调，stream 为 'stdout'/'stderr'。
    prompt_callback(proc, line): 读到配对提示时由调用方写 stdin（pair 流程用）。
    超时抛 AdbTimeoutError；取消抛 AdbCancelledError。
    """
    cmd = [adb_path, *args]
    # P1-15：Windows 下不弹控制台窗口（CREATE_NO_WINDOW）
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if (stdin_text is not None or prompt_callback) else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=creationflags)
    out_lines: list[str] = []
    err_lines: list[str] = []
    lock = threading.Lock()

    def _reader(stream, sink, tag):
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                with lock:
                    sink.append(line)
                if on_line:
                    try:
                        on_line(line, tag)
                    except Exception:  # noqa: BLE001
                        pass
                # P1-5：配对提示可能出现在 stderr，stdout 与 stderr 都监听
                if prompt_callback and tag in ("stdout", "stderr"):
                    try:
                        prompt_callback(proc, line)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    t_out = threading.Thread(target=_reader, args=(proc.stdout, out_lines, "stdout"),
                             daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, err_lines, "stderr"),
                             daemon=True)
    t_out.start()
    t_err.start()

    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write((stdin_text + "\n").encode("utf-8"))
            proc.stdin.flush()
        except Exception:  # noqa: BLE001
            pass

    deadline = time.monotonic() + timeout
    cancelled = False
    timed_out = False
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        if time.monotonic() > deadline:
            timed_out = True
            break
        time.sleep(0.05)
    if cancelled or timed_out:
        _kill_tree(proc)
        t_out.join(timeout=2)
        t_err.join(timeout=2)
        combined = "\n".join(out_lines + err_lines)
        if cancelled:
            raise AdbCancelledError("已取消", raw_output=combined)
        raise AdbTimeoutError(f"adb 调用超时（{timeout:g}s）：{' '.join(args[:3])}",
                              raw_output=combined)
    # P2-3：进程已退出也要等读线程把管道消费完再返回，否则 raw_output 缺尾巴。
    # 正常退出等 5s；取消/超时后管道已随杀进程关闭，等 2s 即可。
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return AdbResult(exit_code=proc.returncode,
                     stdout="\n".join(out_lines), stderr="\n".join(err_lines))
