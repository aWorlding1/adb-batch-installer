"""v6 S4：设备上下线历史——记一台设备最近的上下线时间，供 UI 判断
“这台是不是总掉线”。

存储文件 device_events.json，放在 history.json 同目录。
文件格式（version 1）：
{"version": 1, "events": [{"device_id": str, "event": "online"|"offline",
"at": <epoch 秒 float>}]}，按时间升序追加；每台设备最多保留最近
50 条，全文件最多 2000 条（写时顺带裁剪，防止无限增长）。
损坏的存储文件隔离为 device_events.corrupt.<时间戳>.json 后按空处理。

is_unstable：最近 10 次事件里掉线（offline）≥ 4 次算不稳定。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from ..logging_setup import get_logger

log = get_logger(__name__)

STORE_VERSION = 1
DEFAULT_FILENAME = "device_events.json"
_MAX_PER_DEVICE = 50
_MAX_TOTAL = 2000
_UNSTABLE_WINDOW = 10
_UNSTABLE_OFFLINE_MIN = 4


def _default_path() -> Path:
    from ..config import default_settings_dir
    return default_settings_dir() / DEFAULT_FILENAME


def _resolve_path(store_path) -> Path:
    return Path(store_path) if store_path else _default_path()


def _corrupt_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_" + "%04x" % (time.time_ns() % 0xFFFF)


def _load(store_path) -> list[dict]:
    path = _resolve_path(store_path)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("device_events.json 顶层不是对象")
        events = raw.get("events", [])
        if not isinstance(events, list):
            raise ValueError("device_events.json events 不是数组")
    except Exception as exc:  # noqa: BLE001
        stamp = _corrupt_stamp()
        corrupt = path.with_name(f"device_events.corrupt.{stamp}.json")
        try:
            path.replace(corrupt)
        except OSError:
            pass
        log.warning("device_events.json 损坏（%s），已隔离并恢复空记录", exc)
        return []
    out = []
    for e in events:
        if isinstance(e, dict) and e.get("device_id") and e.get("event"):
            try:
                at = float(e.get("at") or 0)
            except (TypeError, ValueError):
                continue
            out.append({"device_id": str(e["device_id"]),
                        "event": str(e["event"]), "at": at})
    return out


def _save(store_path, events: list[dict]) -> Path:
    path = _resolve_path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": STORE_VERSION, "events": events}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def record_event(store_path, device_id: str, event: str) -> bool:
    """记一次上下线事件。event 只能是 "online"/"offline"，其余返回 False。

    device_id 为空返回 False。成功返回 True。
    """
    device_id = str(device_id or "").strip()
    if not device_id or event not in ("online", "offline"):
        return False
    events = _load(store_path)
    events.append({"device_id": device_id, "event": event,
                   "at": time.time()})
    # 裁剪：每台设备最多留最近 50 条，全文件最多 2000 条。
    counts: dict[str, int] = {}
    kept_reversed: list[dict] = []
    for e in reversed(events):
        if len(kept_reversed) >= _MAX_TOTAL:
            break
        n = counts.get(e["device_id"], 0)
        if n >= _MAX_PER_DEVICE:
            continue
        counts[e["device_id"]] = n + 1
        kept_reversed.append(e)
    events = list(reversed(kept_reversed))
    _save(store_path, events)
    return True


def recent_events(store_path, device_id: str, limit: int = 10) -> list[dict]:
    """该设备最近 limit 次上下线事件（时间升序，最新的在最后）。

    每项 {"device_id", "event", "at"}（at 为 epoch 秒）。
    """
    device_id = str(device_id or "").strip()
    if not device_id:
        return []
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 10
    events = [e for e in _load(store_path)
              if e.get("device_id") == device_id]
    return events[-max(0, limit):] if limit > 0 else []


def is_unstable(store_path, device_id: str) -> bool:
    """该设备是否“连接不稳定”：最近 10 次事件里掉线 ≥ 4 次。"""
    recent = recent_events(store_path, device_id, limit=_UNSTABLE_WINDOW)
    offline = sum(1 for e in recent if e.get("event") == "offline")
    return offline >= _UNSTABLE_OFFLINE_MIN
