"""M9：USB 插拔自动刷新（核心层）——`adb track-devices` 后台监听。

只负责“设备集合变化”事件，不直接改任何 UI 状态：
- 后台线程跑 `adb track-devices`，逐行解析设备状态；
- 去抖 500ms（默认）：一串连续变化只发一次事件；
- 设备上下线时调 on_change(snapshot)，snapshot 为 {device_id: state}，
  state 取 "device" / "offline" / "unauthorized" / "unknown"；
- 监听线程可 start()/stop()；adb server 重启后监听进程退出时自动重建
  （默认最多重建 3 次，超限或 adb 本身找不到时调 on_error 明确报错）；
- 默认关闭：是否启用由配置项 track_devices_enabled 控制，UI 开关另接。

track-devices 的输出语义：adb 在设备集合每次变化时重发完整列表，
所以同一“批”（两次输出之间隔 > 去抖间隔才算新一批）内的行构成一份
完整快照——新一批到达时先清空旧集合再应用本批的行；单批内多行到达
间隔很短时按同一批累积。这一假设写在 _BURST 逻辑里，见 _on_line。
"""
from __future__ import annotations

import subprocess
import threading
import time

from ..logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_DEBOUNCE_SECONDS = 0.5
DEFAULT_MAX_RESTARTS = 3


def parse_track_line(line: str) -> tuple[str, str] | None:
    """解析 track-devices 的一行：`序列号<TAB>状态` -> (id, state)。

    状态归一化为 device/offline/unauthorized/unknown；空行、标题行、
    只有序列号没有状态的行返回 None。
    """
    parts = (line or "").strip().split()
    if len(parts) < 2:
        return None
    if parts[0] == "List" and parts[1] == "of":
        return None  # `adb devices` 的标题行（track-devices 本身不输出，防御性跳过）
    dev_id, state = parts[0], parts[1].lower()
    if state not in ("device", "offline", "unauthorized"):
        state = "unknown"
    return dev_id, state


class DeviceWatcher:
    """`adb track-devices` 监听线程（只发事件，不碰 UI）。"""

    def __init__(self, adb_path: str,
                 on_change=None, on_error=None,
                 debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
                 max_restarts: int = DEFAULT_MAX_RESTARTS,
                 process_factory=None):
        self.adb_path = adb_path
        self.on_change = on_change
        self.on_error = on_error
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self.max_restarts = max(0, int(max_restarts))
        # process_factory(adb_path) -> 进程对象（须有 stdout.readline /
        # poll / terminate / wait；测试用 fake 进程注入，不依赖真机）。
        self._process_factory = process_factory
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._current: dict[str, str] = {}
        self._last_emitted: dict[str, str] = {}
        self._last_line_at: float = 0.0
        self._timer: threading.Timer | None = None
        self._restarts = 0

    # -- 生命周期 ---------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def restarts(self) -> int:
        return self._restarts

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._current)

    def start(self) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._restarts = 0
        self._thread = threading.Thread(target=self._watch_loop,
                                        name="adb-track-devices", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._cancel_timer()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)
        self._thread = None

    # -- 内部 -------------------------------------------------------------
    def _spawn(self):
        if self._process_factory is not None:
            return self._process_factory(self.adb_path)
        return subprocess.Popen(
            [self.adb_path, "track-devices"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1)

    def _report_error(self, message: str) -> None:
        log.error("设备插拔监听：%s", message)
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:  # noqa: BLE001 - 回调异常不炸监听线程
                log.exception("设备插拔监听 on_error 回调异常")

    def _watch_loop(self) -> None:
        """主循环：起进程 -> 读行 -> 进程退出且未 stop 时按策略重建/报错。"""
        while not self._stop.is_set():
            try:
                proc = self._spawn()
            except Exception as exc:  # noqa: BLE001 - adb 找不到即明确报错
                self._report_error(f"无法启动 adb track-devices：{exc}")
                return
            try:
                self._read_lines(proc)
            except Exception as exc:  # noqa: BLE001 - 读流异常按进程退出处理
                log.debug("设备插拔监听读流异常：%s", exc)
            finally:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    pass
            if self._stop.is_set():
                return
            # 进程意外退出：adb server 重启后监听能恢复——先重建；
            # 重建次数用完则明确报错并停掉，不无限自旋。
            if self._restarts >= self.max_restarts:
                self._report_error(
                    f"adb track-devices 进程已退出且重建 {self._restarts} 次后"
                    "仍失败，监听已停止（adb server 可能未运行，请检查后重开）")
                return
            self._restarts += 1
            log.warning("adb track-devices 进程退出，第 %d 次重建监听…",
                        self._restarts)
            if self._stop.wait(timeout=0.5):
                return

    def _read_lines(self, proc) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            return
        while not self._stop.is_set():
            try:
                line = stdout.readline()
            except Exception:  # noqa: BLE001 - 流断了按进程退出处理
                return
            if not line:
                # EOF：进程退出（adb server 重启时就会这样）
                return
            parsed = parse_track_line(line)
            if parsed is not None:
                self._on_line(*parsed)

    def _on_line(self, dev_id: str, state: str) -> None:
        now = time.monotonic()
        with self._lock:
            # 新一批完整列表到达（距上一行超过去抖间隔）：先清空旧集合，
            # 再应用本批的行；同批内的行间隔短，按同一批累积。
            if self._last_line_at and now - self._last_line_at > self.debounce_seconds:
                self._current = {}
            self._last_line_at = now
            self._current[dev_id] = state
        self._schedule_emit()

    def _schedule_emit(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.debounce_seconds, self._emit)
            self._timer.daemon = True
            self._timer.start()

    def _cancel_timer(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _emit(self) -> None:
        snap = self.snapshot()
        with self._lock:
            self._timer = None
            if snap == self._last_emitted:
                return
            self._last_emitted = dict(snap)
        if self.on_change:
            try:
                self.on_change(dict(snap))
            except Exception:  # noqa: BLE001 - 回调异常不炸监听线程
                log.exception("设备插拔监听 on_change 回调异常")
