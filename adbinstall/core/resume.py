"""v6 M1：断网/断电续跑——任务快照写盘与恢复（核心层，纯标准库）。

快照文件 resume_snapshot.json，放在 history.json 同目录。
快照格式（定死，写进 README 供 UI/文档引用）：

{
  "version": 1,
  "created_at": "<ISO 8601 时间，如 2026-11-29T22:10:00>",
  "options": { ... },   # 本次运行的选项（json-safe；绝不含密码/配对码）
  "tasks": [
    {"key": str,            # 任务唯一键（InstallTask.id：设备|APK|模式）
     "device_id": str,
     "device_label": str,   # 设备显示名（备注/型号/id）
     "apk_path": str,
     "package": str,        # 包名（未知为空字符串）
     "mode": "adb"|"ftp",   # 小写模式名
     "state": "pending"|"done"|"failed"|"skipped",
     "attempts": int}
  ]
}

语义：
- 运行开始写快照（全部任务初始 pending，已完成的 0 个）；每完成一个
  任务更新快照（成功/已推送 -> done，失败 -> failed，跳过 -> skipped）；
  全部跑完清快照（删文件）。
- 崩溃/断电/杀进程时正在跑的任务仍是 pending（不是成功）——快照只在
  任务到达终态时才改 state，恢复时只续跑 pending 的，已完成的 0 重跑。
- options 只存白名单字段（预设名、模式、并发、超时倍率等），调用方
  传进来的 dict 里若有 password/pairing_code/secret/token 类键会被
  删掉；build_snapshot 内部对 InstallOptions 只取已知安全字段。
- load_snapshot 损坏返回 None，不抛错（损坏的快照文件会被隔离成
  resume_snapshot.corrupt.<时间戳>.json，见 _isolate_corrupt）。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from ..logging_setup import get_logger
from ..models import InstallStatus, InstallTask

log = get_logger(__name__)

SNAPSHOT_VERSION = 1
SNAPSHOT_FILENAME = "resume_snapshot.json"

# options 白名单：只允许这些键进快照（密码/配对码类键即使传进来也丢掉）。
_OPTION_ALLOWLIST = (
    "preset", "preset_name", "mode", "replace", "grant", "downgrade",
    "test_only", "launch_after", "usb_concurrency", "wifi_concurrency",
    "global_concurrency", "ftp_parallel", "verify_after_install",
    "auto_retry_failed", "retry_delay_seconds", "timeout_multiplier",
    "concurrency_mode",
)
_SECRET_HINTS = ("password", "passwd", "pairing_code", "pair_code",
                 "secret", "token", "auth")


def _clean_options(options) -> dict:
    """options -> json-safe 白名单 dict（无密码/配对码）。"""
    if options is None:
        return {}
    if hasattr(options, "__dataclass_fields__"):
        from dataclasses import asdict
        try:
            raw = asdict(options)
        except Exception:  # noqa: BLE001
            raw = {}
    elif isinstance(options, dict):
        raw = dict(options)
    else:
        return {}
    out: dict = {}
    for key in _OPTION_ALLOWLIST:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, (list, tuple)):
            out[key] = [v for v in value
                        if isinstance(v, (str, int, float, bool))]
    return out


def _task_state(task: InstallTask) -> str:
    if task.status == InstallStatus.SUCCESS:
        return "done"
    if task.status == InstallStatus.PUSHED:
        return "done"  # 已推送是 FTP 的终态成功，不续跑
    if task.status == InstallStatus.FAILED:
        return "failed"
    if task.status == InstallStatus.SKIPPED:
        return "skipped"
    if task.status == InstallStatus.UNVERIFIED:
        return "failed"  # 未校验 = 结果不确定，续跑时重做
    return "pending"


def build_snapshot(tasks, options=None) -> dict:
    """从任务列表建快照 dict（不写盘）。tasks 为 InstallTask 列表；
    options 为 InstallOptions / dict / None（只取白名单字段）。"""
    rows = []
    for t in (tasks or []):
        mode = ""
        try:
            mode = t.mode.value.lower()
        except Exception:  # noqa: BLE001
            mode = str(getattr(t, "mode", "") or "").lower()
        rows.append({
            "key": t.id or "",
            "device_id": t.device.id if t.device else "",
            "device_label": t.device.display_name if t.device else "",
            "apk_path": t.apk.path if t.apk else "",
            "package": t.apk.package_name if t.apk else "",
            "mode": mode or "adb",
            "state": _task_state(t),
            "attempts": int(getattr(t, "attempts", 0) or 0),
        })
    return {
        "version": SNAPSHOT_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "options": _clean_options(options),
        "tasks": rows,
    }


def save_snapshot(path, snapshot: dict) -> Path:
    """原子写快照（tmp + replace）。返回写出的路径。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def _isolate_corrupt(path: Path) -> None:
    stamp = (datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
             + "_" + "%04x" % (time.time_ns() % 0xFFFF))
    corrupt = path.with_name(f"resume_snapshot.corrupt.{stamp}.json")
    try:
        path.replace(corrupt)
        log.warning("快照文件损坏，已隔离为 %s", corrupt.name)
    except OSError:
        pass


def load_snapshot(path) -> dict | None:
    """读快照：文件不存在/损坏/格式不对都返回 None，不抛错。"""
    path = Path(path)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("快照顶层不是对象")
        if raw.get("version") != SNAPSHOT_VERSION:
            raise ValueError(f"快照版本不受支持：{raw.get('version')}")
        tasks = raw.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError("快照 tasks 不是数组")
        return raw
    except Exception as exc:  # noqa: BLE001 - 损坏的快照绝不能拦启动
        log.warning("快照文件损坏（%s），按无未完成任务处理", exc)
        _isolate_corrupt(path)
        return None


def snapshot_has_pending(snapshot: dict | None) -> bool:
    """快照里是否还有未完成任务（None/空快照返回 False）。"""
    return pending_count(snapshot) > 0


def pending_count(snapshot: dict | None) -> int:
    """快照里 state == "pending" 的任务数（None/损坏返回 0）。"""
    if not isinstance(snapshot, dict):
        return 0
    tasks = snapshot.get("tasks")
    if not isinstance(tasks, list):
        return 0
    return sum(1 for t in tasks
               if isinstance(t, dict) and t.get("state") == "pending")


def mark_task_done(snapshot: dict, key: str) -> bool:
    """把快照里 key 匹配的任务标为 done（原地改 snapshot，不写盘）。

    返回是否找到该任务。调用方（BatchEngine）随后调 save_snapshot 落盘。
    """
    if not isinstance(snapshot, dict):
        return False
    for t in (snapshot.get("tasks") or []):
        if isinstance(t, dict) and t.get("key") == key:
            t["state"] = "done"
            return True
    return False


def mark_task_state(snapshot: dict, key: str, state: str,
                    attempts: int | None = None) -> bool:
    """把快照里 key 匹配的任务标为指定终态（done/failed/skipped）。

    state 非法时返回 False，不改。attempts 给了就同步更新。
    """
    if state not in ("pending", "done", "failed", "skipped"):
        return False
    if not isinstance(snapshot, dict):
        return False
    for t in (snapshot.get("tasks") or []):
        if isinstance(t, dict) and t.get("key") == key:
            t["state"] = state
            if attempts is not None:
                t["attempts"] = int(attempts)
            return True
    return False
