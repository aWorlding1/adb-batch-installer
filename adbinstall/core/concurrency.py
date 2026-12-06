"""v6 M8：安装并发自动调——纯函数，只算“调到几”，不碰引擎。

suggest_concurrency(online_count, avg_seconds, current, max_allowed, mode)
-> (new_concurrency, reason)：mode "auto" 才调，"manual" 原样返回；
每次最多 ±1；永不超过 max_allowed（上限是用户在设置里的值）。

调参方向（小步、不激进）：
- 在线设备数是并发的上界参考：设备比当前并发少，说明并发用不满，
  往下调一档；设备比当前并发多且历史安装不慢，往上调一档。
- 历史平均耗时 avg_seconds（秒/任务，0 或 None = 未知）：
  平均超过 60 秒说明 adb server / 设备吃紧，目标值再减一档；
  平均不到 15 秒说明装得快，不额外减。
- 目标值算出后，current 每次只向目标挪 1（±1），避免一批之内跳变。
- current 已超过 max_allowed 时直接降到 max_allowed（守上限优先，
  这一步不受 ±1 限制——上限是硬约束）。
"""
from __future__ import annotations

# 历史平均耗时超过该值（秒/任务）时，目标并发再减一档（设备吃紧）。
_SLOW_SECONDS = 60.0


def suggest_concurrency(online_count: int, avg_seconds: float,
                         current: int, max_allowed: int,
                         mode: str) -> tuple[int, str]:
    """返回 (新并发值, 调整原因字符串)。"""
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
    if avg > _SLOW_SECONDS:
        desired = max(1, desired - 1)
    if desired > current:
        return current + 1, (
            f"在线设备 {online} 台，高于当前并发 {current}"
            + (f"，历史平均耗时 {avg:.0f} 秒/任务仍在可接受范围" if avg else "")
            + f"，并发 +1 到 {current + 1}")
    if desired < current:
        reason = f"在线设备 {online} 台，低于当前并发 {current}"
        if avg > _SLOW_SECONDS:
            reason += f"，且历史平均耗时 {avg:.0f} 秒/任务偏慢"
        return current - 1, reason + f"，并发 -1 到 {current - 1}"
    return current, (
        f"在线设备 {online} 台，当前并发 {current} 已合适"
        + (f"（历史平均耗时 {avg:.0f} 秒/任务）" if avg else "")
        + "，未调整")
