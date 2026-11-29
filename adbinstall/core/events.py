"""回调协议：核心只发事件，Qt/Tk 各自翻译。核心不 import 任何 UI 库。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..models import InstallStatus


@dataclass
class TaskEvent:
    task_id: str
    status: InstallStatus
    message: str = ""
    progress: float | None = None  # None = 不定态（ADB 安装中）
    bytes_sent: int = 0
    bytes_total: int = 0
    completed: int = 0
    total: int = 0


@dataclass
class LogEvent:
    text: str
    level: str = "INFO"  # INFO / WARNING / ERROR


@dataclass
class EngineEvent:
    kind: str  # started / finished / cancelled
    summary: dict = field(default_factory=dict)


@dataclass
class ScanEvent:
    scanned: int = 0
    total: int = 0
    found: int = 0
    done: bool = False
    cancelled: bool = False


ProgressCallback = Callable[[TaskEvent], None]
LogCallback = Callable[[LogEvent], None]
EngineCallback = Callable[[EngineEvent], None]
ScanCallback = Callable[[ScanEvent], None]
