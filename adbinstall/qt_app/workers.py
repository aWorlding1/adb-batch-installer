"""Qt 侧桥接：QObject + Signal，把核心回调翻译成 Qt 信号（架构 §6.4）。

铁律：禁止在引擎线程直接操作控件。所有后台工作只发信号，
主窗口的槽函数（UI 线程）才碰控件。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal

from . import core_adapter as core


class CallbackBridge(QObject):
    """核心事件 -> Qt 信号的通用桥（核心只发回调时用它中转）。

    核心侧调用 bridge.on_task_event(...) 等方法（任意线程），
    Qt 信号保证槽函数在 UI 线程执行。
    """

    task_event = Signal(dict)    # {task_id, status, message, progress, completed, total}
    log_event = Signal(str, str)  # (text, level)
    engine_event = Signal(dict)  # {kind: started|finished|cancelled, summary: {...}}

    def on_task_event(self, event) -> None:
        if isinstance(event, dict):
            self.task_event.emit(event)
        else:
            status = getattr(event, "status", "")
            if hasattr(status, "value"):  # InstallStatus 是 str Enum，取 "SUCCESS" 这类值
                status = status.value
            self.task_event.emit({
                "task_id": getattr(event, "task_id", ""),
                "status": status,
                "message": getattr(event, "message", ""),
                "progress": getattr(event, "progress", None),
                "bytes_sent": getattr(event, "bytes_sent", 0),
                "bytes_total": getattr(event, "bytes_total", 0),
                "completed": getattr(event, "completed", 0),
                "total": getattr(event, "total", 0),
            })

    def on_log_event(self, text: str, level: str = "info") -> None:
        self.log_event.emit(text, level)

    def on_engine_event(self, kind: str, summary: dict | None = None) -> None:
        self.engine_event.emit({"kind": kind, "summary": summary or {}})


class _BaseWorker(QObject):
    finished = Signal()
    error = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()


# 存活线程/worker 注册表：QThread 和 worker 的引用必须保留到
# thread.finished 之后。
# 若在 worker.finished 里就把引用置空，线程事件循环可能还没停，
# Shiboken 会删掉仍在运行的 QThread，Qt 直接 abort（实测崩溃根因）。
# 更隐蔽的是 worker 本身：若调用方只用局部变量持有 worker，
# 函数返回后 worker 即被 GC，Shiboken 删掉 QObject，
# thread.started 的槽随之消失，线程空转、run() 永不执行、
# finished 永不发出（实测：_AdbCheckWorker 徽章一直卡在“检测中…”）。
# 所以 run_in_thread 必须同时持有 worker，直到线程结束。
_LIVE_THREADS: list[QThread] = []
_LIVE_WORKERS: dict[QThread, QObject] = {}


def run_in_thread(worker: QObject) -> QThread:
    """把 worker 移入 QThread 并启动；返回 thread。

    注意：worker.finished -> thread.quit 必须用 DirectConnection。
    QThread 对象住在主线程，AutoConnection 会把 quit() 排队到主线程事件
    循环；若主循环当时没在泵（测试里常见），quit 永远不到，线程一直跑，
    进程退出时析构仍在运行的 QThread 就会 abort（"QThread: Destroyed
    while thread is still running"）。QThread::quit() 本身是线程安全的，
    直接在 worker 线程里调即可。
    """
    thread = QThread()
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    worker.finished.connect(thread.quit, Qt.DirectConnection)
    worker.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)
    thread.finished.connect(
        lambda: _LIVE_THREADS.remove(thread) if thread in _LIVE_THREADS else None)
    thread.finished.connect(lambda: _LIVE_WORKERS.pop(thread, None))
    _LIVE_THREADS.append(thread)
    _LIVE_WORKERS[thread] = worker
    thread.start()
    return thread


class ApkParseWorker(_BaseWorker):
    """后台逐个解析 APK 元数据（UX M4 / 架构 §4.3）。"""

    parsed = Signal(dict)  # {path, info: ApkInfo}

    def __init__(self, paths: list[str]) -> None:
        super().__init__()
        self.paths = paths

    def run(self) -> None:
        try:
            for p in self.paths:
                if self.cancelled:
                    break
                try:
                    info = core.parse_apk(p)
                except Exception as exc:
                    info = core.ApkInfo(path=p, file_name=Path(p).name,
                                        file_size=Path(p).stat().st_size if Path(p).exists() else 0,
                                        parse_status="FAILED", parse_error=str(exc))
                self.parsed.emit({"path": p, "info": info})
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class FolderScanWorker(_BaseWorker):
    """文件夹递归找 APK（后台线程，上限 5000 个文件，跳过符号链接目录）。"""

    found = Signal(list)  # [paths]
    progress = Signal(int)  # 已扫文件数

    def __init__(self, folder: str) -> None:
        super().__init__()
        self.folder = folder

    def run(self) -> None:
        try:
            apks: list[str] = []
            scanned = 0
            for root, dirs, files in os.walk(self.folder):
                dirs[:] = [d for d in dirs
                           if not os.path.islink(os.path.join(root, d))]
                if self.cancelled:
                    break
                for f in files:
                    scanned += 1
                    if scanned % 200 == 0:
                        self.progress.emit(scanned)
                    if f.lower().endswith(".apk"):
                        apks.append(os.path.join(root, f))
                        if len(apks) >= 5000:
                            break
                if len(apks) >= 5000:
                    break
            self.found.emit(apks)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class DeviceRefreshWorker(_BaseWorker):
    """刷新设备：核心 DeviceManager.refresh（并行取属性，进度回调）。

    本机无 adb 时返回空列表（界面显示 ADB 不可用引导），不算错误。
    """

    progress = Signal(int, int)  # (done, total)
    devices = Signal(list)

    def run(self) -> None:
        try:
            self.progress.emit(0, 1)
            result = core.refresh_devices(
                cancel=self._cancel,
                on_progress=lambda d, t: self.progress.emit(d, t))
            self.devices.emit(result or [])
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class FtpScanWorker(_BaseWorker):
    """局域网 FTP 扫描（架构 §9）：P1-1 改调核心 scan_with_cache——
    先快速确认缓存里的 IP（经 on_result 先回传），再全扫补新设备；
    缓存落盘到设置目录（core_adapter._scan_cache_path）。"""

    found = Signal(dict)              # 单个 FtpScanResult（转 dict）
    progress = Signal(int, int, int, float)  # (scanned, total, found_count, elapsed_s)
    scan_finished = Signal(list)

    def __init__(self, subnet: str, port: int = 2121, adb_devices: list | None = None) -> None:
        super().__init__()
        self.subnet = subnet
        self.port = port
        self.adb_devices = adb_devices or []
        self.started_at = time.time()
        self.last_elapsed = 0.0

    def _to_dict(self, r) -> dict:
        return {
            "host": r.host, "port": r.port, "banner": r.banner,
            "auth_required": r.auth_required,
            "matched_device_id": getattr(r, "matched_device_id", None),
            # P1-14：rtt_ms 有就接上，没有就不填（界面不显示该字段）
            "rtt_ms": getattr(r, "rtt_ms", None),
        }

    def run(self) -> None:
        try:
            ports = (self.port, 21) if self.port != 21 else (21,)

            def _on_batch(batch) -> None:
                for r in batch:
                    self.found.emit(self._to_dict(r))

            def _on_progress(s, t, f) -> None:
                self.last_elapsed = time.time() - self.started_at
                self.progress.emit(s, t, f, self.last_elapsed)

            results = core.scan_with_cache(
                self.subnet, ports=ports,
                workers=int(core.settings.get("scan_workers", 64)),
                tcp_timeout=float(core.settings.get("scan_tcp_timeout", 0.5)),
                cancel_event=self._cancel,
                on_result=_on_batch,
                on_progress=_on_progress,
                adb_devices=self.adb_devices,
            )
            self.scan_finished.emit([self._to_dict(r) for r in results])
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class FtpListWorker(_BaseWorker):
    """S2：后台列出设备 FTP 远程目录（核心 FtpConnection.list_remote_dir）。

    失败时发 failed（调用方回落手填，不卡住）。"""

    done = Signal(list, str)  # (entries [{name, size, is_dir}], remote_dir)
    failed = Signal(str)

    def __init__(self, endpoint: dict, remote_dir: str = "") -> None:
        super().__init__()
        self.endpoint = endpoint
        self.remote_dir = remote_dir

    def run(self) -> None:
        try:
            entries = core.list_remote_dir(self.endpoint, self.remote_dir)
            self.done.emit(entries, self.remote_dir)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class WifiConnectWorker(_BaseWorker):
    done = Signal(bool, str, object)  # (ok, raw, DeviceInfo|None)

    def __init__(self, addr: str) -> None:
        super().__init__()
        self.addr = addr

    def run(self) -> None:
        try:
            ok, text, dev = core.connect_wifi(self.addr)
            self.done.emit(ok, text, dev)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class PairWorker(_BaseWorker):
    done = Signal(bool, str, object)  # (ok, raw, DeviceInfo|None)

    def __init__(self, pair_host: str, code: str) -> None:
        super().__init__()
        self.pair_host = pair_host
        self.code = code

    def run(self) -> None:
        try:
            ok, text, dev = core.pair_device(self.pair_host, self.code,
                                             cancel=self._cancel)
            self.done.emit(ok, text, dev)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class MdnsWorker(_BaseWorker):
    found = Signal(list)

    def run(self) -> None:
        try:
            self.found.emit(core.discover_mdns())
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class FtpTestWorker(_BaseWorker):
    done = Signal(bool, str)

    def __init__(self, host: str, port: int, user: str, password: str, remote_dir: str = "") -> None:
        super().__init__()
        self.host, self.port, self.user, self.password, self.remote_dir = (
            host, port, user, password, remote_dir)

    def run(self) -> None:
        try:
            ok, msg = core.test_ftp_connection(
                self.host, self.port, self.user, self.password, self.remote_dir)
            self.done.emit(ok, msg)
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class DisconnectWorker(_BaseWorker):
    """P0-3：断开 WiFi 设备（核心 DeviceManager.disconnect，后台线程做）。"""

    done = Signal(bool)  # 是否成功断开

    def __init__(self, device) -> None:
        super().__init__()
        self.device = device

    def run(self) -> None:
        try:
            self.done.emit(bool(core.disconnect_device(self.device)))
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class InstalledVersionWorker(_BaseWorker):
    """M1/M4：后台逐台查已装版本（核心 AdbClient.get_installed_version，
    60 秒缓存由 core_adapter 管）。每查到一对就发一次，界面逐行更新。"""

    one_result = Signal(str, str, object, object)  # (device_id, package, ver_name, ver_code)
    # all_done 的值是 {(device_id, package): (ver_name, ver_code)}，
    # 键是元组，Signal(dict) 转 QVariantMap 要求 str 键会失败
    # （"_pythonToCppCopy: Cannot copy-convert (dict) to C++"），
    # 所以这里用 object，槽函数反正忽略参数。
    all_done = Signal(object)

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        super().__init__()
        self.pairs = pairs

    def run(self) -> None:
        results: dict = {}
        try:
            for device_id, package in self.pairs:
                if self.cancelled:
                    break
                if not package:
                    continue
                try:
                    ver = core.get_installed_version(device_id, package)
                except Exception:
                    ver = (None, None)
                results[(device_id, package)] = ver
                self.one_result.emit(device_id, package, ver[0], ver[1])
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.all_done.emit(results)
            self.finished.emit()


class FtpProbeWorker(_BaseWorker):
    """P1-6：对单个 IP 做轻量 FTP 探测（复用核心扫描探针逻辑）。"""

    done = Signal(object)  # dict | None

    def __init__(self, host: str) -> None:
        super().__init__()
        self.host = host

    def run(self) -> None:
        try:
            self.done.emit(core.probe_ftp(self.host))
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.finished.emit()


class InstallRunner(_BaseWorker):
    """安装 / 推包执行桥（真实核心引擎）。

    构造时传入已建好的任务列表（与结果表行 id 一一对应，不重建）；
    引擎在构造时注入回调（TaskEvent/LogEvent/EngineEvent dataclass），
    本桥只把它们经 CallbackBridge 转成 Qt 信号 —— 引擎线程绝不碰控件。

    模式 "MIXED"（M3）：两组都有时走核心 BatchEngine（ADB 组与 FTP 组并行，
    统一汇总/取消/暂停，只发一次合并的 finished 事件）；只有一组时直接跑
    该组引擎；BatchEngine 不可用时退回两段串行。
    暂停（M10）：引擎提供 pause()/resume()/is_paused（核心已落地），
    request_pause/request_resume 直接调引擎方法；_paused 事件另作
    混合串行退路的段间门与界面状态。
    """

    bridge: CallbackBridge

    def __init__(self, tasks, mode: str, options: dict,
                 bridge: CallbackBridge | None = None,
                 endpoints: dict | None = None) -> None:
        super().__init__()
        self.tasks = tasks
        self.mode = mode
        self.options = options
        self.bridge = bridge or CallbackBridge()
        self.endpoints = endpoints or {}
        self.engine = None
        self._engines: list = []
        self._paused = threading.Event()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def pause_supported(self) -> bool:
        """当前引擎是否支持中途暂停（有 pause_event 或 pause() 方法）。"""
        eng = self.engine
        return eng is not None and (
            hasattr(eng, "pause_event") or callable(getattr(eng, "pause", None)))

    def _callbacks(self):
        return {
            "on_task": self.bridge.on_task_event,
            "on_log": lambda ev: self.bridge.on_log_event(ev.text, ev.level),
            "on_engine": lambda ev: self.bridge.on_engine_event(ev.kind, ev.summary),
        }

    def run(self) -> None:
        try:
            cbs = self._callbacks()
            if str(self.mode).upper() == "MIXED":
                adb_tasks = [t for t in self.tasks
                             if str(getattr(t.mode, "value", t.mode)).upper() == "ADB"]
                ftp_tasks = [t for t in self.tasks
                             if str(getattr(t.mode, "value", t.mode)).upper() == "FTP"]
                if adb_tasks and ftp_tasks:
                    # 两组都有：核心 BatchEngine 并行跑，只发一次合并 finished。
                    batch = None
                    try:
                        adb_engine = core.make_adb_engine(
                            self.options, on_task=cbs["on_task"],
                            on_log=cbs["on_log"], on_engine=None)
                        ftp_engine = core.make_ftp_engine(
                            self.endpoints,
                            int(self.options.get("ftp_concurrency", 3)),
                            on_task=cbs["on_task"], on_log=cbs["on_log"],
                            on_engine=None)
                        batch = core.make_batch_engine(
                            adb_engine, ftp_engine,
                            on_task=cbs["on_task"], on_log=cbs["on_log"],
                            on_engine=cbs["on_engine"])
                    except Exception as exc:  # noqa: BLE001 - 退回两段串行
                        self.bridge.on_log_event(
                            f"混合引擎不可用，退回两段串行：{exc}", "warning")
                    if batch is not None:
                        self.engine = batch
                        self._engines.append(batch)
                        batch.run(self.tasks)
                    else:
                        self._run_mixed_sequential(adb_tasks, ftp_tasks, cbs)
                elif adb_tasks:
                    engine = core.make_adb_engine(self.options, **cbs)
                    self.engine = engine
                    self._engines.append(engine)
                    engine.run(adb_tasks)
                elif ftp_tasks:
                    engine = core.make_ftp_engine(
                        self.endpoints, int(self.options.get("ftp_concurrency", 3)),
                        **cbs)
                    self.engine = engine
                    self._engines.append(engine)
                    engine.run(ftp_tasks)
                else:
                    self.bridge.on_engine_event("finished", {})
            elif str(self.mode).upper() == "FTP":
                engine = core.make_ftp_engine(
                    self.endpoints, int(self.options.get("ftp_concurrency", 3)),
                    **cbs)
                self.engine = engine
                self._engines.append(engine)
                engine.run(self.tasks)  # 阻塞；回调经信号发往 UI 线程
            else:
                engine = core.make_adb_engine(self.options, **cbs)
                self.engine = engine
                self._engines.append(engine)
                engine.run(self.tasks)  # 阻塞；回调经信号发往 UI 线程
        except FileNotFoundError as exc:
            self.bridge.on_engine_event("failed", {"message": str(exc)})
        except Exception as exc:
            self.bridge.on_engine_event("failed", {"message": str(exc)})
        finally:
            self.finished.emit()

    def _run_mixed_sequential(self, adb_tasks, ftp_tasks, cbs) -> None:
        """两段串行退路（BatchEngine 不可用时）：子引擎 finished 事件过滤，
        两段都跑完再发一次。"""
        sub_cbs = dict(cbs)
        sub_cbs["on_engine"] = lambda ev: (
            self.bridge.on_engine_event(ev.kind, ev.summary)
            if ev.kind not in ("finished", "cancelled") else None)
        if adb_tasks:
            engine = core.make_adb_engine(self.options, **sub_cbs)
            self.engine = engine
            self._engines.append(engine)
            engine.run(adb_tasks)
        self._wait_if_paused()
        if ftp_tasks and not self.cancelled:
            engine = core.make_ftp_engine(
                self.endpoints, int(self.options.get("ftp_concurrency", 3)),
                **sub_cbs)
            self.engine = engine
            self._engines.append(engine)
            engine.run(ftp_tasks)
        self.bridge.on_engine_event(
            "cancelled" if self.cancelled else "finished", {})

    def _wait_if_paused(self) -> None:
        while self._paused.is_set() and not self.cancelled:
            time.sleep(0.2)

    def request_pause(self) -> bool:
        """M10 暂停：调引擎 pause()（核心已落地），排队的任务保持等待。

        返回引擎是否支持中途暂停。BatchEngine/InstallEngine/FtpPushEngine
        都有 pause()；只有串行退路且引擎不支持时，暂停才只在段间生效。
        """
        self._paused.set()
        supported = False
        for eng in list(self._engines):
            ev = getattr(eng, "pause_event", None)
            if ev is not None:
                try:
                    ev.set()
                    supported = True
                except Exception:
                    pass
            elif callable(getattr(eng, "pause", None)):
                try:
                    eng.pause()
                    supported = True
                except Exception:
                    pass
        return supported

    def request_resume(self) -> None:
        """M10 续跑：清掉暂停事件继续跑。"""
        self._paused.clear()
        for eng in list(self._engines):
            ev = getattr(eng, "pause_event", None)
            if ev is not None:
                try:
                    ev.clear()
                except Exception:
                    pass
            elif callable(getattr(eng, "resume", None)):
                try:
                    eng.resume()
                except Exception:
                    pass

    def request_cancel(self) -> None:
        self.cancel()
        for eng in list(self._engines):
            if hasattr(eng, "cancel"):
                try:
                    eng.cancel()
                except Exception:
                    pass
        engine = self.engine
        if engine is not None and engine not in self._engines and hasattr(engine, "cancel"):
            try:
                engine.cancel()
            except Exception:
                pass

    def cancel_task(self, task_id: str) -> bool:
        """P1-4：只跳过一个任务。先问已建好的引擎（在跑的杀进程后标 SKIPPED、
        排队的在边界标 SKIPPED）；引擎还没建好时，直接在共享的任务对象上
        置 cancel_requested，引擎起跑后 _run_one 开头即检查该标志。"""
        for eng in list(self._engines):
            if eng is not None and hasattr(eng, "cancel_task"):
                try:
                    if eng.cancel_task(task_id):
                        return True
                except Exception:
                    pass
        engine = self.engine
        if engine is not None and engine not in self._engines \
                and hasattr(engine, "cancel_task"):
            try:
                if engine.cancel_task(task_id):
                    return True
            except Exception:
                pass
        for t in self.tasks:
            if getattr(t, "id", "") == task_id:
                t.cancel_requested = True
                return True
        return False
