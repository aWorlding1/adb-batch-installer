"""通用小工具：大小/时长格式化、IP 与网段校验、去重、脱敏。"""
from __future__ import annotations

import ipaddress
import re

_IP_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_IP_PORT_RE = re.compile(
    r"^(?P<ip>(?:\d{1,3}\.){3}\d{1,3})(?::(?P<port>\d{1,5}))?$")


def format_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.2f} GB"


def format_duration(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    m, s = divmod(seconds, 60)
    return f"{int(m)} 分 {s:.0f} 秒"


def is_valid_ipv4(ip: str) -> bool:
    m = _IP_RE.match(ip or "")
    if not m:
        return False
    return all(0 <= int(g) <= 255 for g in m.groups())


def is_private_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


def parse_ip_port(text: str, default_port: int = 5555) -> tuple[str, int]:
    """解析 'IP' / 'IP:端口'，缺端口自动补默认端口。非法抛 ValueError。"""
    m = _IP_PORT_RE.match((text or "").strip())
    if not m or not is_valid_ipv4(m.group("ip")):
        raise ValueError("格式应为 IP:端口，如 192.168.1.10:5555")
    port = int(m.group("port")) if m.group("port") else default_port
    if not 1 <= port <= 65535:
        raise ValueError("端口应在 1–65535 之间")
    return m.group("ip"), port


def parse_subnet(text: str) -> list[str]:
    """解析网段写法，返回 .1–.254 的 IP 列表。

    支持：CIDR（192.168.101.0/24）、范围（192.168.101.1-255）、
    简写（192.168.101. / 192.168.101.x）。
    拒绝：公网网段、掩码小于 /16、非法地址。
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("网段不能为空")
    hosts: list[str] = []
    if "/" in text:
        try:
            net = ipaddress.IPv4Network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"网段格式如 192.168.101.0/24（{exc}）") from exc
        if net.prefixlen < 16:
            raise ValueError("掩码太小（小于 /16），拒绝扫描这么大的网段")
        if not (net.is_private or net.is_loopback):
            raise ValueError("只允许扫描私有网段（10/8、172.16/12、192.168/16），不扫描公网")
        hosts = [str(ip) for ip in net.hosts()]
    elif "-" in text:
        m = re.match(r"^(\d{1,3}\.\d{1,3}\.\d{1,3})\.(\d{1,3})-(\d{1,3})$", text)
        if not m:
            raise ValueError("范围写法如 192.168.101.1-255")
        base, start, end = m.group(1), int(m.group(2)), int(m.group(3))
        if not is_valid_ipv4(f"{base}.1") or not 1 <= start <= end <= 254:
            raise ValueError("范围应在 1–254 之间")
        if not is_private_ipv4(f"{base}.{start}"):
            raise ValueError("只允许扫描私有网段")
        hosts = [f"{base}.{i}" for i in range(start, end + 1)]
    else:
        m = re.match(r"^(\d{1,3}\.\d{1,3}\.\d{1,3})\.([xX*]?)$", text)
        if not m:
            raise ValueError("网段格式如 192.168.101.0/24")
        base = m.group(1)
        if not is_valid_ipv4(f"{base}.1") or not is_private_ipv4(f"{base}.1"):
            raise ValueError("只允许扫描私有网段（10/8、172.16/12、192.168/16）")
        hosts = [f"{base}.{i}" for i in range(1, 255)]
    return hosts


def dedup_case_insensitive(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "file")


def redact_secrets(text: str) -> str:
    """日志脱敏：密码、配对码不进日志。"""
    if not text:
        return text
    # 值模式停在空白/中英文标点处：否则 "password=abc，配对码 999999"
    # 里的 \S+ 会把“，配对码”也吞掉，只剩裸数字漏网。
    text = re.sub(r"(?i)(password\s*[:=]\s*)[^\s,，；;]+", r"\1******", text)
    text = re.sub(r"(?i)(pair(?:ing)?\s*code\s*[:=]\s*)\d+", r"\1******", text)
    # 中文同款：“配对码 999999”“密码：secret”同样不出日志/不出包。
    text = re.sub(r"(配对码\s*[:：=]?\s*)\d+", r"\1******", text)
    text = re.sub(r"(密码\s*[:：=]\s*)[^\s,，；;]+", r"\1******", text)
    return text
