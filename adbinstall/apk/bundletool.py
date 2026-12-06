"""bundletool 调用（M8）：分包（.apks/.xapk/.apkm）只能走 bundletool 装。

- 查找顺序：显式传入路径 > BUNDLETOOL_PATH 环境变量 > PATH 上的
  bundletool 可执行文件 > adb 所在目录旁的 bundletool / bundletool.jar
  （platform-tools 目录内或其父目录）。
- bundletool 是 jar 时用 `java -jar bundletool.jar install-apks`；
  是可执行文件时直接调 `bundletool install-apks`。
- 本机没有 bundletool 时绝不假装安装：返回失败，消息里写清缺什么、
  去哪里下载（含官方链接）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger(__name__)

BUNDLETOOL_DOWNLOAD_URL = "https://github.com/google/bundletool/releases"
BUNDLETOOL_LATEST_URL = "https://github.com/google/bundletool/releases/latest"
BUNDLETOOL_INSTALL_TIMEOUT = 300  # 与 adb install 超时一致


def missing_bundletool_message(file_name: str = "",
                               adb_path: str | None = None) -> str:
    """无 bundletool 时的失败消息：缺什么、去哪下、放哪、明确说没装。

    adb_path 已知时写清具体目标目录（adb 所在目录，即 platform-tools，
    或其父目录），而不是只说“adb 所在的目录旁”。
    """
    name = f"“{file_name}”" if file_name else "分包文件"
    if adb_path:
        adb_dir = str(Path(adb_path).expanduser().resolve().parent)
        dest = (f"下载后把 bundletool-*.jar（改名为 bundletool.jar）放到：\n"
                f"  {adb_dir}\n"
                f"（或它的父目录 {Path(adb_dir).parent}，或加入系统 PATH）")
    else:
        dest = ("下载后放到 adb 所在的 platform-tools 目录旁，"
                "或加入系统 PATH")
    return (
        f"{name}是分包格式，需要 bundletool 才能安装；"
        f"本机没有找到 bundletool，本次没有执行任何安装。\n"
        f"下载：{BUNDLETOOL_DOWNLOAD_URL}（下载最新版 bundletool-*.jar），"
        f"{dest}，然后重试。最新版直达：{BUNDLETOOL_LATEST_URL}"
    )


def find_bundletool(adb_path: str | None = None,
                    explicit: str | None = None) -> str | None:
    """返回可用的 bundletool 路径（jar 或可执行文件），找不到返回 None。"""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("BUNDLETOOL_PATH")
    if env:
        candidates.append(env)
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    which = shutil.which("bundletool")
    if which:
        return which
    jar_on_path = shutil.which("bundletool.jar")
    if jar_on_path:
        return jar_on_path
    # adb 所在目录旁：platform-tools/bundletool(.jar) 或其父目录
    if adb_path:
        adb_dir = Path(adb_path).expanduser().resolve().parent
        for base in (adb_dir, adb_dir.parent):
            for name in ("bundletool", "bundletool.jar"):
                cand = base / name
                if cand.is_file():
                    return str(cand)
    return None


def build_install_apks_command(bundletool: str, apks_path: str,
                               device_id: str,
                               adb_path: str | None = None) -> list[str]:
    """拼 bundletool install-apks 命令。jar 走 java -jar，可执行文件直接调。"""
    args = ["install-apks", f"--apks={apks_path}"]
    if device_id:
        args.append(f"--device-id={device_id}")
    if adb_path:
        args.append(f"--adb={adb_path}")
    if str(bundletool).lower().endswith(".jar"):
        return ["java", "-jar", str(bundletool), *args]
    return [str(bundletool), *args]


def install_split_apks(bundletool: str, apks_path: str, device_id: str,
                       adb_path: str | None = None,
                       timeout: float = BUNDLETOOL_INSTALL_TIMEOUT,
                       cancel: threading.Event | None = None,
                       on_line=None) -> tuple[bool, str, str]:
    """调 bundletool 装分包。返回 (ok, message, raw_output)。

    取消：开始前已取消直接返回失败；进行中取消则杀进程。
    超时：按 deadline 算，超时杀进程后返回失败（超时不算“装上了”）。
    流式：进程运行中每出一行就调一次 on_line，不再事后回放。
    """
    if cancel is not None and cancel.is_set():
        return False, "已取消（分包安装未开始）", ""
    cmd = build_install_apks_command(bundletool, apks_path, device_id, adb_path)
    log.info("bundletool 安装分包：%s", " ".join(cmd))
    # P2-9：Windows 下不弹控制台窗口（与 adb/process.py 同款）。
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True, errors="replace", bufsize=1,
                                creationflags=creationflags)
    except FileNotFoundError:
        return False, ("找不到 bundletool 或 java（bundletool 是 jar，需要先装 Java）。"
                       f"下载：{BUNDLETOOL_DOWNLOAD_URL}"), ""
    except OSError as exc:
        return False, f"启动 bundletool 失败：{exc}", ""
    raw_lines: list[str] = []
    raw_lock = threading.Lock()

    def _emit(line: str) -> None:
        with raw_lock:
            raw_lines.append(line)
        if on_line is not None:
            try:
                on_line(line.rstrip("\r\n"))
            except Exception:  # noqa: BLE001 - 回调异常不炸安装
                log.debug("bundletool on_line 回调异常（已忽略）")

    deadline = time.monotonic() + max(1.0, float(timeout))
    timed_out = False
    stdout = getattr(proc, "stdout", None)
    if stdout is not None:
        # 真流式：读线程逐行调 on_line；主线程只负责 deadline/取消/等退出。
        reader_done = threading.Event()

        def _reader() -> None:
            try:
                for line in iter(stdout.readline, ""):
                    if not line:
                        break
                    _emit(line)
            except Exception:  # noqa: BLE001 - 流断了按进程退出处理
                pass
            finally:
                reader_done.set()

        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()
        try:
            while True:
                poll = proc.poll() if hasattr(proc, "poll") else None
                if poll is not None:
                    break
                if cancel is not None and cancel.is_set():
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:  # noqa: BLE001
                        pass
                    reader_done.wait(timeout=2)
                    return False, "已取消（分包安装中途停止）", "".join(raw_lines)
                if time.monotonic() > deadline:
                    timed_out = True
                    break
                time.sleep(0.05)
        finally:
            if timed_out:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            # 进程已退出也要等读线程把管道消费完再算 raw，否则丢尾巴。
            reader_done.wait(timeout=2)
    else:
        # 兼容无 stdout 的进程桩（如测试 fake）：沿用 communicate 轮询，
        # 但同样按 deadline 算超时，不再是死参。
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    proc.kill()
                    proc.wait()
                    return False, "已取消（分包安装中途停止）", "".join(raw_lines)
                if time.monotonic() > deadline:
                    timed_out = True
                    break
                try:
                    _out, _err = proc.communicate(timeout=0.5)
                    if _out:
                        for line in _out.splitlines():
                            if line.strip():
                                _emit(line + "\n")
                    break
                except subprocess.TimeoutExpired:
                    continue
        except Exception as exc:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return False, f"bundletool 调用异常：{exc}", "".join(raw_lines)
        if timed_out:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
    raw = "".join(raw_lines)
    if timed_out:
        return False, (f"bundletool 安装超时（{float(timeout):g} 秒）："
                       "bundletool 长时间无响应，已终止进程，请重试或检查设备连接"), raw
    rc = getattr(proc, "returncode", None)
    if rc == 0:
        return True, "分包安装成功（bundletool）", raw
    tail = raw.strip().splitlines()[-1] if raw.strip() else ""
    msg = "分包安装失败（bundletool）" + (f"：{tail}" if tail else "")
    return False, msg, raw
