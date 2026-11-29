"""结果导出 CSV：列 = 设备，APK，模式，状态，耗时（秒），信息，核对，原文。
用 csv 模块写；PUSHED 写“已推送”，不写“成功”；UNVERIFIED 写“未校验”。"""
from __future__ import annotations

import csv
import time
from pathlib import Path

from ..models import InstallStatus, InstallTask, VerificationStatus

STATUS_TEXT = {
    InstallStatus.SUCCESS: "成功",
    InstallStatus.FAILED: "失败",
    InstallStatus.SKIPPED: "跳过",
    InstallStatus.PUSHED: "已推送",
    InstallStatus.UNVERIFIED: "未校验",
    InstallStatus.PENDING: "等待中",
    InstallStatus.RUNNING: "进行中",
}

VERIFICATION_TEXT = {
    VerificationStatus.VERIFIED: "已核对一致",
    VerificationStatus.MISMATCH: "版本不符",
    VerificationStatus.UNVERIFIED: "无法核对",
    VerificationStatus.UNCHECKED: "未核对",
}

HEADER = ["设备", "APK", "模式", "状态", "耗时（秒）", "信息", "核对", "远程路径", "原文"]


def export_csv(tasks: list[InstallTask], path: str | Path | None = None) -> Path:
    if path is None:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = Path(f"install_log_{stamp}.csv")
    path = Path(path)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        w.writerow(HEADER)
        for t in tasks:
            w.writerow([
                t.device.display_name if t.device else "",
                t.apk.display_name if t.apk else "",
                t.mode.value,
                STATUS_TEXT.get(t.status, t.status.value),
                f"{t.duration:.1f}",
                t.message,
                VERIFICATION_TEXT.get(t.verification, ""),
                t.remote_path,
                t.raw_output,
            ])
    return path
