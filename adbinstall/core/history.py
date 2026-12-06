"""M5 安装历史（自动记录 + 重跑）。

每次运行结束自动写一条记录到 history.json（时间、模式、设备、APK、
成功/失败/已送达/未校验、耗时、每任务元数据），保留 90 天。
只存元数据，不存 APK 文件；密码、FTP 密码、配对码绝不进历史
（记录里只有白名单字段，见 build_run_record）。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from ..config import default_settings_dir
from ..logging_setup import get_logger
from ..models import InstallStatus, InstallTask, RunSummary, VerificationStatus

log = get_logger(__name__)

DEFAULT_RETENTION_DAYS = 90


def _corrupt_stamp() -> str:
    """隔离文件名时间戳：毫秒 + 随机后缀，同一毫秒两次损坏也不覆盖。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_" + "%04x" % (time.time_ns() % 0xFFFF)

_STATUS_TEXT = {
    InstallStatus.SUCCESS: "成功",
    InstallStatus.FAILED: "失败",
    InstallStatus.SKIPPED: "跳过",
    InstallStatus.PUSHED: "已推送",
    InstallStatus.UNVERIFIED: "未校验",
    InstallStatus.PENDING: "等待中",
    InstallStatus.RUNNING: "进行中",
}


def build_run_record(summary: RunSummary, tasks: list[InstallTask],
                     preset_name: str = "") -> dict:
    """把一次运行转成历史记录（白名单字段，无密码、无原始文件内容）。"""
    task_rows = []
    for t in tasks:
        task_rows.append({
            "device_id": t.device.id if t.device else "",
            "device_name": t.device.display_name if t.device else "",
            "apk_path": t.apk.path if t.apk else "",
            "package": t.apk.package_name if t.apk else None,
            "version_name": t.apk.version_name if t.apk else None,
            "version_code": t.apk.version_code if t.apk else None,
            "mode": t.mode.value,
            "status": t.status.value,
            "status_text": _STATUS_TEXT.get(t.status, t.status.value),
            "verification": (t.verification.value
                             if isinstance(t.verification, VerificationStatus)
                             else str(t.verification)),
            "installed_version": t.installed_version_name,
            # v6 G-7（新 P2-23）：结构化记尝试次数——历史 JSON 里直接看得出
            # “这次成功是重跑来的”，不用从 message 文本里抠。
            "attempts": int(getattr(t, "attempts", 0) or 0),
            "duration": round(t.duration, 2),
            "message": t.message,
        })
    return {
        "started_at": time.time() - summary.duration,
        "ended_at": time.time(),
        "duration": round(summary.duration, 2),
        "mode": summary.mode.value,
        "preset": preset_name,
        "total": summary.total,
        "success": summary.success,
        "pushed": summary.pushed,
        "failed": summary.failed,
        "skipped": summary.skipped,
        "verified": summary.verified,
        "mismatch": summary.mismatch,
        "unverified": summary.unverified,
        "cancelled": summary.cancelled,
        "by_mode": summary.by_mode,
        "tasks": task_rows,
    }


class HistoryStore:
    """history.json 的读写：追加一条、按保留天数清理、损坏时隔离。"""

    def __init__(self, path: Path | None = None,
                 retention_days: int = DEFAULT_RETENTION_DAYS):
        self.path = Path(path) if path else default_settings_dir() / "history.json"
        self.retention_days = retention_days
        self._runs: list[dict] = []
        self.load()

    def load(self) -> list[dict]:
        if not self.path.exists():
            self._runs = []
            return self._runs
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("history.json 顶层不是数组")
        except Exception as exc:  # noqa: BLE001
            stamp = _corrupt_stamp()
            corrupt = self.path.with_name(f"history.corrupt.{stamp}.json")
            try:
                self.path.replace(corrupt)
            except OSError:
                pass
            log.warning("history.json 损坏（%s），已隔离并恢复空历史", exc)
            self._runs = []
            return self._runs
        self._runs = [r for r in raw if isinstance(r, dict)]
        return self._runs

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._runs, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)

    def record_run(self, record: dict) -> dict:
        """追加一条运行记录并清理过期记录。返回写入的记录。"""
        # 防御：绝不让密码类字段进历史（即使调用方误传）
        scrubbed = {k: v for k, v in record.items()
                    if k.lower() not in ("password", "ftp_password", "pairing_code")}
        self._runs.append(scrubbed)
        self.prune()
        self._save()
        return scrubbed

    def prune(self, retention_days: int | None = None) -> int:
        """删掉超过保留天数的记录，返回删掉的条数。

        P2-5：时间戳脏记录（ended_at/started_at 不是数字）跳过该条继续，
        绝不让 float() 抛错丢掉整条历史写入；脏记录按“无法证明在保留期内”
        处理，直接清理并记一条 warning。
        """
        days = retention_days if retention_days is not None else self.retention_days
        cutoff = time.time() - days * 86400
        before = len(self._runs)
        kept: list[dict] = []
        for r in self._runs:
            try:
                ts = float(r.get("ended_at", r.get("started_at", 0)) or 0)
            except (TypeError, ValueError):
                log.warning("历史记录时间戳损坏，已跳过该条：%r", r)
                continue
            if ts >= cutoff:
                kept.append(r)
        self._runs = kept
        return before - len(self._runs)

    def list_runs(self, limit: int | None = None) -> list[dict]:
        """按时间倒序返回记录（最新的在前）。

        v5 P2-24：排序键同样做 float() 容错——一条 ended_at 合法、
        started_at 为字符串的脏记录能活过 prune，旧的 sorted(key=started_at)
        会在 str 与 float 混排时抛 TypeError，历史页/重跑/CLI 全崩。
        脏时间戳按 0 计（排最后），不丢整批历史。
        """
        def _ts(r: dict) -> float:
            try:
                return float(r.get("started_at", 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        runs = sorted(self._runs, key=_ts, reverse=True)
        return runs[:limit] if limit is not None else runs

    def recent(self) -> dict | None:
        runs = self.list_runs(limit=1)
        return runs[0] if runs else None

    def delete_entry(self, started_at=None, ended_at=None,
                     mode=None) -> bool:
        """按 (started_at, ended_at, mode) 删一条记录。返回是否删掉。"""
        before = len(self._runs)

        def _key(r: dict):
            return (r.get("started_at"), r.get("ended_at"), r.get("mode"))

        want = (started_at, ended_at, mode)
        self._runs = [r for r in self._runs if _key(r) != want]
        if len(self._runs) == before:
            return False
        self._save()
        return True

    def delete_by_id(self, record_id) -> bool:
        """按记录的 id 字段删一条（兼容旧格式记录）。"""
        before = len(self._runs)
        self._runs = [r for r in self._runs
                      if str(r.get("id", "")) != str(record_id)]
        if len(self._runs) == before:
            return False
        self._save()
        return True

    def clear(self) -> None:
        self._runs = []
        self._save()
