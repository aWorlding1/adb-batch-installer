"""M3 混合批次：同一批里 ADB 设备走 ADB、FTP 设备走 FTP。

BatchEngine 是两个执行器之上的薄编排层：
- 任务已是每任务一个模式（build_tasks 默认按设备来源分流）；
- 按 mode 分组，ADB 组进 InstallEngine、FTP 组进 FtpPushEngine，两组并行跑；
- 汇总时 SUCCESS 与 PUSHED 分开计，by_mode 按模式分组统计；
- 取消/暂停/单任务取消同时作用于两个引擎；
- 历史只记一条合并记录（子引擎的 history_store 置空，避免记两条）。
"""
from __future__ import annotations

import threading
import time

from ..logging_setup import get_logger
from ..models import InstallMode, InstallStatus, InstallTask, RunSummary
from .ftp_engine import FtpPushEngine
from .install_engine import InstallEngine

log = get_logger(__name__)


def summarize_by_mode(tasks: list[InstallTask]) -> dict[str, dict[str, int]]:
    """按模式分组统计终态（M3 汇总口径，与 RunSummary.by_mode 一致）。"""
    out: dict[str, dict[str, int]] = {}
    for t in tasks:
        bucket = out.setdefault(t.mode.value, {"total": 0, "success": 0,
                                               "pushed": 0, "failed": 0,
                                               "skipped": 0, "unverified": 0,
                                               "verified": 0, "mismatch": 0})
        bucket["total"] += 1
        if t.status == InstallStatus.SUCCESS:
            bucket["success"] += 1
        elif t.status == InstallStatus.PUSHED:
            bucket["pushed"] += 1
        elif t.status == InstallStatus.FAILED:
            bucket["failed"] += 1
        elif t.status == InstallStatus.SKIPPED:
            bucket["skipped"] += 1
        elif t.status == InstallStatus.UNVERIFIED:
            bucket["unverified"] += 1
    for t in tasks:
        bucket = out.setdefault(t.mode.value, {"total": 0, "success": 0,
                                               "pushed": 0, "failed": 0,
                                               "skipped": 0, "unverified": 0,
                                               "verified": 0, "mismatch": 0})
        # P2-8：第二轮补“核对查不到”的 unverified，与 RunSummary.unverified
        # 口径一致——状态已是 UNVERIFIED 的任务只计一次，不重复计
        # （与 InstallEngine._finish_task 的计数规则相同）。
        if t.verification.value == "VERIFIED":
            bucket["verified"] += 1
        elif t.verification.value == "MISMATCH":
            bucket["mismatch"] += 1
        elif (t.verification.value == "UNVERIFIED"
              and t.status != InstallStatus.UNVERIFIED):
            bucket["unverified"] += 1
    return out


def summarize_tasks(tasks: list[InstallTask]) -> dict[str, int]:
    """从任务终态直接汇总（供 UI/测试不依赖引擎内部计数时用）。"""
    counts = {"total": len(tasks), "success": 0, "pushed": 0, "failed": 0,
              "skipped": 0, "unverified": 0, "verified": 0, "mismatch": 0}
    for t in tasks:
        if t.status == InstallStatus.SUCCESS:
            counts["success"] += 1
        elif t.status == InstallStatus.PUSHED:
            counts["pushed"] += 1
        elif t.status == InstallStatus.FAILED:
            counts["failed"] += 1
        elif t.status == InstallStatus.SKIPPED:
            counts["skipped"] += 1
        elif t.status == InstallStatus.UNVERIFIED:
            counts["unverified"] += 1
        if t.verification.value == "VERIFIED":
            counts["verified"] += 1
        elif t.verification.value == "MISMATCH":
            counts["mismatch"] += 1
        elif (t.verification.value == "UNVERIFIED"
              and t.status != InstallStatus.UNVERIFIED):
            # P2-8：与 RunSummary.unverified 口径一致，状态已是 UNVERIFIED
            # 的任务只计一次，不重复计。
            counts["unverified"] += 1
    return counts


class BatchEngine:
    """混合批次引擎：ADB + FTP 两组并行，统一汇总、统一取消/暂停。"""

    def __init__(self, adb_engine: InstallEngine, ftp_engine: FtpPushEngine,
                 history_store=None, on_task=None, on_log=None, on_engine=None,
                 preset_name: str = ""):
        self.adb_engine = adb_engine
        self.ftp_engine = ftp_engine
        self.history_store = history_store
        self.on_task = on_task
        self.on_log = on_log
        self.on_engine = on_engine
        # CLI 历史丢预设名：预设名存在引擎上（run() 也可单次传入覆盖），
        # _record_history 透传进 build_run_record（其 preset 字段）。
        self.preset_name = preset_name or ""
        self.tasks: list[InstallTask] = []
        self.summary = RunSummary(mode=InstallMode.ADB)
        self.group_errors: dict[str, str] = {}  # P1-3：子引擎异常记录 {组: 原文}
        self._running = False
        # 回调：子引擎没配回调时，用 BatchEngine 的回调补上（任务/日志事件
        # 按任务 id 归属，不分引擎）；引擎级 finished 事件由本层统一发合并版。
        if on_task is not None:
            if adb_engine.on_task is None:
                adb_engine.on_task = on_task
            if ftp_engine.on_task is None:
                ftp_engine.on_task = on_task
        if on_log is not None:
            if adb_engine.on_log is None:
                adb_engine.on_log = on_log
            if ftp_engine.on_log is None:
                ftp_engine.on_log = on_log

    # -- 统一控制 ---------------------------------------------------------
    def cancel(self) -> None:
        self.adb_engine.cancel()
        self.ftp_engine.cancel()

    def cancel_task(self, task_id: str) -> bool:
        """S4：按任务 id 找到所属引擎，只取消该任务。"""
        for t in self.tasks:
            if t.id == task_id:
                if t.mode == InstallMode.FTP:
                    return self.ftp_engine.cancel_task(task_id)
                return self.adb_engine.cancel_task(task_id)
        return False

    def pause(self) -> None:
        self.adb_engine.pause()
        self.ftp_engine.pause()

    def resume(self) -> None:
        self.adb_engine.resume()
        self.ftp_engine.resume()

    @property
    def is_paused(self) -> bool:
        return self.adb_engine.is_paused or self.ftp_engine.is_paused

    @property
    def is_running(self) -> bool:
        return self._running

    # -- 运行 -------------------------------------------------------------
    def run(self, tasks: list[InstallTask],
            preset_name: str | None = None) -> RunSummary:
        self.tasks = tasks
        if preset_name is not None:
            self.preset_name = preset_name
        self._running = True
        self.group_errors = {}
        started = time.monotonic()
        adb_tasks = [t for t in tasks if t.mode == InstallMode.ADB]
        ftp_tasks = [t for t in tasks if t.mode == InstallMode.FTP]
        results: dict[str, RunSummary] = {}

        # P1-3：子引擎抛错时线程绝不能静默死掉——记 error 日志，该组
        # 未终态的任务全部标 FAILED（message 写清异常），汇总里标明该组异常。
        def _fail_group(group_tasks: list[InstallTask], exc: BaseException) -> None:
            for t in group_tasks:
                if t.status in (InstallStatus.PENDING, InstallStatus.RUNNING):
                    t.status = InstallStatus.FAILED
                    t.message = f"引擎异常，该组任务未执行：{exc}"
                    if not t.ended_at:
                        t.ended_at = time.monotonic()

        def _run_adb():
            try:
                results["adb"] = self.adb_engine.run(adb_tasks)
            except Exception as exc:  # noqa: BLE001 - 子引擎异常由本层兜底
                self.group_errors["adb"] = str(exc)
                log.error("ADB 组引擎异常：%s", exc, exc_info=True)
                _fail_group(adb_tasks, exc)

        def _run_ftp():
            try:
                results["ftp"] = self.ftp_engine.run(ftp_tasks)
            except Exception as exc:  # noqa: BLE001 - 子引擎异常由本层兜底
                self.group_errors["ftp"] = str(exc)
                log.error("FTP 组引擎异常：%s", exc, exc_info=True)
                _fail_group(ftp_tasks, exc)

        threads = []
        if adb_tasks:
            th = threading.Thread(target=_run_adb, daemon=True)
            threads.append(th)
            th.start()
        if ftp_tasks:
            th = threading.Thread(target=_run_ftp, daemon=True)
            threads.append(th)
            th.start()
        for th in threads:
            th.join()

        adb_sum = results.get("adb")
        ftp_sum = results.get("ftp")
        merged = RunSummary(
            mode=InstallMode.ADB, total=len(tasks),
            started_at=started, ended_at=time.monotonic(),
            cancelled=bool((adb_sum and adb_sum.cancelled)
                           or (ftp_sum and ftp_sum.cancelled)),
            paused=bool((adb_sum and adb_sum.paused)
                        or (ftp_sum and ftp_sum.paused)))
        for sub in (adb_sum, ftp_sum):
            if sub is None:
                continue
            merged.success += sub.success
            merged.pushed += sub.pushed
            merged.failed += sub.failed
            merged.skipped += sub.skipped
            merged.verified += sub.verified
            merged.mismatch += sub.mismatch
            merged.unverified += sub.unverified
            # M8：分包 memo 计数透传（分包任务同时已计入 success/failed，
            # 这里只把“其中几个是分包”合并进 merged，不改变总数口径）。
            merged.split_success += getattr(sub, "split_success", 0)
            merged.split_failed += getattr(sub, "split_failed", 0)
        # P1-3：异常组的任务已在 _fail_group 里标 FAILED（子引擎没给汇总），
        # 在这里按任务终态补计，汇总不丢数；已终态的任务子引擎已计过，不重复加。
        if self.group_errors:
            failed_groups = ([adb_tasks] if "adb" in self.group_errors else []) + \
                            ([ftp_tasks] if "ftp" in self.group_errors else [])
            for group_tasks in failed_groups:
                merged.failed += sum(
                    1 for t in group_tasks
                    if t.status == InstallStatus.FAILED
                    and "引擎异常" in (t.message or ""))
            log.error("混合批次有引擎组异常：%s", self.group_errors)
        merged.by_mode = summarize_by_mode(tasks)
        self.summary = merged
        self._running = False
        # P1-3：组异常时不记“完整”历史——残缺汇总记进历史会误导重跑；
        # 选“不记”，见 _record_history 的注释。
        self._record_history()
        if self.on_engine:
            from .events import EngineEvent
            self.on_engine(EngineEvent(kind="finished", summary={
                "total": merged.total, "success": merged.success,
                "pushed": merged.pushed, "failed": merged.failed,
                "skipped": merged.skipped, "verified": merged.verified,
                "mismatch": merged.mismatch, "unverified": merged.unverified,
                "split_success": merged.split_success,
                "split_failed": merged.split_failed,
                "duration": merged.duration, "cancelled": merged.cancelled,
                "paused": merged.paused, "by_mode": merged.by_mode,
                "group_errors": dict(self.group_errors)}))
        return merged

    def _record_history(self, preset_name: str | None = None) -> None:
        # P1-3：组异常时不记历史（残缺汇总不能当作一次完整运行），
        # 也不记“带 error 标记”的记录——历史只记完整运行。
        if self.group_errors:
            log.warning("混合批次有引擎组异常，不记本次历史：%s", self.group_errors)
            return
        if self.history_store is None:
            return
        try:
            from .history import build_run_record
            name = preset_name if preset_name is not None else self.preset_name
            self.history_store.record_run(
                build_run_record(self.summary, self.tasks, preset_name=name))
        except Exception as exc:  # noqa: BLE001 - 历史写失败不影响安装结果
            # P2-5：历史写失败要记 warning 日志，绝不裸 except: pass。
            log.warning("写安装历史失败：%s", exc)

    def retry_failed(self) -> list[InstallTask]:
        """只重置 FAILED/UNVERIFIED 任务（SKIPPED 不重试）。
        两个子引擎的 tasks 列表与本批任务共享同一批任务对象，
        各自 reset 后即完成；这里只做合并返回。"""
        out: list[InstallTask] = []
        out.extend(self.adb_engine.retry_failed())
        out.extend(self.ftp_engine.retry_failed())
        return out
