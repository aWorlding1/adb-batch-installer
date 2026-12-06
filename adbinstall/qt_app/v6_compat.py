"""v6 Qt 侧兼容层：断网续跑 / APK 组 / 仪表盘 / 扫描去重 / 设备历史 /
并发自动调 / 预设导入导出预览 / 历史备注 / 文件 SHA-256 与渠道推断 /
CI 状态检查。

核心层已落地（core/resume.py、core/apk_groups.py、core/dashboard.py、
core/scan_dedup.py、core/device_history.py、core/concurrency.py、
core/groups.py::ensure_groups），这里按核心实际的函数名、字段名、签名
调用；核心暂无 preview_bundle（core/bundle.py 只有 export/import），
预览走本地只读 JSON 解析。本地回退存储全部放在设置目录（settings.json
旁），与核心同文件、同格式，损坏时隔离、不静默丢数据。

本模块不 import core_adapter（避免循环依赖），只在函数内按需 import。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 通用：设置目录与 JSON 存储
# ---------------------------------------------------------------------------

def settings_dir() -> Path:
    try:
        from adbinstall.config import default_settings_dir
        return Path(default_settings_dir())
    except Exception:
        return Path.home() / ".config" / "AdbBatchInstaller"


def history_path() -> Path:
    try:
        from .core_adapter import _history_path
        return Path(_history_path())
    except Exception:
        return settings_dir() / "history.json"


def _load_json(path: Path, default):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return raw if isinstance(raw, (dict, list)) else default
    except FileNotFoundError:
        return default
    except Exception as exc:
        # 损坏隔离：旧文件改名保留，返回默认值（与核心 history/presets 同款口径）
        try:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            dest = Path(path).with_name(f"{Path(path).stem}.corrupt.{stamp}.json")
            Path(path).replace(dest)
            log.warning("v6 存储损坏（%s），已隔离为 %s 并恢复空数据", exc, dest)
        except OSError:
            pass
        return default


def _save_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _try_core(module: str, name: str):
    """按任务书契约 import 核心函数；没有返回 None（调用方走本地顶上）。"""
    try:
        mod = __import__(f"adbinstall.core.{module}", fromlist=[name])
        return getattr(mod, name)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# M1：断网/断电续跑快照（resume_snapshot.json，history.json 同目录）
# ---------------------------------------------------------------------------

# 核心快照 state 取值（core/resume.py 定死）：pending/done/failed/skipped。
# UI 侧用 InstallStatus 名（PENDING/SUCCESS/...）进，全部在这里归一化。
_SNAPSHOT_STATE_MAP = {
    "PENDING": "pending", "RUNNING": "pending",
    "SUCCESS": "done", "PUSHED": "done",
    "FAILED": "failed", "UNVERIFIED": "failed",
    "SKIPPED": "skipped",
    "pending": "pending", "done": "done",
    "failed": "failed", "skipped": "skipped",
}

_SECRET_HINTS = ("password", "passwd", "pairing_code", "pair_code",
                 "secret", "token", "auth")


def map_status_to_snapshot_state(status) -> str:
    """InstallStatus 名/值或核心 state 名 -> 核心快照 state。"""
    if hasattr(status, "name"):
        status = status.name
    elif hasattr(status, "value"):
        status = status.value
    s = str(status or "").strip()
    for cand in (s, s.upper(), s.lower()):
        if cand in _SNAPSHOT_STATE_MAP:
            return _SNAPSHOT_STATE_MAP[cand]
    return "pending"


def _clean_snapshot_options(options) -> dict:
    """快照 options：只留白名单类 json-safe 标量，密码/配对码类键一律丢掉。"""
    if options is None:
        return {}
    if hasattr(options, "__dataclass_fields__"):
        from dataclasses import asdict
        try:
            raw = asdict(options)
        except Exception:
            raw = {}
    elif isinstance(options, dict):
        raw = dict(options)
    else:
        return {}
    out = {}
    for k, v in raw.items():
        kl = str(k).lower()
        if any(h in kl for h in _SECRET_HINTS):
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
    return out


def _normalize_snapshot_tasks(tasks: list[dict]) -> list[dict]:
    out = []
    for t in (tasks or []):
        t = dict(t or {})
        t["state"] = map_status_to_snapshot_state(t.get("state", "pending"))
        t["mode"] = str(t.get("mode") or "adb").lower()
        out.append(t)
    return out


def resume_snapshot_path() -> Path:
    return history_path().parent / "resume_snapshot.json"


def load_resume_snapshot() -> dict | None:
    fn = _try_core("resume", "load_snapshot")
    if fn is not None:
        try:
            return fn(resume_snapshot_path())
        except Exception:
            pass
    data = _load_json(resume_snapshot_path(), None)
    return data if isinstance(data, dict) else None


def pending_count(snapshot: dict | None) -> int:
    if not isinstance(snapshot, dict):
        return 0
    fn = _try_core("resume", "pending_count")
    if fn is not None:
        try:
            return int(fn(snapshot))
        except Exception:
            pass
    return sum(1 for t in (snapshot.get("tasks") or [])
               if str((t or {}).get("state", "")).lower() == "pending")


def write_resume_snapshot(tasks: list[dict], options: dict | None = None) -> Path:
    """tasks: [{"key","device_id","device_label","apk_path","package",
    "mode","state","attempts"}]；state 可传 InstallStatus 名（PENDING/
    SUCCESS/...）或核心 state 名（pending/done/...），这里统一归一化为
    核心格式（小写 pending/done/failed/skipped，created_at ISO 8601）。
    key 为 InstallTask.id。快照里不含密码。"""
    from datetime import datetime
    snap = {"version": 1, "created_at": datetime.now().isoformat(timespec="seconds"),
            "options": _clean_snapshot_options(options),
            "tasks": _normalize_snapshot_tasks(tasks)}
    path = resume_snapshot_path()
    fn = _try_core("resume", "save_snapshot")
    if fn is not None:
        try:
            fn(path, snap)
            return path
        except Exception:
            pass
    _save_json(path, snap)
    return path


def update_resume_task_state(key: str, state: str, attempts: int | None = None) -> None:
    """任务到达终态即更新快照（崩溃时正在跑的仍是 pending）。state 可传
    InstallStatus 名或核心 state 名。"""
    state = map_status_to_snapshot_state(state)
    snap = load_resume_snapshot()
    if not isinstance(snap, dict):
        return
    fn = _try_core("resume", "mark_task_state")
    if fn is not None:
        try:
            if fn(snap, key, state, attempts):
                save = _try_core("resume", "save_snapshot")
                if save is not None:
                    save(resume_snapshot_path(), snap)
                    return
        except Exception:
            pass
    for t in snap.get("tasks") or []:
        if t.get("key") == key:
            t["state"] = state
            if attempts is not None:
                t["attempts"] = attempts
    _save_json(resume_snapshot_path(), snap)


def clear_resume_snapshot() -> None:
    try:
        resume_snapshot_path().unlink(missing_ok=True)
    except OSError:
        pass


def resume_task_key(device_id: str, apk_path: str) -> str:
    """Qt 侧续跑确认行的内部键（仅用于行与任务的对应，不写进快照；
    快照 key 是 InstallTask.id）。"""
    return f"{device_id}|{apk_path}"


# ---------------------------------------------------------------------------
# M5：APK 组（apk_groups.json，预设旁）
# ---------------------------------------------------------------------------

def apk_groups_path() -> Path:
    return settings_dir() / "apk_groups.json"


def _apk_groups_local() -> dict:
    """本地读 apk_groups.json，返回 {组名: [{"path","package"}]}（与核心
    core/apk_groups.py 同文件格式）。"""
    data = _load_json(apk_groups_path(), {})
    if not isinstance(data, dict):
        return {}
    groups = data.get("groups", data)
    if not isinstance(groups, dict):
        return {}
    out: dict[str, list[dict]] = {}
    for name, val in groups.items():
        if not isinstance(name, str) or not name.strip():
            continue
        entries = val.get("apks", []) if isinstance(val, dict) else val
        apks = []
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and e.get("path"):
                apks.append({"path": str(e["path"]),
                             "package": e.get("package") or None})
            elif isinstance(e, str) and e:
                apks.append({"path": e, "package": None})
        out[name] = apks
    return out


def _save_apk_groups_local(groups: dict) -> None:
    _save_json(apk_groups_path(),
               {"version": 1,
                "groups": {name: {"apks": apks}
                           for name, apks in groups.items()}})


def list_apk_groups() -> list[str]:
    """核心 list_groups 返回 [{"name","apks":[...]}]（按组名排序），
    Qt 侧只用组名列表。"""
    fn = _try_core("apk_groups", "list_groups")
    if fn is not None:
        try:
            return [str(g.get("name", ""))
                    for g in (fn(apk_groups_path()) or [])
                    if isinstance(g, dict) and g.get("name")]
        except Exception:
            pass
    return sorted(_apk_groups_local().keys())


def create_apk_group(name: str) -> bool:
    name = (name or "").strip()
    if not name:
        return False
    fn = _try_core("apk_groups", "create_group")
    if fn is not None:
        try:
            return bool(fn(apk_groups_path(), name))
        except Exception:
            pass
    data = _apk_groups_local()
    if name in data:
        return False
    data[name] = []
    _save_apk_groups_local(data)
    return True


def delete_apk_group(name: str) -> bool:
    fn = _try_core("apk_groups", "delete_group")
    if fn is not None:
        try:
            return bool(fn(apk_groups_path(), name))
        except Exception:
            pass
    data = _apk_groups_local()
    if name not in data:
        return False
    del data[name]
    _save_apk_groups_local(data)
    return True


def rename_apk_group(old: str, new: str) -> bool:
    new = (new or "").strip()
    if not new or old == new:
        return False
    fn = _try_core("apk_groups", "rename_group")
    if fn is not None:
        try:
            return bool(fn(apk_groups_path(), old, new))
        except Exception:
            pass
    data = _apk_groups_local()
    if old not in data or new in data:
        return False
    data[new] = data.pop(old)
    _save_apk_groups_local(data)
    return True


def group_apk_paths(group: str) -> list[str]:
    fn = _try_core("apk_groups", "list_groups")
    if fn is not None:
        try:
            for g in (fn(apk_groups_path()) or []):
                if isinstance(g, dict) and g.get("name") == group:
                    return [str(a.get("path", ""))
                            for a in (g.get("apks") or [])
                            if isinstance(a, dict) and a.get("path")]
            return []
        except Exception:
            pass
    return [str(a.get("path", ""))
            for a in (_apk_groups_local().get(group) or [])
            if isinstance(a, dict) and a.get("path")]


def add_apk_to_group(group: str, apk_path: str) -> bool:
    fn = _try_core("apk_groups", "add_apk_to_group")
    if fn is not None:
        try:
            return bool(fn(apk_groups_path(), group, apk_path))
        except Exception:
            pass
    group = str(group or "").strip()
    apk_path = str(apk_path or "").strip()
    if not group or not apk_path:
        return False
    data = _apk_groups_local()
    entries = data.setdefault(group, [])  # 核心语义：组不存在时自动建组
    if any(e.get("path") == apk_path for e in entries):
        return False
    entries.append({"path": apk_path, "package": None})
    _save_apk_groups_local(data)
    return True


def remove_apk_from_group(group: str, apk_path: str) -> bool:
    fn = _try_core("apk_groups", "remove_apk_from_group")
    if fn is not None:
        try:
            return bool(fn(apk_groups_path(), group, apk_path))
        except Exception:
            pass
    data = _apk_groups_local()
    entries = data.get(group)
    if entries is None:
        return False
    kept = [e for e in entries if e.get("path") != apk_path]
    if len(kept) == len(entries):
        return False
    data[group] = kept
    _save_apk_groups_local(data)
    return True


def resolve_group_files(group: str, search_dirs: list | None = None) -> list[dict]:
    """返回 [{"path","package","found"}]；文件挪走的 found=False，界面标红，
    不静默跳过。核心版先看存的路径，不在了按包名在 search_dirs 里找
    （文件换文件夹也能找到）。"""
    fn = _try_core("apk_groups", "resolve_group_files")
    if fn is not None:
        try:
            return list(fn(apk_groups_path(), group, search_dirs or []))
        except Exception:
            pass
    out = []
    for a in (_apk_groups_local().get(group) or []):
        p = str(a.get("path", ""))
        found = bool(p) and Path(p).is_file()
        if not found and search_dirs:
            # 只按文件名在给定目录里找同名文件（不按包名猜，避免错配）
            for d in search_dirs:
                cand = Path(d) / Path(p).name
                if cand.is_file():
                    p, found = str(cand), True
                    break
        out.append({"path": p, "package": a.get("package") or "",
                    "found": found})
    return out


# ---------------------------------------------------------------------------
# 设备分组：新 P1-1 —— 调 set_device_groups 前先建组
# ---------------------------------------------------------------------------

def ensure_device_groups(names: list[str]) -> list[str]:
    """对未定义的分组名先建组，返回规范化后的名列表。优先调核心
    core/groups.py::ensure_groups，核心没落地时用 add_group 逐个建。"""
    names = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not names:
        return []
    fn = _try_core("groups", "ensure_groups")
    if fn is not None:
        try:
            from .core_adapter import settings as _settings
            return list(fn(_settings._core, names))
        except Exception:
            pass
    from .core_adapter import settings as _settings
    from adbinstall.core import groups as _groups
    if _settings._core is None:
        return names
    defined = list(_groups.list_groups(_settings._core))
    out = []
    for n in names:
        canon = _groups.normalize_name(n)
        if canon not in defined and not _groups.add_group(_settings._core, canon):
            continue
        if canon not in defined:
            defined.append(canon)
        out.append(canon)
    _settings.save()
    return out


# ---------------------------------------------------------------------------
# M6：统计仪表盘
# ---------------------------------------------------------------------------

def compute_stats(runs: list[dict]) -> dict:
    """核心 core/dashboard.py::compute_stats 契约；核心没落地时本地算
    （只读 history.json 的记录，同一份算法）。"""
    fn = _try_core("dashboard", "compute_stats")
    if fn is not None:
        try:
            return dict(fn(runs))
        except Exception:
            pass
    total = 0
    success = 0
    apk_counts: dict[str, int] = {}
    dev_counts: dict[str, int] = {}
    daily: dict[str, dict] = {}
    for r in runs or []:
        tasks = r.get("tasks") or []
        for t in tasks or []:
            total += 1
            st = str((t or {}).get("status", "")).upper()
            if st == "SUCCESS":
                success += 1
            pkg = str((t or {}).get("package") or (t or {}).get("apk") or "")
            if pkg:
                apk_counts[pkg] = apk_counts.get(pkg, 0) + 1
            dev = str((t or {}).get("device_name") or (t or {}).get("device_id") or "")
            if dev:
                dev_counts[dev] = dev_counts.get(dev, 0) + 1
        started = r.get("started_at")
        day = ""
        if isinstance(started, (int, float)) and started:
            day = time.strftime("%Y-%m-%d", time.localtime(started))
        elif isinstance(started, str) and len(started) >= 10:
            day = started[:10]
        if day:
            d = daily.setdefault(day, {"date": day, "total": 0, "success": 0})
            d["total"] += len(tasks)
            d["success"] += sum(1 for t in tasks
                                if str((t or {}).get("status", "")).upper() == "SUCCESS")
    # 近 30 天：只含 30 天内的数据（核心口径：今天起往前 29 天）
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 29 * 86400))
    daily_30d = [daily[k] for k in sorted(daily) if k >= cutoff]
    top_apks = [{"package": k, "count": v}
                for k, v in sorted(apk_counts.items(), key=lambda kv: -kv[1])[:10]]
    top_devices = [{"device": k, "count": v}
                   for k, v in sorted(dev_counts.items(), key=lambda kv: -kv[1])[:10]]
    return {"total_installs": total,
            "success_rate": (success / total if total else 0.0),
            "top_apks": top_apks, "top_devices": top_devices,
            "daily_30d": daily_30d}


# ---------------------------------------------------------------------------
# M7：扫描去重（双 IP 合并，只在指纹一致时合并）
# ---------------------------------------------------------------------------

def _scan_fingerprint(entry: dict) -> str | None:
    """指纹（核心 core/scan_dedup.fingerprint_from_probe 口径）：身份字段
    （matched_device_id / device_id / serial / remark，取第一个非空）
    + 规整化后的 banner；身份字段一个都取不到返回 None（不合并，宁可
    两行，不可错并）。banner 为空不影响，身份本身已足够区分。"""
    identity = ""
    for field in ("matched_device_id", "device_id", "serial", "remark"):
        value = entry.get(field)
        if value:
            identity = str(value).strip()
            break
    if not identity:
        return None
    banner = str(entry.get("banner") or "").strip().lower()
    return f"{identity}|{banner}"


def merge_scan_results(devices: list[dict]) -> list[dict]:
    """核心 core/scan_dedup.py::merge_scan_results 契约；核心没落地时
    本地按同一指纹规则合并。合并行带 ips: [两个 IP 都可见] 与 merged:
    True；指纹不一致或取不到的两行不合并（不加 ips 键）。"""
    fn = _try_core("scan_dedup", "merge_scan_results")
    if fn is not None:
        try:
            return list(fn(devices))
        except Exception:
            pass
    merged: list[dict] = []
    by_fp: dict[str, dict] = {}
    for entry in devices or []:
        entry = dict(entry)
        fp = _scan_fingerprint(entry)
        host = str(entry.get("host") or "")
        if fp is None:
            merged.append(entry)
            continue
        if fp not in by_fp:
            entry["ips"] = [host] if host else []
            entry["merged"] = True
            by_fp[fp] = entry
            merged.append(entry)
            continue
        row = by_fp[fp]
        if host and host not in row.get("ips", []):
            row.setdefault("ips", []).append(host)
        # 两个端口都保留可见
        ports = row.setdefault("ports", [row.get("port")])
        if entry.get("port") and entry["port"] not in ports:
            ports.append(entry["port"])
    return merged


# ---------------------------------------------------------------------------
# S4：设备上下线历史（device_history.json，设置目录旁）
# ---------------------------------------------------------------------------

def device_history_path() -> Path:
    # 与核心 core/device_history.py 同文件：device_events.json，
    # 事件列表 [{"device_id","event","at"}]（at 为 epoch 秒）。
    return settings_dir() / "device_events.json"


def record_device_event(device_id: str, online: bool) -> None:
    """记一次上下线（只在状态翻转时由调用方调，不逐次刷新记）。"""
    if not device_id:
        return
    fn = _try_core("device_history", "record_event")
    if fn is not None:
        try:
            fn(device_history_path(), device_id,
               "online" if online else "offline")
            return
        except Exception:
            pass
    data = _load_json(device_history_path(), {})
    events = []
    if isinstance(data, dict):
        events = data.get("events") or []
    if not isinstance(events, list):
        events = []
    events.append({"device_id": device_id,
                   "event": "online" if online else "offline",
                   "at": time.time()})
    try:
        _save_json(device_history_path(),
                   {"version": 1, "events": events[-2000:]})
    except OSError:
        pass


def recent_events(device_id: str, limit: int = 10) -> list[dict]:
    """该设备最近 limit 次上下线（时间升序，最新的在最后），
    每项 {"device_id","event","at"}。"""
    fn = _try_core("device_history", "recent_events")
    if fn is not None:
        try:
            return list(fn(device_history_path(), device_id, limit=limit))
        except Exception:
            pass
    data = _load_json(device_history_path(), {})
    events = []
    if isinstance(data, dict):
        events = data.get("events") or []
    if not isinstance(events, list):
        return []
    events = [e for e in events
              if isinstance(e, dict) and e.get("device_id") == device_id]
    return list(events[-max(0, int(limit)):] if limit > 0 else [])


def is_unstable(device_id: str) -> bool:
    """总掉线：最近 10 次事件里掉线 ≥4 次（核心 core/device_history 口径）。"""
    fn = _try_core("device_history", "is_unstable")
    if fn is not None:
        try:
            return bool(fn(device_history_path(), device_id))
        except Exception:
            pass
    events = recent_events(device_id, limit=10)
    return sum(1 for e in events if e.get("event") == "offline") >= 4


# ---------------------------------------------------------------------------
# S5：钉住已知设备（known_devices.json：id -> {"last_ip", "last_seen"}）
# ---------------------------------------------------------------------------

def known_devices_path() -> Path:
    return settings_dir() / "known_devices.json"


def known_device_ids() -> set[str]:
    data = _load_json(known_devices_path(), {})
    return set(data.keys()) if isinstance(data, dict) else set()


def detect_ip_changes(devices: list) -> list[dict]:
    """只读比较：本次设备 IP 与上次记录的是否不同（不写盘）。
    返回 [{"device_id","old_ip","new_ip"}]。写盘由 record_known_devices 做。"""
    data = _load_json(known_devices_path(), {})
    if not isinstance(data, dict):
        data = {}
    changes = []
    for d in devices or []:
        if isinstance(d, dict):
            did = str(d.get("key") or d.get("id") or "")
            ip = str(d.get("host") or d.get("wifi_ip") or "")
        else:
            did = str(getattr(d, "id", "") or "")
            ip = str(getattr(d, "wifi_ip", "") or "")
        if not did or not ip:
            continue
        old_ip = str((data.get(did) or {}).get("last_ip") or "")
        if old_ip and ip != old_ip:
            changes.append({"device_id": did, "old_ip": old_ip, "new_ip": ip})
    return changes


def record_known_devices(devices: list) -> list[dict]:
    """记下本次扫到的设备；返回 IP 变化 [{"device_id","old_ip","new_ip"}]
    （按设备 id/备注认出同一台，IP 变了要提示，不当新设备）。"""
    data = _load_json(known_devices_path(), {})
    if not isinstance(data, dict):
        data = {}
    changes = []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for d in devices or []:
        if isinstance(d, dict):
            did = str(d.get("key") or d.get("id") or "")
            ip = str(d.get("host") or d.get("wifi_ip") or "")
        else:
            did = str(getattr(d, "id", "") or "")
            ip = str(getattr(d, "wifi_ip", "") or "")
        if not did:
            continue
        prev = data.get(did) or {}
        old_ip = str(prev.get("last_ip") or "")
        if ip and old_ip and ip != old_ip:
            changes.append({"device_id": did, "old_ip": old_ip, "new_ip": ip})
        data[did] = {"last_ip": ip, "last_seen": now}
    try:
        _save_json(known_devices_path(), data)
    except OSError:
        pass
    return changes


# ---------------------------------------------------------------------------
# S5/P1-2：预设导出导入（调核心 core/bundle.py）
# ---------------------------------------------------------------------------

def preview_bundle(path) -> dict:
    """核心 core/bundle.py 暂无 preview_bundle（只有 export/import），
    预览走本地只读 JSON 解析：{"presets": [名...], "history_runs": int,
    "errors": [...]}。"""
    fn = _try_core("bundle", "preview_bundle")
    if fn is not None:
        try:
            return dict(fn(path))
        except Exception as exc:
            return {"presets": [], "history_runs": 0, "errors": [str(exc)]}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:
        return {"presets": [], "history_runs": 0,
                "errors": [f"导入文件损坏：不是有效的 JSON（{exc}）"]}
    if not isinstance(raw, dict) or raw.get("format") != "adb-installer-bundle":
        return {"presets": [], "history_runs": 0,
                "errors": ["导入文件损坏：不是 ADB 批量安装工具的预设/历史导出文件"]}
    presets = raw.get("presets", {})
    history = raw.get("history", [])
    return {"presets": sorted(presets.keys()) if isinstance(presets, dict) else [],
            "history_runs": len(history) if isinstance(history, list) else 0,
            "errors": []}


def export_presets_bundle(path) -> Path:
    from adbinstall.core.bundle import export_bundle
    from .core_adapter import _history_store, _preset_store
    presets = _preset_store().load()
    runs = _history_store().list_runs(limit=1000)
    return export_bundle(path, presets=presets, history_runs=runs, settings=None)


def import_presets_bundle(path) -> dict:
    from adbinstall.core.bundle import import_bundle
    from .core_adapter import _history_store, _preset_store
    return import_bundle(path, preset_store=_preset_store(),
                         history_store=_history_store())


# ---------------------------------------------------------------------------
# M8：并发自动调
# ---------------------------------------------------------------------------

def suggest_concurrency(online_count: int, avg_seconds: float | None,
                        current: int, max_allowed: int, mode: str) -> tuple[int, str]:
    """核心 core/concurrency.py::suggest_concurrency 契约；核心没落地时
    本地按同一规则小步调（每次 ±1，上限守设置值），返回 (建议值, 原因字符串)。
    规则：手动模式不调；目标 = min(在线数, 上限)，平均耗时 >60 秒目标再 -1；
    每次只朝目标走一步。"""
    fn = _try_core("concurrency", "suggest_concurrency")
    if fn is not None:
        try:
            return fn(online_count, avg_seconds, current, max_allowed, mode)
        except Exception:
            pass
    try:
        current = int(current)
    except (TypeError, ValueError):
        current = 1
    try:
        max_allowed = int(max_allowed)
    except (TypeError, ValueError):
        max_allowed = current
    if max_allowed < 1:
        max_allowed = 1
    if current < 1:
        current = 1
    if str(mode or "").strip().lower() != "auto":
        return current, "手动模式，未调整并发"
    if current > max_allowed:
        return max_allowed, f"当前并发 {current} 超过上限 {max_allowed}，降至上限"
    try:
        online = int(online_count or 0)
    except (TypeError, ValueError):
        online = 0
    if online <= 0:
        return current, "无在线设备，未调整并发"
    try:
        avg = float(avg_seconds) if avg_seconds is not None else 0.0
    except (TypeError, ValueError):
        avg = 0.0
    desired = min(online, max_allowed)
    if avg > 60.0:
        desired = max(1, desired - 1)
    if desired > current:
        return current + 1, (
            f"在线设备 {online} 台，高于当前并发 {current}"
            + (f"，历史平均耗时 {avg:.0f} 秒/任务仍在可接受范围" if avg else "")
            + f"，并发 +1 到 {current + 1}")
    if desired < current:
        reason = f"在线设备 {online} 台，低于当前并发 {current}"
        if avg > 60.0:
            reason += f"，且历史平均耗时 {avg:.0f} 秒/任务偏慢"
        return current - 1, reason + f"，并发 -1 到 {current - 1}"
    return current, (
        f"在线设备 {online} 台，当前并发 {current} 已合适"
        + (f"（历史平均耗时 {avg:.0f} 秒/任务）" if avg else "")
        + "，未调整")


def history_avg_seconds(runs: list[dict]) -> float | None:
    """从历史记录算平均每次安装耗时（秒），没有历史返回 None。"""
    total_time = 0.0
    total_tasks = 0
    for r in runs or []:
        try:
            dur = float(r.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        n = len(r.get("tasks") or [])
        if dur > 0 and n > 0:
            total_time += dur
            total_tasks += n
    if total_tasks == 0:
        return None
    return total_time / total_tasks


# ---------------------------------------------------------------------------
# S10：APK 文件 SHA-256 与渠道推断
# ---------------------------------------------------------------------------

def file_sha256(path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


_CHANNEL_MARKERS = [
    ("应用宝", "应用宝"), ("yyb", "应用宝"), ("tencent", "应用宝"),
    ("华为", "华为应用市场"), ("huawei", "华为应用市场"), ("appgallery", "华为应用市场"),
    ("小米", "小米应用商店"), ("xiaomi", "小米应用商店"), ("miui", "小米应用商店"),
    ("oppo", "OPPO 软件商店"), ("vivo", "vivo 应用商店"),
    ("百度", "百度手机助手"), ("360", "360 手机助手"), ("豌豆荚", "豌豆荚"),
    ("官网", "官网包"), ("official", "官网包"), ("guanwang", "官网包"),
    ("googleplay", "Google Play"), ("play", "Google Play"),
]


def infer_channel(path, apk=None) -> str:
    """渠道推断：优先用核心解析结果的 channel 字段；没有时从文件名推断；
    推断不出写“未知渠道”，不猜。"""
    if apk is not None:
        ch = getattr(apk, "channel", None)
        if ch and str(ch) != "未知渠道":
            return str(ch)
    name = str(path or "").lower()
    for marker, label in _CHANNEL_MARKERS:
        if marker in name:
            return label
    return "未知渠道"


# ---------------------------------------------------------------------------
# S8：历史备注（history_notes.json，键 = started_at|ended_at|mode）
# ---------------------------------------------------------------------------

def history_notes_path() -> Path:
    return settings_dir() / "history_notes.json"


def history_note_key(rec: dict) -> str:
    return f"{rec.get('started_at', '')}|{rec.get('ended_at', '')}|{rec.get('mode', '')}"


def get_history_note(rec: dict) -> str:
    data = _load_json(history_notes_path(), {})
    if not isinstance(data, dict):
        return ""
    return str(data.get(history_note_key(rec), "") or "")


def set_history_note(rec: dict, note: str) -> None:
    data = _load_json(history_notes_path(), {})
    if not isinstance(data, dict):
        data = {}
    key = history_note_key(rec)
    note = (note or "").strip()
    if note:
        data[key] = note
    else:
        data.pop(key, None)
    _save_json(history_notes_path(), data)


# ---------------------------------------------------------------------------
# 新 P2-16：CI 状态 + 版本三处一致（__init__.py / assets/version_info.txt /
# adb_installer.spec 头注释）
# ---------------------------------------------------------------------------

def ci_status() -> dict:
    """返回 {"ci_workflow_exists", "versions", "consistent", "detail"}。
    CI 状态只做本地静态检查（工作流文件在不在、版本号三处一致否），
    不调 GitHub API（离线可用）；在线状态见 AboutDialog 的更新检查。"""
    root = Path(__file__).resolve().parents[2]
    ci_file = root / ".github" / "workflows" / "ci.yml"
    versions: dict[str, str | None] = {}
    try:
        from adbinstall import __version__ as _ver
        versions["__init__.py"] = str(_ver)
    except Exception:
        versions["__init__.py"] = None
    ver_txt = root / "assets" / "version_info.txt"
    v = None
    try:
        m = re.search(r"(\d+\.\d+\.\d+)", ver_txt.read_text(encoding="utf-8"))
        v = m.group(1) if m else None
    except OSError:
        v = None
    versions["assets/version_info.txt"] = v
    spec = root / "adb_installer.spec"
    v2 = None
    try:
        m = re.search(r"(\d+\.\d+\.\d+)", spec.read_text(encoding="utf-8")[:2000])
        v2 = m.group(1) if m else None
    except OSError:
        v2 = None
    versions["adb_installer.spec"] = v2
    known = [x for x in versions.values() if x]
    consistent = len(set(known)) <= 1 and len(known) == 3
    detail = ("CI 工作流在仓库里" if ci_file.is_file() else "CI 工作流不在仓库里") + "；"
    if consistent:
        detail += f"版本号三处一致（{known[0] if known else '未知'}）"
    else:
        detail += "版本号三处不一致：" + "、".join(
            f"{k}={val or '未知'}" for k, val in versions.items())
    return {"ci_workflow_exists": ci_file.is_file(), "versions": versions,
            "consistent": bool(consistent), "detail": detail}
