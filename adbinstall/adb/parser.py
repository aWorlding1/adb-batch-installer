"""adb 输出解析：纯函数，无 IO。"""
from __future__ import annotations

import re

from ..models import DeviceStatus, MdnsDevice

_GETPROP_RE = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$")


def parse_devices(output: str) -> list[tuple[str, DeviceStatus]]:
    """解析 `adb devices`。返回 [(id, status)]，含 unauthorized/offline。"""
    out = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        dev_id, state = parts[0], parts[1].lower()
        if state == "device":
            status = DeviceStatus.ONLINE
        elif state == "unauthorized":
            status = DeviceStatus.UNAUTHORIZED
        elif state == "offline":
            status = DeviceStatus.OFFLINE
        else:
            status = DeviceStatus.UNKNOWN
        out.append((dev_id, status))
    return out


def parse_getprop(output: str) -> dict[str, str]:
    """解析一次全量 `adb shell getprop` 的输出。"""
    props: dict[str, str] = {}
    for line in output.splitlines():
        m = _GETPROP_RE.match(line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def parse_ip_addr(output: str) -> list[str]:
    """从 `ip -f inet addr show` 输出提取去重后的 IPv4 列表。"""
    ips: list[str] = []
    for m in re.finditer(r"inet\s+(\d+\.\d+\.\d+\.\d+)/\d+", output):
        ip = m.group(1)
        if ip not in ips and not ip.startswith("127."):
            ips.append(ip)
    return ips


def parse_install_output(exit_code: int, stdout: str, stderr: str) -> tuple[bool, str]:
    """成功判定：退出码 0 且输出含 Success；Failure 行优先于 stdout。"""
    combined = (stdout + "\n" + stderr).strip()
    if "Failure [" in combined:
        return False, combined
    if exit_code == 0 and "Success" in combined:
        return True, combined
    return False, combined


def parse_dumpsys_version(output: str) -> tuple[str | None, int | None]:
    """在 Python 里解析 dumpsys package 全文（不用 shell 管道）。"""
    vn = re.search(r"versionName=(\S+)", output)
    vc = re.search(r"versionCode=(\d+)", output)
    return (vn.group(1) if vn else None,
            int(vc.group(1)) if vc else None)


def parse_mdns_services(output: str) -> list[MdnsDevice]:
    """解析 `adb mdns services`。

    从右向左锚定：最后一段是 IP:端口，倒数第二段是服务类型，
    其余全部是实例名（实例名可含空格）。
    """
    devices: list[MdnsDevice] = []
    for line in output.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        # 跳过标题行（没有 IP:端口尾巴）
        addr = parts[-1]
        m = re.match(r"^(\d+\.\d+\.\d+\.\d+):(\d+)$", addr)
        if not m:
            continue
        service_type = parts[-2].rstrip(".")
        instance = " ".join(parts[:-2])
        instance = re.sub(r"\._adb.*$", "", instance).strip()
        devices.append(MdnsDevice(instance_name=instance,
                                  service_type=service_type,
                                  host=m.group(1), port=int(m.group(2))))
    return devices


def parse_df_free_space(output: str) -> int | None:
    """解析 `df /data` 输出，返回 Available 列的字节数（1K-blocks 单位）。

    典型输出：
        Filesystem     1K-blocks    Used Available Use% Mounted on
        /dev/block/dm-...  123456  100000     23456  81% /data
    列顺序按表头定位；找不到 /data 行或解析失败返回 None。
    """
    lines = [ln.split() for ln in (output or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    header = lines[0]
    try:
        avail_idx = next(i for i, c in enumerate(header) if c.lower().startswith("avail"))
    except StopIteration:
        avail_idx = 3  # 常见布局的第 4 列
    for row in lines[1:]:
        if not row or row[-1] != "/data":
            continue
        if len(row) <= avail_idx:
            return None
        try:
            return int(row[avail_idx]) * 1024
        except ValueError:
            return None
    return None


def parse_battery_level(output: str) -> int | None:
    """解析 `dumpsys battery` 输出的 level 行，返回 0~100 的电量百分比。

    典型输出含 `  level: 87`；找不到或越界返回 None（不拦安装）。
    """
    m = re.search(r"(?m)^\s*level:\s*(\d+)\s*$", output or "")
    if not m:
        return None
    try:
        level = int(m.group(1))
    except ValueError:
        return None
    return level if 0 <= level <= 100 else None


def parse_monkey_output(output: str) -> bool:
    return "Events injected: 1" in output
