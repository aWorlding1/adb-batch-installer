"""日志：控制台 + 滚动文件。日志里不许出现密码/配对码。"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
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


def setup_logging(log_dir: Path | None = None, level: int = logging.INFO) -> logging.Logger:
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
    fh = RotatingFileHandler(log_dir / "adbinstall.log", maxBytes=5 * 1024 * 1024,
                             backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(_RedactFilter())
    logger.addHandler(fh)
    return logger


def get_logger(name: str = "adbinstall") -> logging.Logger:
    return logging.getLogger(name)
