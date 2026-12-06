"""v6 M7：扫描去重升级——同一台设备双频 WiFi 两个 IP 时按指纹合并成一行。

指纹 = FTP banner + 可取的身份字段（matched_device_id / 设备 id /
备注 / 序列号）。身份字段一个都取不到时 fingerprint_from_probe 返回
None——宁可两行，不可错并（v5 S8 红线：指纹不一致时不合并）。

注意：banner 本身不能当身份——同一款 FTP 服务端（同一款 MT 管理器）
在不同手机上的 banner 完全相同，只凭 banner 合并会把两台手机并成一台。
所以 banner 只是指纹的一部分，必须配一个身份字段才算数。

merge_scan_results 只操作 dict（扫描器在返回前把 FtpScanResult 转成
dict 再转回，见 ftp/scanner._merge_scan_results）。合并后保留 ips 列表，
两个 IP 都可见；指纹不一致或为 None 时不合并，原样返回。
"""
from __future__ import annotations

import hashlib

# 指纹里可用的身份字段（按优先级）。
_IDENTITY_FIELDS = ("matched_device_id", "device_id", "serial", "remark")


def fingerprint_from_probe(probe: dict) -> str | None:
    """从一次探针结果算设备指纹；取不到身份字段返回 None（不合并）。

    probe：dict，至少含 banner（可空）与下列身份字段之一：
    matched_device_id（扫描时按 IP 关联到的 ADB 设备）、device_id、
    serial、remark。banner 会规整化（去空白、转小写）后参与指纹，
    但 banner 为空也不影响——身份字段本身已足够区分。
    """
    if not isinstance(probe, dict):
        return None
    identity = ""
    for field in _IDENTITY_FIELDS:
        value = probe.get(field)
        if value:
            identity = str(value).strip()
            break
    if not identity:
        return None
    banner = str(probe.get("banner") or "").strip().lower()
    raw = f"{identity}|{banner}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def merge_scan_results(devices: list[dict]) -> list[dict]:
    """按指纹合并扫描结果：指纹一致且非 None 才合并成一行。

    合并后保留 ips: [...]（该设备全部 IP 都可见），其余字段取第一行的；
    另加 "merged": True 标记合并行。指纹不一致或为 None 时不合并，
    原样返回（不加 ips 键）。输入列表不改动，返回新列表。
    """
    groups: dict[str, dict] = {}
    out: list[dict] = []
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        fp = fingerprint_from_probe(dev)
        if fp is None:
            out.append(dict(dev))
            continue
        if fp not in groups:
            merged = dict(dev)
            merged["ips"] = [str(dev.get("host") or "")]
            merged["merged"] = True
            groups[fp] = merged
            out.append(merged)
        else:
            merged = groups[fp]
            host = str(dev.get("host") or "")
            if host and host not in merged["ips"]:
                merged["ips"].append(host)
            # 合并行也保留全部端口（同一设备两个 IP 可能端口不同）。
            ports = merged.setdefault("ports", [dev.get("port")])
            port = dev.get("port")
            if port is not None and port not in ports:
                ports.append(port)
    return out


def detect_ip_changes(known: list[dict], current: list[dict]) -> dict:
    """v6 S5：按备注/指纹认出换了 IP 的已知设备。

    known：缓存/设置里的已知设备（每项含 host 与 remark/matched_device_id
    等身份字段）；current：本次扫描结果。返回 {稳定键: {"from": 旧 IP,
    "to": 新 IP}}，只含 IP 变了的设备；没变的、认不出的不返回。
    供 UI 显示“柜台-03 的 IP 从 .101 变成了 .107”。
    """
    by_identity: dict[str, str] = {}
    for dev in known or []:
        if not isinstance(dev, dict):
            continue
        identity = ""
        for field in _IDENTITY_FIELDS:
            value = dev.get(field)
            if value:
                identity = str(value).strip()
                break
        host = str(dev.get("host") or "")
        if identity and host:
            by_identity[identity] = host
    changes: dict[str, dict] = {}
    for dev in current or []:
        if not isinstance(dev, dict):
            continue
        identity = ""
        for field in _IDENTITY_FIELDS:
            value = dev.get(field)
            if value:
                identity = str(value).strip()
                break
        host = str(dev.get("host") or "")
        old = by_identity.get(identity) if identity else None
        if old and host and old != host:
            changes[identity] = {"from": old, "to": host}
    return changes


def pin_known_devices(results: list[dict], known: list[dict]) -> list[dict]:
    """v6 S5：扫描结果“钉住”已知设备——缓存里的设备置顶并标 known: True。

    results：本次扫描结果（dict 列表）；known：缓存里的已知设备
    （dict 列表，含 host 与身份字段）。匹配键：备注/序列号/设备 id，
    其次按 host 精确匹配。已知设备排前面（保持本次扫描顺序），新设备
    排后面；换 IP 被认出的设备额外带 ip_changed: {"from", "to"}。
    输入列表不改动，返回新列表（每项是原 dict 的副本）。
    """
    known_hosts = {str(d.get("host") or "") for d in known or []
                   if isinstance(d, dict)}
    known_identities = set()
    for d in known or []:
        if not isinstance(d, dict):
            continue
        for field in _IDENTITY_FIELDS:
            value = d.get(field)
            if value:
                known_identities.add(str(value).strip())
    changes = detect_ip_changes(known, results)
    change_by_host = {v["to"]: v for v in changes.values()}
    pinned: list[dict] = []
    fresh: list[dict] = []
    for dev in results:
        if not isinstance(dev, dict):
            continue
        row = dict(dev)
        host = str(dev.get("host") or "")
        identity = ""
        for field in _IDENTITY_FIELDS:
            value = dev.get(field)
            if value:
                identity = str(value).strip()
                break
        is_known = bool(host and host in known_hosts) or bool(
            identity and identity in known_identities)
        if is_known:
            row["known"] = True
            if host in change_by_host:
                row["ip_changed"] = dict(change_by_host[host])
            pinned.append(row)
        else:
            row["known"] = False
            fresh.append(row)
    return pinned + fresh
