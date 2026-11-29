"""结果导出 CSV：列 = 设备，APK，模式，状态，耗时（秒），信息，核对，原文。
用 csv 模块写；PUSHED 写“已推送”，不写“成功”；UNVERIFIED 写“未校验”。

M6 HTML 汇总报告导出（v4）：
- summarize_by_device() 是 M8 按设备汇总的聚合逻辑的核心版，与
  qt_app/results_view.py 的 ResultsPanel.summary_rows() 同一口径
  （失败设备排前；FAILED/SKIPPED 进 missing；UNVERIFIED 只计 total，
  不计失败也不进缺包——与汇总视图一致，见 v4-audit §2 P1-6 的遗留说明）：
  results_view.py 在本轮是禁改文件，Qt 侧改调核心聚合由接线代理做。
- export_html() 生成单文件 HTML（内联样式，不依赖外部文件），每台设备
  一行（装了几个/成功几个/缺了哪个/失败原因），失败行标红。
"""
from __future__ import annotations

import csv
import html
import time
from pathlib import Path

from ..models import InstallStatus, InstallTask, RunSummary, VerificationStatus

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


# ---------------------------------------------------------------------------
# M6 / M8：按设备汇总（核心版聚合，与 results_view.summary_rows 同口径）
# ---------------------------------------------------------------------------
def summarize_by_device(tasks: list[InstallTask]) -> list[dict]:
    """按设备聚合：每台设备一行。

    返回每行 {"device", "device_id", "total", "success", "failed",
    "pushed", "skipped", "missing": [APK 名…],
    "failures": [{"apk": 名, "message": 失败原因}…]}；
    失败设备排前面（失败数多、缺包多在前）。failures 只给 HTML 报告
    写“失败原因”列用，不改变任何计数口径。
    """
    agg: dict[str, dict] = {}
    for t in tasks:
        dev = t.device
        key = (dev.id if dev else "") or ""
        row = agg.setdefault(key, {
            "device": dev.display_name if dev else "",
            "device_id": key,
            "total": 0, "success": 0, "failed": 0, "pushed": 0,
            "skipped": 0, "missing": [], "failures": []})
        row["total"] += 1
        apk_name = t.apk.display_name if t.apk else ""
        if t.status == InstallStatus.SUCCESS:
            row["success"] += 1
        elif t.status == InstallStatus.FAILED:
            row["failed"] += 1
            row["missing"].append(apk_name)
            row["failures"].append({"apk": apk_name, "message": t.message or ""})
        elif t.status == InstallStatus.PUSHED:
            row["pushed"] += 1
        elif t.status == InstallStatus.SKIPPED:
            row["skipped"] += 1
            row["missing"].append(apk_name)
        # UNVERIFIED / PENDING / RUNNING：只计 total（与汇总视图一致）
    rows = list(agg.values())
    rows.sort(key=lambda r: (r["failed"] == 0, -r["failed"], -len(r["missing"])))
    return rows


_HTML_STYLE = (
    "body{font-family:sans-serif;margin:24px;color:#222}"
    "h1{font-size:20px}table{border-collapse:collapse;width:100%}"
    "th,td{border:1px solid #ccc;padding:6px 10px;text-align:left;vertical-align:top}"
    "th{background:#f0f0f0}tr.failed{background:#fdecea}"
    "tr.failed td{color:#b3261e}.num{text-align:center}"
    ".summary{margin:8px 0 16px;color:#555}.ok{color:#2e7d32}.bad{color:#b3261e}"
)


def export_html(tasks: list[InstallTask], path: str | Path | None = None,
                summary: RunSummary | None = None,
                title: str = "安装汇总报告") -> Path:
    """M6：导出单文件 HTML 汇总报告（内联样式，不依赖外部文件）。

    tasks：本次运行的任务列表；summary：可选，用于表头写总计（不传则
    从任务现算）。每台设备一行：装了几个/成功几个/缺了哪个/失败原因，
    有失败的设备行标红排前面。返回写出的文件路径。
    """
    if path is None:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = Path(f"install_report_{stamp}.html")
    path = Path(path)
    rows = summarize_by_device(tasks)
    if summary is not None:
        total, ok, pushed = summary.total, summary.success, summary.pushed
        failed, skipped = summary.failed, summary.skipped
    else:
        total = len(tasks)
        ok = sum(1 for t in tasks if t.status == InstallStatus.SUCCESS)
        pushed = sum(1 for t in tasks if t.status == InstallStatus.PUSHED)
        failed = sum(1 for t in tasks if t.status == InstallStatus.FAILED)
        skipped = sum(1 for t in tasks if t.status == InstallStatus.SKIPPED)
    esc = html.escape
    lines = [
        "<!DOCTYPE html>",
        "<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
        f"<title>{esc(title)}</title>",
        f"<style>{_HTML_STYLE}</style></head><body>",
        f"<h1>{esc(title)}</h1>",
        "<p class=\"summary\">"
        f"共 {total} 个任务：成功 {ok} · 已推送 {pushed} · "
        f"失败 <span class=\"bad\">{failed}</span> · 跳过 {skipped} · "
        f"设备 {len(rows)} 台 · 生成时间 "
        f"{esc(time.strftime('%Y-%m-%d %H:%M:%S'))}</p>",
        "<table><thead><tr>"
        "<th>设备</th><th>总数</th><th>成功</th><th>失败</th>"
        "<th>已推送</th><th>跳过</th><th>缺了哪个包</th><th>失败原因</th>"
        "</tr></thead><tbody>",
    ]
    for row in rows:
        failed_cls = " class=\"failed\"" if row["failed"] else ""
        missing = "、".join(row["missing"]) if row["missing"] else "—"
        reasons = "<br>".join(
            f"{esc(f['apk'])}：{esc(f['message'] or '失败（无原因）')}"
            for f in row["failures"]) or "—"
        lines.append(
            f"<tr{failed_cls}><td>{esc(row['device'] or row['device_id'])}</td>"
            f"<td class=\"num\">{row['total']}</td>"
            f"<td class=\"num\">{row['success']}</td>"
            f"<td class=\"num\">{row['failed']}</td>"
            f"<td class=\"num\">{row['pushed']}</td>"
            f"<td class=\"num\">{row['skipped']}</td>"
            f"<td>{esc(missing)}</td><td>{reasons}</td></tr>")
    if not rows:
        lines.append("<tr><td colspan=\"8\">本次运行没有任务。</td></tr>")
    lines.append("</tbody></table></body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
