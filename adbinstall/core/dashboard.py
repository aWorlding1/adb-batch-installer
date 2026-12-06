"""v6 M6：统计仪表盘——只读 history.json 做聚合，不另建库。

compute_stats(runs) 是纯函数：runs 为 HistoryStore.list_runs() 返回的
运行记录 dict 列表（与 history.py 的 build_run_record 字段一致）。
空历史返回全零，不报错、不画空图（UI 侧显示“暂无数据”）。

返回：
{
  "total_installs": int,      # 累计任务数（各 run 的 total 之和）
  "success_rate": float,      # 成功率 = success / total（0–1；total 为 0 时 0.0）
  "top_apks": [{"package": str, "count": int}],      # 按任务数排，前 10
  "top_devices": [{"device": str, "count": int}],    # 按任务数排，前 10
  "daily_30d": [{"date": str, "total": int, "success": int}],
                              # 近 30 天内有数据的日期（YYYY-MM-DD，升序）
}
口径：
- total_installs 与 success_rate 用 run 顶层的 total/success 字段
  （与历史页汇总一致）；字段缺失时用 tasks 列表现算。
- top_apks/top_devices 按全部任务计数（不只成功的），package 为空的
  任务不计入 top_apks；device 取 device_name，没有时取 device_id。
- daily_30d 按 run 的 ended_at（没有时 started_at）落日期；只含最近
  30 天内（含今天）的日期。
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

_TOP_N = 10
_WINDOW_DAYS = 30


def _run_total(run: dict) -> int:
    total = run.get("total")
    if isinstance(total, (int, float)):
        return int(total)
    tasks = run.get("tasks")
    return len(tasks) if isinstance(tasks, list) else 0


def _run_success(run: dict) -> int:
    success = run.get("success")
    if isinstance(success, (int, float)):
        return int(success)
    tasks = run.get("tasks") or []
    return sum(1 for t in tasks
               if isinstance(t, dict) and t.get("status") == "SUCCESS")


def _run_date(run: dict):
    ts = run.get("ended_at") or run.get("started_at")
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts).date()
    except (OverflowError, OSError, ValueError):
        return None


def compute_stats(runs: list[dict]) -> dict:
    """聚合历史记录，返回仪表盘数字（见模块 docstring）。"""
    runs = [r for r in (runs or []) if isinstance(r, dict)]
    total = sum(_run_total(r) for r in runs)
    success = sum(_run_success(r) for r in runs)
    apk_counts: Counter = Counter()
    dev_counts: Counter = Counter()
    for run in runs:
        for task in (run.get("tasks") or []):
            if not isinstance(task, dict):
                continue
            pkg = task.get("package")
            if pkg:
                apk_counts[str(pkg)] += 1
            dev = task.get("device_name") or task.get("device_id")
            if dev:
                dev_counts[str(dev)] += 1
    today = datetime.now().date()
    cutoff = today - timedelta(days=_WINDOW_DAYS - 1)
    daily: dict[str, dict] = {}
    for run in runs:
        day = _run_date(run)
        if day is None or day < cutoff or day > today:
            continue
        key = day.isoformat()
        row = daily.setdefault(key, {"date": key, "total": 0, "success": 0})
        row["total"] += _run_total(run)
        row["success"] += _run_success(run)
    return {
        "total_installs": total,
        "success_rate": (success / total) if total else 0.0,
        "top_apks": [{"package": pkg, "count": n}
                     for pkg, n in apk_counts.most_common(_TOP_N)],
        "top_devices": [{"device": dev, "count": n}
                        for dev, n in dev_counts.most_common(_TOP_N)],
        "daily_30d": [daily[k] for k in sorted(daily)],
    }
