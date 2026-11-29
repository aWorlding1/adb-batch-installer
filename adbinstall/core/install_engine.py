"""安装引擎：任务构建（笛卡尔积）、两级信号量、取消、重试、进度回调。

并发：全局上限 8（B12）；USB 每设备 4 / WiFi 每设备 2；按 device id 字符串分组（B11）。
取消：threading.Event 置位 -> 在跑的 adb 被杀进程；未开始的标 SKIPPED。
超时与取消分属不同异常/状态（B13）。

v3：
- M1：ADB 安装成功后调 get_installed_version 核对版本，任务加
  VERIFIED/MISMATCH/UNVERIFIED 标记；核对失败不改 SUCCESS；核对并行
  （随任务线程池）、每台超时 5 秒、不计入安装耗时。
- M3：模式改为每个任务一个；build_tasks(mode=None) 按设备来源自动分流
  （FTP_ONLY 走 FTP，其余走 ADB）；BatchEngine（core/batch_engine.py）
  按模式分流到两个执行器，SUCCESS 与 PUSHED 分开计。
- M6：uninstall_package() / uninstall_and_reinstall()（单行操作，
  二次确认在 UI 层；核心绝不批量自动卸载）。
- M10：pause()/resume()；暂停后在跑任务跑完当前这一个，排队保持 PENDING。
- S4：cancel_task(task_id) 只取消/跳过该任务。
- S1：storage_precheck()（df /data，明显不够才拦截）。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from ..adb.client import AdbClient
from ..adb.installer import install_apk
from ..apk.bundletool import (find_bundletool, install_split_apks,
                              missing_bundletool_message)
from ..errors import AdbCancelledError, AdbTimeoutError, InstallFailed
from ..logging_setup import get_logger
from ..models import (ApkInfo, ConnectionType, DeviceInfo, DeviceStatus, InstallMode,
                      InstallStatus, InstallTask, RunSummary, VerificationStatus)
from .cancel import Pauser, TaskCanceller
from .events import EngineEvent, LogEvent, TaskEvent

log = get_logger(__name__)

GLOBAL_CONCURRENCY = 8
DEFAULT_USB_CONCURRENCY = 4
DEFAULT_WIFI_CONCURRENCY = 2
VERIFY_TIMEOUT = 5.0  # M1/M4：单台核对超时 5 秒


@dataclass
class InstallOptions:
    replace: bool = True
    grant: bool = True
    downgrade: bool = False
    test_only: bool = False
    launch_after: bool = False
    usb_concurrency: int = DEFAULT_USB_CONCURRENCY
    wifi_concurrency: int = DEFAULT_WIFI_CONCURRENCY
    global_concurrency: int = GLOBAL_CONCURRENCY
    verify_after_install: bool = True  # M1：装后核对版本（默认开）
    # M8：bundletool 显式路径；None = 自动查找（PATH / adb 旁）；
    # 找不到时分包任务直接失败并提示下载链接，绝不假装安装
    bundletool_path: str | None = None


def resolve_mode(device: DeviceInfo) -> InstallMode:
    """M3：按设备来源分流——只有 FTP 的设备走 FTP，其余走 ADB。"""
    if device is not None and device.connection_type == ConnectionType.FTP_ONLY:
        return InstallMode.FTP
    return InstallMode.ADB


def build_tasks(devices: list[DeviceInfo], apks: list[ApkInfo],
                mode: InstallMode | str | None = None) -> list[InstallTask]:
    """笛卡尔积：每台选中设备 × 每个选中 APK。

    mode：指定 InstallMode 则整批一个模式；None 或 "mixed" 则每个任务
    按设备来源自动分流（M3，默认行为）。
    """
    tasks: list[InstallTask] = []
    for dev in devices:
        if not dev.is_selected:
            continue
        for apk in apks:
            if not apk.is_selected:
                continue
            task_mode = mode if isinstance(mode, InstallMode) else resolve_mode(dev)
            tasks.append(InstallTask(
                id=InstallTask.make_id(dev.id, apk.path, task_mode),
                device=dev, apk=apk, mode=task_mode))
    return tasks


def precheck(devices: list[DeviceInfo], apks: list[ApkInfo],
             options: InstallOptions | None = None) -> list[str]:
    """开始前检查（不调 adb）：返回问题列表，空表示可开始。"""
    problems: list[str] = []
    sel_devs = [d for d in devices if d.is_selected]
    sel_apks = [a for a in apks if a.is_selected]
    if not sel_devs:
        problems.append("请先选择至少 1 台设备")
    if not sel_apks:
        problems.append("请先添加至少 1 个 APK")
    for a in sel_apks:
        from pathlib import Path
        if not Path(a.path).is_file():
            problems.append(f"APK 文件不存在：{a.path}")
    opts = options or InstallOptions()
    for dev in sel_devs:
        # P2-1：用 `is DeviceStatus.OFFLINE`，不用字符串比较
        if dev.status is DeviceStatus.OFFLINE:
            problems.append(f"设备离线：{dev.display_name}（{dev.id}）")
        if dev.sdk_level:
            for a in sel_apks:
                if a.min_sdk and a.min_sdk > dev.sdk_level:
                    problems.append(
                        f"{a.display_name} 要求最低 Android API {a.min_sdk}，"
                        f"设备 {dev.display_name} 只有 API {dev.sdk_level}")
    return problems


def storage_precheck(devices: list[DeviceInfo], apks: list[ApkInfo],
                     free_space_fn=None,
                     cancel: threading.Event | None = None) -> list[str]:
    """S1：存储空间预检。free_space_fn(device) -> 剩余字节数或 None（未知）。

    只拦截“明显不够”的情况（APK 总大小 > 剩余空间）；查不到剩余空间
    时放行，不占用一次安装尝试。free_space_fn 为 None 时用 AdbClient。
    """
    problems: list[str] = []
    sel_devs = [d for d in devices if d.is_selected]
    sel_apks = [a for a in apks if a.is_selected]
    total = sum(a.file_size for a in sel_apks)
    if total <= 0 or not sel_devs:
        return problems
    if free_space_fn is None:
        client = AdbClient()
        free_space_fn = lambda dev: client.free_space_bytes(dev.id, cancel=cancel)  # noqa: E731
    from ..utils import format_size
    for dev in sel_devs:
        try:
            free = free_space_fn(dev)
        except Exception as exc:  # noqa: BLE001 - 查不到不拦截
            log.debug("查 %s 剩余空间失败：%s", dev.id, exc)
            continue
        if free is None:
            continue
        if total > free:
            problems.append(
                f"空间不足：{dev.display_name} 剩余 {format_size(free)}，"
                f"要装的 APK 共 {format_size(total)}，还差 {format_size(total - free)}")
    return problems


class InstallEngine:
    """ADB 安装引擎。executor 可注入（测试用假执行器）。"""

    def __init__(self, adb_path: str, options: InstallOptions | None = None,
                 executor=None, on_task=None, on_log=None, on_engine=None,
                 client: AdbClient | None = None, verifier=None,
                 history_store=None):
        self.adb_path = adb_path
        self.options = options or InstallOptions()
        self._executor = executor  # fn(task, cancel) -> (ok, message, raw)
        self.on_task = on_task
        self.on_log = on_log
        self.on_engine = on_engine
        self._client = client
        # M1：verifier(task) -> VerificationStatus，可注入（测试用假核对）
        self._verifier = verifier
        self.history_store = history_store  # M5：有则每次运行结束自动记一条
        self.tasks: list[InstallTask] = []
        self.cancel_event = threading.Event()
        self._pauser = Pauser()
        self._canceller: TaskCanceller | None = None
        self._running = False
        self._global_sem = threading.Semaphore(self.options.global_concurrency)
        self._lock = threading.Lock()
        self._last_emit: dict[str, float] = {}
        self.summary = RunSummary(mode=InstallMode.ADB)

    @property
    def client(self) -> AdbClient:
        if self._client is None:
            self._client = AdbClient(self.adb_path)
        return self._client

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
        """只取消/跳过一个任务：排队的在边界处标 SKIPPED，在跑的杀进程后标 SKIPPED。"""
        found = False
        for t in self.tasks:
            if t.id == task_id:
                t.cancel_requested = True
                found = True
                break
        if self._canceller is not None:
            self._canceller.cancel_task(task_id)
        return found

    # -- 回调 -------------------------------------------------------------
    def _emit_task(self, task: InstallTask, force: bool = False) -> None:
        # P1-14：同一任务 100ms 内最多发一次（终态/状态变化用 force=True）
        if not self.on_task:
            return
        if not force:
            now = time.monotonic()
            if now - self._last_emit.get(task.id, 0) < 0.1:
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
                "total": self.summary.total, "success": self.summary.success,
                "pushed": self.summary.pushed, "failed": self.summary.failed,
                "skipped": self.summary.skipped,
                "verified": self.summary.verified,
                "mismatch": self.summary.mismatch,
                "unverified": self.summary.unverified,
                "split_success": self.summary.split_success,
                "split_failed": self.summary.split_failed,
                "duration": self.summary.duration,
                "cancelled": self.summary.cancelled,
                "paused": self.summary.paused,
                "by_mode": self.summary.by_mode}))

    # -- M1 装后核对 --------------------------------------------------------
    def _verify_one(self, task: InstallTask,
                    timeout: float = VERIFY_TIMEOUT) -> VerificationStatus:
        """核对一个任务：设备上版本 vs APK 版本。查不到/超时 -> UNVERIFIED。"""
        if self._verifier is not None:
            try:
                return self._verifier(task)
            except Exception as exc:  # noqa: BLE001 - 核对失败不改 SUCCESS
                log.debug("核对 %s 失败：%s", task.id, exc)
                return VerificationStatus.UNVERIFIED
        apk = task.apk
        dev = task.device
        if apk is None or dev is None or not apk.package_name:
            return VerificationStatus.UNVERIFIED
        try:
            vn, vc = self.client.get_installed_version(
                dev.id, apk.package_name, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 核对失败不改 SUCCESS
            log.debug("核对 %s 失败：%s", task.id, exc)
            return VerificationStatus.UNVERIFIED
        task.installed_version_name = vn
        task.installed_version_code = vc
        if vn is None and vc is None:
            return VerificationStatus.UNVERIFIED
        if apk.version_name is None and apk.version_code is None:
            return VerificationStatus.UNVERIFIED
        name_ok = (apk.version_name is None or vn is None
                   or apk.version_name == vn)
        code_ok = (apk.version_code is None or vc is None
                   or apk.version_code == vc)
        return (VerificationStatus.VERIFIED if (name_ok and code_ok)
                else VerificationStatus.MISMATCH)

    def verify_tasks(self, tasks: list[InstallTask],
                     timeout: float = VERIFY_TIMEOUT) -> list[InstallTask]:
        """手动核对一批已完成任务（M1：FTP 推包后有 ADB 时的事后核对也走这里）。

        并行查、每台超时 timeout 秒；只改 verification 标记，不改 status。
        """
        def _one(task: InstallTask) -> InstallTask:
            # P2-1：timeout 不再是死参，真传给 _verify_one。
            task.verification = self._verify_one(task, timeout=timeout)
            return task

        with ThreadPoolExecutor(max_workers=min(16, max(1, len(tasks)))) as ex:
            return list(ex.map(_one, tasks))

    # -- M6 卸载旧版再装 ----------------------------------------------------
    def uninstall_package(self, device_id: str, package: str,
                          keep_data: bool = False) -> tuple[bool, str]:
        """adb uninstall <包名>。只供单行“卸载旧版再装”调用；
        核心本身绝不批量自动卸载（二次确认在 UI 层）。"""
        return self.client.uninstall(device_id, package, keep_data=keep_data)

    def uninstall_and_reinstall(self, task: InstallTask,
                                keep_data: bool = False) -> tuple[bool, str]:
        """M6：卸载旧版，成功后自动重装一次。返回 (ok, message)。"""
        if task.device is None or task.apk is None or not task.apk.package_name:
            return False, "任务缺少设备或包名，无法卸载重装"
        ok, raw = self.uninstall_package(task.device.id, task.apk.package_name,
                                         keep_data=keep_data)
        if not ok:
            task.message = f"卸载旧版失败：{raw}"
            task.raw_output = raw
            return False, task.message
        # 重置后重装一次（走同一条 _execute 路径，含 M1 核对）
        task.status = InstallStatus.PENDING
        task.message = ""
        task.raw_output = ""
        task.started_at = 0.0
        task.ended_at = 0.0
        task.progress = 0.0
        task.verification = VerificationStatus.UNCHECKED
        task.attempts = 0
        # P2-2：① 按设备连接类型取并发（USB 用 usb_concurrency，
        # 其余用 wifi_concurrency），不再恒用 usb_concurrency；
        # ② 重置 cancel_requested，否则曾被单任务取消过的任务重装时会
        # 立刻又被标 SKIPPED；③ 进 _run_one 前清 cancel_event——
        # 上一批取消后事件仍置位时，直接调本函数也不应立刻判取消。
        # （run() 开头也会 clear，这里是直接调用本函数时的兜底。）
        task.cancel_requested = False
        if self._canceller is not None:
            self._canceller.drop(task.id)
        self.cancel_event.clear()
        per = (self.options.usb_concurrency
               if task.device.connection_type == ConnectionType.USB
               else self.options.wifi_concurrency)
        sem = threading.Semaphore(max(1, per))
        self._run_one(task, sem)
        return task.status == InstallStatus.SUCCESS, task.message

    # -- 运行 -------------------------------------------------------------
    def run(self, tasks: list[InstallTask]) -> RunSummary:
        self.tasks = tasks
        self.cancel_event.clear()
        self._canceller = TaskCanceller(self.cancel_event)
        self._running = True
        self.summary = RunSummary(mode=InstallMode.ADB, total=len(tasks),
                                  started_at=time.monotonic())
        self._emit_engine("started")
        # 按 device id 字符串分组（B11）
        groups: dict[str, list[InstallTask]] = {}
        for t in tasks:
            groups.setdefault(t.device.id if t.device else "", []).append(t)

        def _device_worker(dev_tasks: list[InstallTask]) -> None:
            dev = dev_tasks[0].device
            # P2-7：device 为 None 的任务绝不能让整批抛 AttributeError——
            # 该组任务直接标 FAILED（人话原因），其余设备组继续跑。
            if dev is None:
                for t in dev_tasks:
                    t.status = InstallStatus.FAILED
                    t.message = "任务缺少设备信息，无法安装"
                    self._finish_task(t)
                return
            per = (self.options.usb_concurrency
                   if dev.connection_type == ConnectionType.USB
                   else self.options.wifi_concurrency)
            sem = threading.Semaphore(max(1, per))
            with ThreadPoolExecutor(max_workers=max(1, per)) as ex:
                list(ex.map(lambda t: self._run_one(t, sem), dev_tasks))

        with ThreadPoolExecutor(max_workers=max(1, len(groups))) as ex:
            list(ex.map(_device_worker, groups.values()))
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
        except Exception as exc:  # noqa: BLE001 - 历史写失败不影响安装结果
            log.warning("写安装历史失败：%s", exc)

    def _run_one(self, task: InstallTask, per_device_sem: threading.Semaphore) -> None:
        # S4：该任务被单任务取消 -> 直接标 SKIPPED（只 emit 一次，见 P1-14）
        if (self._canceller is not None and self._canceller.is_cancelled(task.id)) \
                or task.cancel_requested:
            task.status = InstallStatus.SKIPPED
            task.message = "已跳过（单任务取消）"
            self._finish_task(task)
            return
        if self.cancel_event.is_set():
            task.status = InstallStatus.SKIPPED
            task.message = "已取消"
            self._finish_task(task)
            return
        # M10：暂停时在此等 resume；在跑的任务不受影响，排队的保持 PENDING
        if not self._pauser.wait_if_paused(cancel=self.cancel_event):
            task.status = InstallStatus.SKIPPED
            task.message = "已取消"
            self._finish_task(task)
            return
        if self._canceller is not None and self._canceller.is_cancelled(task.id):
            task.status = InstallStatus.SKIPPED
            task.message = "已跳过（单任务取消）"
            self._finish_task(task)
            return
        with per_device_sem:
            with self._global_sem:
                self._execute(task)

    # -- M8 分包安装 ------------------------------------------------------
    def _resolve_bundletool(self) -> str | None:
        """本次运行的 bundletool 路径（显式配置优先，其次自动查找）。"""
        if not hasattr(self, "_bundletool_cache"):
            self._bundletool_cache = find_bundletool(
                adb_path=self.adb_path,
                explicit=self.options.bundletool_path)
        return self._bundletool_cache

    def _execute_split(self, task: InstallTask,
                       task_cancel) -> tuple[bool, str, str]:
        """分包任务：有 bundletool 就调 install-apks；没有就明确失败，
        消息含下载链接，且不执行任何安装（绝不假装能装）。"""
        apk = task.apk
        bundletool = self._resolve_bundletool()
        if bundletool is None:
            msg = missing_bundletool_message(apk.file_name if apk else "")
            self._emit_log(f"[{task.device.id}] 分包缺少 bundletool："
                           f"{apk.path if apk else ''}")
            return False, msg, ""
        ok, message, raw = install_split_apks(
            bundletool, apk.path, task.device.id, adb_path=self.adb_path,
            cancel=task_cancel,
            on_line=lambda line: self._emit_log(
                f"[{task.device.id}] {line}"))
        # 结果消息统一打“【分包】”标记，与普通安装在结果里一眼区分
        return ok, f"【分包】{message}", raw

    def _execute(self, task: InstallTask) -> None:
        task.status = InstallStatus.RUNNING
        task.progress = None  # ADB 安装：不定态，不伪造百分比
        task.started_at = time.monotonic()
        task.attempts += 1
        self._emit_task(task, force=True)
        # S4：每任务一个取消事件（全局取消会自动联动置位）
        task_cancel = (self._canceller.event_for(task.id)
                       if self._canceller is not None else self.cancel_event)
        if self.cancel_event.is_set():
            task.status = InstallStatus.SKIPPED
            task.message = "已取消"
            self._finish_task(task)
            return
        try:
            if task.apk is not None and task.apk.is_split:
                # M8：分包不走 adb install，改走 bundletool（核心扩展点）
                ok, message, raw = self._execute_split(task, task_cancel)
            elif self._executor is not None:
                ok, message, raw = self._executor(task, task_cancel)
            else:
                ok, message, raw = install_apk(
                    self.adb_path, task.device.id, task.apk,
                    replace=self.options.replace, grant=self.options.grant,
                    downgrade=self.options.downgrade,
                    test_only=self.options.test_only,
                    launch_after=self.options.launch_after,
                    cancel=task_cancel,
                    on_line=lambda line, _s: self._emit_log(
                        f"[{task.device.id}] {line}"))
            task.message = message
            task.raw_output = raw
            task.status = InstallStatus.SUCCESS if ok else InstallStatus.FAILED
        except AdbCancelledError:
            task.status = InstallStatus.SKIPPED
            task.message = "已取消"
        except AdbTimeoutError as exc:
            task.status = InstallStatus.FAILED
            task.message = f"安装超时（300 秒）。大 APK 或 WiFi 较慢时可能超时，换 USB 或分批重试"
            task.raw_output = exc.raw_output
        except InstallFailed as exc:
            task.status = InstallStatus.FAILED
            task.message = exc.message
            task.raw_output = exc.raw_output
        except Exception as exc:  # noqa: BLE001
            task.status = InstallStatus.FAILED
            task.message = str(exc)
            task.raw_output = str(exc)
        # M1：安装成功后核对版本。先定安装结束时间（核对不计入安装耗时），
        # 再核对；核对只追加 verification 标记，绝不改 SUCCESS。
        if task.status == InstallStatus.SUCCESS and self.options.verify_after_install:
            task.ended_at = time.monotonic()
            task.verification = self._verify_one(task)
            if task.verification == VerificationStatus.VERIFIED:
                task.message = f"{task.message}（已核对版本一致）"
            elif task.verification == VerificationStatus.MISMATCH:
                got = task.installed_version_name or "?"
                task.message = (f"{task.message}（版本不符：设备上是 {got}，"
                                f"要装的是 {task.apk.version_name or '?' }）")
            else:
                task.message = f"{task.message}（无法核对设备上版本）"
        self._finish_task(task)

    def _finish_task(self, task: InstallTask) -> None:
        if not task.ended_at:
            task.ended_at = time.monotonic()
        # P2-2：FAILED 任务的 progress 不置 1.0（失败行满格进度条会误读）
        if task.status in (InstallStatus.SUCCESS, InstallStatus.PUSHED,
                           InstallStatus.SKIPPED):
            task.progress = 1.0
        with self._lock:
            if task.status == InstallStatus.SUCCESS:
                self.summary.success += 1
            elif task.status == InstallStatus.PUSHED:
                self.summary.pushed += 1
            elif task.status == InstallStatus.FAILED:
                self.summary.failed += 1
            elif task.status == InstallStatus.SKIPPED:
                self.summary.skipped += 1
            elif task.status == InstallStatus.UNVERIFIED:
                self.summary.unverified += 1
            # M8：分包 memo 计数（同时已计入 success/failed；普通成功 =
            # success - split_success）。BatchEngine 合并时透传 split_*
            #（v4 已修，见 batch_engine.py 合并循环）。
            if task.apk is not None and task.apk.is_split:
                if task.status == InstallStatus.SUCCESS:
                    self.summary.split_success += 1
                elif task.status == InstallStatus.FAILED:
                    self.summary.split_failed += 1
            if task.verification == VerificationStatus.VERIFIED:
                self.summary.verified += 1
            elif task.verification == VerificationStatus.MISMATCH:
                self.summary.mismatch += 1
            elif (task.verification == VerificationStatus.UNVERIFIED
                  and task.status != InstallStatus.UNVERIFIED):
                # 状态已是 UNVERIFIED 的任务只计一次，不重复计
                self.summary.unverified += 1
        self._emit_task(task, force=True)

    def cancel(self) -> None:
        """真取消：置位事件，在跑的 run_adb 会杀进程；排队的标 SKIPPED。"""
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
            t.verification = VerificationStatus.UNCHECKED
            t.installed_version_name = None
            t.installed_version_code = None
            t.cancel_requested = False
        return failed

    def failed_tasks(self) -> list[InstallTask]:
        return [t for t in self.tasks
                if t.status in (InstallStatus.FAILED, InstallStatus.UNVERIFIED)]
