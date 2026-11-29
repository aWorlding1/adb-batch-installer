"""FTP 推包引擎：与 InstallEngine 同接口，成功态是 PUSHED（绝不等于 SUCCESS）。

并发：每端点 1（B12），FTP 全局并行默认 3，全局上限 8 与 ADB 共用。

v3：
- P1-1：endpoint_for 去掉静默回落——找不到端点即任务失败并明说；
  仅当设备 id 里的端口是已知 FTP 端口时才回落，且记 warning 日志。
- P0-2：服务端不支持 SIZE 时 upload 抛 TransferOutcomeUncertain，
  任务记为 UNVERIFIED（“未校验”），绝不写“已送达”。
- M10：pause()/resume()；在跑任务跑完当前这一个，排队保持 PENDING；
  暂停时 .part 不删，继续时走断点续传（每任务固定 tmp 后缀）。
- S4：cancel_task(task_id) 只取消该任务的传输。
- S12：speed_limit_mbps（每设备限速，0=不限）。
"""
from __future__ import annotations

import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..errors import FtpError, TransferCancelled, TransferOutcomeUncertain
from ..ftp.client import FtpConnection
from ..ftp.scanner import KNOWN_FTP_PORTS
from ..logging_setup import get_logger
from ..models import (FtpEndpoint, InstallMode, InstallStatus, InstallTask,
                      RunSummary, VerificationStatus)
from .cancel import Pauser, TaskCanceller
from .events import EngineEvent, LogEvent, TaskEvent
from .install_engine import GLOBAL_CONCURRENCY

log = get_logger(__name__)

DEFAULT_FTP_PARALLEL = 3


def join_remote_path(remote_dir: str | None, remote_name: str) -> str:
    """P1-2：拼设备上路径——remote_dir 去首尾斜杠再拼，空则根目录开头。

    绝不用 f"{remote_dir}{remote_name}"，否则 /sdcard/Download + app.apk
    会拼成 /sdcard/Downloadapp.apk。
    """
    d = (remote_dir or "").strip("/")
    return f"/{d}/{remote_name}" if d else f"/{remote_name}"


class FtpPushEngine:
    def __init__(self, endpoints: dict[str, FtpEndpoint] | None = None,
                 ftp_parallel: int = DEFAULT_FTP_PARALLEL,
                 connection_factory=None,
                 on_task=None, on_log=None, on_engine=None,
                 speed_limit_mbps: float = 0.0, history_store=None):
        self.endpoints = endpoints or {}
        self.ftp_parallel = max(1, min(4, ftp_parallel))
        self._factory = connection_factory  # fn(endpoint) -> FtpConnection
        self.on_task = on_task
        self.on_log = on_log
        self.on_engine = on_engine
        # S12：每设备限速 MB/s，0=不限
        self.speed_limit_bps = int(max(0.0, speed_limit_mbps) * 1024 * 1024)
        self.history_store = history_store  # M5：有则每次运行结束自动记一条
        self.tasks: list[InstallTask] = []
        self.cancel_event = threading.Event()
        self._pauser = Pauser()
        self._canceller: TaskCanceller | None = None
        self._running = False
        self._global_sem = threading.Semaphore(GLOBAL_CONCURRENCY)
        self._lock = threading.Lock()
        self.summary = RunSummary(mode=InstallMode.FTP)
        self._last_emit: dict[str, float] = {}

    # -- M10 暂停 ---------------------------------------------------------
    def pause(self) -> None:
        self._pauser.pause()

    def resume(self) -> None:
        self._pauser.resume()

    @property
    def is_paused(self) -> bool:
        return self._pauser.is_paused

    # -- S4 单任务取消 -----------------------------------------------------
    def cancel_task(self, task_id: str) -> bool:
        found = False
        for t in self.tasks:
            if t.id == task_id:
                t.cancel_requested = True
                found = True
                break
        if self._canceller is not None:
            self._canceller.cancel_task(task_id)
        return found

    def _emit_task(self, task: InstallTask, force: bool = False) -> None:
        if not self.on_task:
            return
        now = time.monotonic()
        if not force and now - self._last_emit.get(task.id, 0) < 0.15:
            return
        self._last_emit[task.id] = now
        completed = sum(1 for t in self.tasks
                        if t.status in (InstallStatus.SUCCESS, InstallStatus.FAILED,
                                        InstallStatus.SKIPPED, InstallStatus.PUSHED,
                                        InstallStatus.UNVERIFIED))
        self.on_task(TaskEvent(task_id=task.id, status=task.status,
                               message=task.message, progress=task.progress,
                               bytes_sent=task.bytes_sent,
                               bytes_total=task.bytes_total,
                               completed=completed, total=len(self.tasks)))

    def _emit_log(self, text: str, level: str = "INFO") -> None:
        if self.on_log:
            self.on_log(LogEvent(text=text, level=level))

    def _emit_engine(self, kind: str) -> None:
        if self.on_engine:
            self.on_engine(EngineEvent(kind=kind, summary={
                "total": self.summary.total, "pushed": self.summary.pushed,
                "failed": self.summary.failed, "skipped": self.summary.skipped,
                "unverified": self.summary.unverified,
                "duration": self.summary.duration,
                "cancelled": self.summary.cancelled,
                "paused": self.summary.paused,
                "by_mode": self.summary.by_mode}))

    def endpoint_for(self, task: InstallTask) -> FtpEndpoint | None:
        """P1-1：先查端点表；找不到时只在设备 id 端口是已知 FTP 端口时
        回落拼端点（并记 warning），否则返回 None——任务失败并明说原因，
        绝不静默向 adb 的 5555 端口发 FTP。"""
        dev = task.device
        if dev is None:
            return None
        key = dev.ftp_endpoint_key
        if key and key in self.endpoints:
            return self.endpoints[key]
        if ":" in dev.id:
            host, _, port = dev.id.rpartition(":")
            try:
                port_n = int(port)
            except ValueError:
                log.warning("设备 %s 的 id 端口不是数字，找不到 FTP 端点", dev.id)
                return None
            if port_n in KNOWN_FTP_PORTS:
                log.warning("设备 %s 没有 FTP 端点配置，回落用 id 里的已知 FTP 端口 %s",
                            dev.id, port_n)
                return FtpEndpoint(host=host, port=port_n)
            log.warning("设备 %s 没有 FTP 端点配置，且 id 端口 %s 不是已知 FTP 端口，"
                        "不回落", dev.id, port_n)
            return None
        log.warning("设备 %s 没有 FTP 端点配置（ftp_endpoint_key 为空）", dev.id)
        return None

    def run(self, tasks: list[InstallTask]) -> RunSummary:
        self.tasks = tasks
        self.cancel_event.clear()
        self._canceller = TaskCanceller(self.cancel_event)
        self._running = True
        self.summary = RunSummary(mode=InstallMode.FTP, total=len(tasks),
                                  started_at=time.monotonic())
        self._emit_engine("started")
        # 按端点分组，每端点串行（每端点并发 1）
        groups: dict[str, list[InstallTask]] = {}
        for t in tasks:
            ep = self.endpoint_for(t)
            groups.setdefault(ep.key if ep else (t.device.id if t.device else ""), []).append(t)
        with ThreadPoolExecutor(max_workers=max(1, min(self.ftp_parallel,
                                                       len(groups) or 1))) as ex:
            list(ex.map(self._endpoint_worker, groups.values()))
        self.summary.ended_at = time.monotonic()
        self.summary.cancelled = self.cancel_event.is_set()
        self.summary.paused = self._pauser.is_paused
        self._running = False
        self._record_history()
        self._emit_engine("finished")
        return self.summary

    def _record_history(self) -> None:
        if self.history_store is None:
            return
        try:
            from .history import build_run_record
            self.history_store.record_run(build_run_record(self.summary, self.tasks))
        except Exception as exc:  # noqa: BLE001 - 历史写失败不影响推送结果
            log.warning("写安装历史失败：%s", exc)

    def _endpoint_worker(self, ep_tasks: list[InstallTask]) -> None:
        for task in ep_tasks:
            if self._canceller is not None and self._canceller.is_cancelled(task.id):
                task.status = InstallStatus.SKIPPED
                task.message = "已跳过（单任务取消）"
                self._finish_task(task, force=True)
                continue
            if self.cancel_event.is_set():
                task.status = InstallStatus.SKIPPED
                task.message = "已取消"
                self._finish_task(task, force=True)
                continue
            # M10：暂停时在此等 resume；排队的保持 PENDING，.part 不动
            if not self._pauser.wait_if_paused(cancel=self.cancel_event):
                task.status = InstallStatus.SKIPPED
                task.message = "已取消"
                self._finish_task(task, force=True)
                continue
            with self._global_sem:
                self._execute(task)

    def _execute(self, task: InstallTask) -> None:
        task.status = InstallStatus.RUNNING
        task.started_at = time.monotonic()
        task.attempts += 1
        task.bytes_total = task.apk.file_size if task.apk else 0
        # P1-16：每任务固定一个临时名后缀，取消/暂停后续传能找到同一个 .part
        if not task.ftp_tmp_suffix:
            task.ftp_tmp_suffix = secrets.token_hex(4)
        self._emit_task(task, force=True)
        # P2-6：apk 为 None 时提前判空给人话，绝不让
        # "'NoneType' object has no attribute 'path'" 原样进 UI。
        if task.apk is None:
            task.status = InstallStatus.FAILED
            task.message = "任务缺少 APK 文件信息，无法推送"
            self._finish_task(task, force=True)
            return
        ep = self.endpoint_for(task)
        if ep is None:
            task.status = InstallStatus.FAILED
            task.message = ("没有该设备的 FTP 端点配置（IP/端口未知）："
                            "请先扫描局域网 FTP 或手动添加该设备的 FTP 端点")
            self._finish_task(task, force=True)
            return
        task_cancel = (self._canceller.event_for(task.id)
                       if self._canceller is not None else self.cancel_event)
        conn = None
        try:
            conn = (self._factory(ep) if self._factory else FtpConnection(ep))
            conn.connect()
            last_emit = [0.0]

            def _progress(sent: int, total: int) -> None:
                task.bytes_sent = sent
                task.bytes_total = total
                task.progress = (sent / total) if total else 0.0
                now = time.monotonic()
                if now - last_emit[0] >= 0.15:  # 节流 150ms
                    last_emit[0] = now
                    self._emit_task(task)

            remote_name = conn.upload(
                task.apk.path, task.apk.file_name,
                progress_cb=_progress, cancel_event=task_cancel,
                tmp_suffix=task.ftp_tmp_suffix,
                speed_limit_bps=self.speed_limit_bps)
            task.status = InstallStatus.PUSHED  # 已推送，待手动安装
            task.progress = 1.0
            task.remote_path = join_remote_path(ep.remote_dir, remote_name)
            task.message = (f"已推送到 {task.remote_path}，"
                            f"请在 MT 管理器里手动安装")
            task.raw_output = f"PUSHED {ep.host}:{ep.port} {remote_name}"
        except TransferCancelled:
            task.status = InstallStatus.SKIPPED
            task.message = "已取消"
        except TransferOutcomeUncertain as exc:
            # P0-2：传完无法校验 -> UNVERIFIED（“未校验”），不写“已送达”
            task.status = InstallStatus.UNVERIFIED
            task.message = f"未校验：{exc.message}"
            task.raw_output = exc.raw_output
            # P2-2：UNVERIFIED 任务的 progress 不置 1.0（保持传到的真实进度）
        except FtpError as exc:
            task.status = InstallStatus.FAILED
            task.message = exc.message
            task.raw_output = exc.raw_output
        except Exception as exc:  # noqa: BLE001
            task.status = InstallStatus.FAILED
            task.message = str(exc)
            task.raw_output = str(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self._finish_task(task, force=True)

    def _finish_task(self, task: InstallTask, force: bool = False) -> None:
        task.ended_at = time.monotonic()
        # P2-2：FAILED/UNVERIFIED 任务的 progress 不置 1.0
        if task.status in (InstallStatus.PUSHED, InstallStatus.SKIPPED):
            task.progress = 1.0
        with self._lock:
            if task.status == InstallStatus.PUSHED:
                self.summary.pushed += 1
            elif task.status == InstallStatus.FAILED:
                self.summary.failed += 1
            elif task.status == InstallStatus.SKIPPED:
                self.summary.skipped += 1
            elif task.status == InstallStatus.UNVERIFIED:
                self.summary.unverified += 1
        self._emit_task(task, force=force)

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def is_running(self) -> bool:
        return self._running

    def retry_failed(self) -> list[InstallTask]:
        """只重置 FAILED/UNVERIFIED 任务（SKIPPED 不重试），不重建全部任务。"""
        failed = [t for t in self.tasks
                  if t.status in (InstallStatus.FAILED, InstallStatus.UNVERIFIED)]
        for t in failed:
            t.status = InstallStatus.PENDING
            t.message = ""
            t.raw_output = ""
            t.started_at = 0.0
            t.ended_at = 0.0
            t.progress = 0.0
            t.bytes_sent = 0
            t.cancel_requested = False
            # 保留 ftp_tmp_suffix：重传可断点续传已传的 .part
        return failed
