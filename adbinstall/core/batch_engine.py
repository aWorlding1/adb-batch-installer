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
from pathlib import Path

from ..logging_setup import get_logger
from ..models import InstallMode, InstallStatus, InstallTask, RunSummary
from .concurrency import suggest_concurrency
from .ftp_engine import FtpPushEngine
from .install_engine import InstallEngine
from .resume import (SNAPSHOT_FILENAME, build_snapshot, mark_task_state,
                     save_snapshot)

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
        # v6 M1：续跑快照（history.json 同目录的 resume_snapshot.json）。
        self._snapshot_path: Path | None = None
        self._snapshot: dict | None = None
        self._snapshot_lock = threading.Lock()
        # v6 M8：并发自动调的运行态当前值（None = 尚未调过，用设置上限）；
        # last_concurrency 为最近一次决策 (新并发值, 原因)，供 UI/日志查看。
        self._runtime_concurrency: int | None = None
        self.last_concurrency: tuple[int, str] | None = None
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

    # -- v6 M1：续跑快照 --------------------------------------------------
    def _snapshot_file(self) -> Path | None:
        """快照路径：history.json 同目录的 resume_snapshot.json。

        history_store 为 None（不记历史）时不写快照，返回 None。
        """
        store = self.history_store
        path = getattr(store, "path", None) if store is not None else None
        if not path:
            return None
        try:
            return Path(path).parent / SNAPSHOT_FILENAME
        except Exception:  # noqa: BLE001
            return None

    def _begin_snapshot(self, tasks: list[InstallTask],
                        preset_name: str) -> None:
        """运行开始写快照（全部任务初始 pending，已完成的 0 个）。"""
        self._snapshot_path = self._snapshot_file()
        self._snapshot = None
        if self._snapshot_path is None:
            return
        try:
            # 子引擎可能是测试用的 fake（没有 options 属性）——
            # 没有 options 就按空选项建快照，不因此炸掉整批运行。
            options = getattr(self.adb_engine, "options", None)
            snapshot = build_snapshot(tasks, options)
            snapshot["options"]["preset"] = preset_name or ""
            save_snapshot(self._snapshot_path, snapshot)
            self._snapshot = snapshot
            log.info("续跑快照已写 %s（%d 个任务）",
                     self._snapshot_path, len(tasks))
        except Exception as exc:  # noqa: BLE001 - 快照写失败不拦运行
            log.warning("写续跑快照失败（不影响本次运行）：%s", exc)
            self._snapshot_path = None
            self._snapshot = None

    def _install_snapshot_hook(self) -> None:
        """给两个子引擎的 on_task 挂快照更新（只挂一次，不叠加）。

        任务到达终态时更新快照并落盘；原回调继续走（链式调用）。
        """
        if self._snapshot_path is None:
            return
        for eng in (self.adb_engine, self.ftp_engine):
            prev = getattr(eng, "on_task", None)
            if prev is not None and getattr(
                    prev, "_v6_snapshot_chained", False):
                continue

            def _chained(event, _prev=prev):
                self._on_snapshot_task_event(event)
                if _prev is not None:
                    _prev(event)

            _chained._v6_snapshot_chained = True  # noqa: SLF001 - 防重复挂
            eng.on_task = _chained

    def _on_snapshot_task_event(self, event) -> None:
        """任务事件 -> 快照更新（只处理终态，崩溃时在跑的任务仍是 pending）。"""
        if self._snapshot is None or self._snapshot_path is None:
            return
        status = getattr(event, "status", None)
        state = None
        if status in (InstallStatus.SUCCESS, InstallStatus.PUSHED):
            state = "done"
        elif status in (InstallStatus.FAILED, InstallStatus.UNVERIFIED):
            state = "failed"
        elif status == InstallStatus.SKIPPED:
            state = "skipped"
        if state is None:
            return
        task_id = getattr(event, "task_id", "") or ""
        attempts = None
        for t in self.tasks:
            if t.id == task_id:
                attempts = t.attempts
                break
        with self._snapshot_lock:
            if self._snapshot is None:
                return
            changed = mark_task_state(self._snapshot, task_id, state,
                                      attempts=attempts)
            if not changed:
                return
            try:
                save_snapshot(self._snapshot_path, self._snapshot)
            except Exception as exc:  # noqa: BLE001 - 快照写失败不拦运行
                log.warning("更新续跑快照失败（不影响本次运行）：%s", exc)

    def _clear_snapshot(self) -> None:
        """全部跑完清快照（删文件）。失败只记日志，不影响运行结果。"""
        self._snapshot = None
        path = self._snapshot_path
        self._snapshot_path = None
        if path is None:
            return
        try:
            Path(path).unlink(missing_ok=True)
            log.info("本次运行全部完成，已清除续跑快照")
        except OSError as exc:
            log.warning("清除续跑快照失败：%s", exc)

    # -- v6 M8：并发自动调 ------------------------------------------------
    def _avg_seconds_from_history(self) -> float:
        """最近 5 次运行的历史平均耗时（秒/任务），无历史返回 0.0。"""
        store = self.history_store
        if store is None:
            return 0.0
        try:
            runs = store.list_runs(limit=5)
        except Exception:  # noqa: BLE001
            return 0.0
        total = 0
        duration = 0.0
        for run in runs or []:
            if not isinstance(run, dict):
                continue
            try:
                total += int(run.get("total") or 0)
                duration += float(run.get("duration") or 0)
            except (TypeError, ValueError):
                continue
        return (duration / total) if total > 0 else 0.0

    def _apply_concurrency(self, tasks: list[InstallTask]) -> None:
        """每批开始前调一次并发（auto 模式才调，manual 原样返回）。

        决策写日志；新并发值在批开始前重建两个引擎的全局信号量后生效
        （批内不改，避免在跑任务的信号量被换掉）。
        子引擎是测试用 fake（没有 options 属性）时跳过自动调，不炸运行。
        """
        options = getattr(self.adb_engine, "options", None)
        if options is None:
            return
        mode = str(getattr(options, "concurrency_mode", "manual") or "manual")
        max_allowed = int(getattr(options, "global_concurrency", 8) or 8)
        current = (self._runtime_concurrency
                   if self._runtime_concurrency is not None else max_allowed)
        online_count = len({t.device.id for t in tasks if t.device})
        avg = self._avg_seconds_from_history()
        new, reason = suggest_concurrency(online_count, avg, current,
                                          max_allowed, mode)
        self.last_concurrency = (new, reason)
        if mode.strip().lower() == "auto":
            log.info("并发自动调：%s", reason)
        else:
            log.debug("并发：%s", reason)
        self._runtime_concurrency = new
        if new != current:
            for eng in (self.adb_engine, self.ftp_engine):
                try:
                    eng._global_sem = threading.Semaphore(max(1, new))
                except Exception:  # noqa: BLE001 - 信号量重建失败不拦运行
                    log.warning("重建全局并发信号量失败，保持原并发")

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
        # v6 M1/M8：运行开始写快照、调一次并发（auto 模式），再起两组引擎。
        self._begin_snapshot(tasks, self.preset_name)
        self._install_snapshot_hook()
        self._apply_concurrency(tasks)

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
        # v5 P1-6：汇总以任务终态为准（summarize_tasks），不再只累加子汇总——
        # 某组中途抛错时子汇总根本不存在，旧算法会丢掉该组此前已完成任务的
        # 计数；终态重算后 success/pushed/failed/skipped/unverified 与
        # 任务列表永远对得上。
        # v6 G-10（新 P2-13）：合并只用终态重算，删掉 max() 兜底——子汇总
        # 偏大时 max() 会把合并数抬到超过 total；子汇总现在只作调试参考，
        # 不再参与合并。split_* 同样只用重算值。
        counts = summarize_tasks(tasks)
        for key in ("success", "pushed", "failed", "skipped", "verified",
                    "mismatch", "unverified"):
            setattr(merged, key, counts[key])
        merged.split_success = sum(
            1 for t in tasks if t.apk is not None and t.apk.is_split
            and t.status == InstallStatus.SUCCESS)
        merged.split_failed = sum(
            1 for t in tasks if t.apk is not None and t.apk.is_split
            and t.status == InstallStatus.FAILED)
        if self.group_errors:
            log.error("混合批次有引擎组异常：%s", self.group_errors)
        merged.by_mode = summarize_by_mode(tasks)
        self.summary = merged
        self._running = False
        # P1-3：组异常时不记“完整”历史——残缺汇总记进历史会误导重跑；
        # 选“不记”，见 _record_history 的注释。
        self._record_history()
        # v6 M1：全部跑完清快照（无论成功失败，任务都已到终态）。
        self._clear_snapshot()
        if self.on_engine:
            from .events import EngineEvent
            try:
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
            except Exception:  # noqa: BLE001 - 回调异常不炸引擎
                log.warning("on_engine 回调异常（已忽略）", exc_info=True)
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
