"""日志：控制台 + 按天滚动文件。日志里不许出现密码/配对码。

v5 S3：日志按天滚动（TimedRotatingFileHandler，每天一个文件
adbinstall.log.YYYY-MM-DD），保留 retention_days 天（默认 30 天，
设置里的 log_retention_days 可改），过期自动清理；脱敏过滤器保留。
"""
from __future__ import annotations

import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from .utils import redact_secrets


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            try:
                record.args = tuple(
                    redact_secrets(a) if isinstance(a, str) else a
                    for a in record.args)
            except TypeError:
                pass
        return True


def default_log_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home()))
        return base / "AdbBatchInstaller" / "logs"
    return Path.home() / ".config" / "AdbBatchInstaller" / "logs"


def setup_logging(log_dir: Path | None = None, level: int = logging.INFO,
                  retention_days: int = 30) -> logging.Logger:
    """控制台 + 按天滚动文件日志。

    retention_days：日志保留天数（默认 30；UI 侧传设置里的
    log_retention_days）。每天一个文件，过期自动清理。
    """
    log_dir = Path(log_dir) if log_dir else default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("adbinstall")
    logger.setLevel(level)
    logger.propagate = False
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(_RedactFilter())
    logger.addHandler(console)
    fh = TimedRotatingFileHandler(
        log_dir / "adbinstall.log", when="midnight", interval=1,
        backupCount=max(1, int(retention_days or 30)), encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(_RedactFilter())
    logger.addHandler(fh)
    return logger


def get_logger(name: str = "adbinstall") -> logging.Logger:
    return logging.getLogger(name)
