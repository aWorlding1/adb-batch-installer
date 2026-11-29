"""mDNS 发现：调 adb mdns services 并解析（从右向左锚定，B16）。"""
from __future__ import annotations

import threading

from ..models import MdnsDevice
from . import parser
from .process import TIMEOUT_GENERAL, run_adb


def discover_mdns(adb_path: str, cancel: threading.Event | None = None,
                  timeout: float = TIMEOUT_GENERAL) -> list[MdnsDevice]:
    res = run_adb(adb_path, ["mdns", "services"], timeout=timeout, cancel=cancel)
    if res.exit_code != 0:
        return []
    return parser.parse_mdns_services(res.stdout)


def group_by_instance(devices: list[MdnsDevice]) -> dict[str, list[MdnsDevice]]:
    """同一实例名的配对/连接服务合并为一组。"""
    groups: dict[str, list[MdnsDevice]] = {}
    for d in devices:
        groups.setdefault(d.instance_name or d.host, []).append(d)
    return groups
