"""每任务取消（S4）与暂停（M10）共用的小工具。核心不 import Qt/Tk。

TaskCanceller：每个任务一个取消事件；整批取消（全局事件置位）时，
后台线程把所有在跑任务的事件一并置位；单任务取消只置位该任务的事件。
"""
from __future__ import annotations

import threading


class TaskCanceller:
    """task_id -> 取消事件。全局事件置位时自动联动所有任务事件。"""

    def __init__(self, global_event: threading.Event):
        self._global = global_event
        self._events: dict[str, threading.Event] = {}
        self._cancelled_ids: set[str] = set()
        self._lock = threading.Lock()
        self._watcher_started = False

    def event_for(self, task_id: str) -> threading.Event:
        with self._lock:
            ev = self._events.get(task_id)
            if ev is None:
                ev = threading.Event()
                if self._global.is_set() or task_id in self._cancelled_ids:
                    ev.set()
                self._events[task_id] = ev
            if not self._watcher_started:
                self._watcher_started = True
                threading.Thread(target=self._watch_global, daemon=True).start()
            return ev

    def _watch_global(self) -> None:
        self._global.wait()
        with self._lock:
            events = list(self._events.values())
        for ev in events:
            ev.set()

    def cancel_task(self, task_id: str) -> bool:
        """单任务取消：置位该任务事件并记录 id。返回该任务是否曾登记过。"""
        with self._lock:
            self._cancelled_ids.add(task_id)
            ev = self._events.get(task_id)
        if ev is not None:
            ev.set()
            return True
        return False

    def is_cancelled(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._cancelled_ids

    def drop(self, task_id: str) -> None:
        with self._lock:
            self._events.pop(task_id, None)
            self._cancelled_ids.discard(task_id)


class Pauser:
    """M10 暂停：置位后任务在边界处等待，resume() 继续。

    wait_if_paused() 在每个任务开始前调用；在跑的任务不受影响
    （跑完当前这一个才停），排队的任务保持 PENDING。
    """

    def __init__(self):
        self.pause_event = threading.Event()

    def pause(self) -> None:
        self.pause_event.set()

    def resume(self) -> None:
        self.pause_event.clear()

    @property
    def is_paused(self) -> bool:
        return self.pause_event.is_set()

    def wait_if_paused(self, cancel: threading.Event | None = None,
                       poll_seconds: float = 0.1) -> bool:
        """暂停时等待；返回 True 表示等到了 resume，False 表示等到了取消。"""
        while self.pause_event.is_set():
            if cancel is not None and cancel.is_set():
                return False
            self.pause_event.wait(timeout=poll_seconds)
        return True
