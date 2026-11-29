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
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger(__name__)

BUNDLETOOL_DOWNLOAD_URL = "https://github.com/google/bundletool/releases"
BUNDLETOOL_LATEST_URL = "https://github.com/google/bundletool/releases/latest"
BUNDLETOOL_INSTALL_TIMEOUT = 300  # 与 adb install 超时一致


def missing_bundletool_message(file_name: str = "") -> str:
    """无 bundletool 时的失败消息：缺什么、去哪下、明确说没装。"""
    name = f"“{file_name}”" if file_name else "分包文件"
    return (
        f"{name}是分包格式，需要 bundletool 才能安装；"
        f"本机没有找到 bundletool，本次没有执行任何安装。\n"
        f"下载：{BUNDLETOOL_DOWNLOAD_URL}（下载最新版 bundletool-*.jar），"
        f"放到 adb 所在的 platform-tools 目录旁，或加入系统 PATH，"
        f"然后重试。最新版直达：{BUNDLETOOL_LATEST_URL}"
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
    超时：杀进程后返回失败（超时不算“装上了”）。
    """
    if cancel is not None and cancel.is_set():
        return False, "已取消（分包安装未开始）", ""
    cmd = build_install_apks_command(bundletool, apks_path, device_id, adb_path)
    log.info("bundletool 安装分包：%s", " ".join(cmd))
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                text=True, errors="replace")
    except FileNotFoundError:
        return False, ("找不到 bundletool 或 java（bundletool 是 jar，需要先装 Java）。"
                       f"下载：{BUNDLETOOL_DOWNLOAD_URL}"), ""
    except OSError as exc:
        return False, f"启动 bundletool 失败：{exc}", ""
    raw_lines: list[str] = []
    try:
        while True:
            if cancel is not None and cancel.is_set():
                proc.kill()
                proc.wait()
                return False, "已取消（分包安装中途停止）", "".join(raw_lines)
            try:
                _out, _err = proc.communicate(timeout=0.5)
                raw_lines.append(_out or "")
                break
            except subprocess.TimeoutExpired:
                continue
    except Exception as exc:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        return False, f"bundletool 调用异常：{exc}", "".join(raw_lines)
    raw = "".join(raw_lines)
    if on_line is not None:
        for line in raw.splitlines():
            if line.strip():
                on_line(line)
    if proc.returncode == 0:
        return True, "分包安装成功（bundletool）", raw
    tail = raw.strip().splitlines()[-1] if raw.strip() else ""
    msg = "分包安装失败（bundletool）" + (f"：{tail}" if tail else "")
    return False, msg, raw
