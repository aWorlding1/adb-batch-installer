"""结果导出 CSV：列 = 设备，APK，模式，状态，耗时（秒），信息，核对，原文。
用 csv 模块写；PUSHED 写“已推送”，不写“成功”；UNVERIFIED 写“未校验”。

M6 HTML 汇总报告导出（v4）：
- summarize_by_device() 是 M8 按设备汇总的聚合逻辑的核心版，与
  qt_app/results_view.py 的 ResultsPanel.summary_rows() 同一口径
  （失败设备排前；FAILED/SKIPPED/UNVERIFIED 都进 missing；
  UNVERIFIED 计入失败，另单列“未校验”一列——v5 P1-7 已修，
  旧 docstring 称“UNVERIFIED 只计 total”是假话，已改掉）。
- export_html() 生成单文件 HTML（内联样式，不依赖外部文件），每台设备
  一行（装了几个/成功几个/缺了哪个/失败原因），失败行标红。

v5 M9：build_failure_log_zip() 把失败任务的 adb 原文 + 设备/APK 信息 +
设置快照打成带时间戳的 zip（打包前自动脱敏），供结果页/历史页
“打包失败日志”按钮调用。
"""
from __future__ import annotations

import csv
import html
import json
import time
import zipfile
from dataclasses import asdict, is_dataclass
from pathlib import Path

from ..models import InstallStatus, InstallTask, RunSummary, VerificationStatus
from ..utils import redact_secrets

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
    "pushed", "skipped", "unverified", "missing": [APK 名…],
    "failures": [{"apk": 名, "message": 失败原因}…]}；
    失败设备排前面（失败数多、缺包多在前）。failures 只给 HTML 报告
    写“失败原因”列用，不改变任何计数口径。

    v5 P1-7：与结果表同口径——UNVERIFIED 计入 failed 并进 missing，
    同时单列 unverified（memo 计数，不重复加进 total 之外的列）；
    HTML 里另有“未校验”一列并标黄，失败设备行照常标红。
    """
    agg: dict[str, dict] = {}
    for t in tasks:
        dev = t.device
        key = (dev.id if dev else "") or ""
        row = agg.setdefault(key, {
            "device": dev.display_name if dev else "",
            "device_id": key,
            "total": 0, "success": 0, "failed": 0, "pushed": 0,
            "skipped": 0, "unverified": 0, "missing": [], "failures": []})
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
        elif t.status == InstallStatus.UNVERIFIED:
            # v5 P1-7：未校验计入失败并进缺包（与结果表一致），同时单列计数。
            row["failed"] += 1
            row["unverified"] += 1
            row["missing"].append(apk_name)
            row["failures"].append(
                {"apk": apk_name,
                 "message": t.message or "未校验：传完无法确认是否完整"})
        # PENDING / RUNNING：只计 total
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
    ".unver{color:#8a6d00}td.unver{background:#fff8e1}"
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
        # v5 P1-7：表头“失败”与按设备行同口径（含未校验），未校验列是 memo。
        failed = summary.failed + summary.unverified
        skipped = summary.skipped
        unverified = summary.unverified
    else:
        total = len(tasks)
        ok = sum(1 for t in tasks if t.status == InstallStatus.SUCCESS)
        pushed = sum(1 for t in tasks if t.status == InstallStatus.PUSHED)
        failed = sum(1 for t in tasks if t.status in (
            InstallStatus.FAILED, InstallStatus.UNVERIFIED))
        skipped = sum(1 for t in tasks if t.status == InstallStatus.SKIPPED)
        unverified = sum(1 for t in tasks if t.status == InstallStatus.UNVERIFIED)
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
        f"未校验 <span class=\"unver\">{unverified}</span> · "
        f"设备 {len(rows)} 台 · 生成时间 "
        f"{esc(time.strftime('%Y-%m-%d %H:%M:%S'))}</p>",
        "<table><thead><tr>"
        "<th>设备</th><th>总数</th><th>成功</th><th>失败</th>"
        "<th>未校验</th><th>已推送</th><th>跳过</th><th>缺了哪个包</th><th>失败原因</th>"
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
            f"<td class=\"num unver\">{row['unverified']}</td>"
            f"<td class=\"num\">{row['pushed']}</td>"
            f"<td class=\"num\">{row['skipped']}</td>"
            f"<td>{esc(missing)}</td><td>{reasons}</td></tr>")
    if not rows:
        lines.append("<tr><td colspan=\"9\">本次运行没有任务。</td></tr>")
    lines.append("</tbody></table></body></html>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# v5 M9：失败日志一键打包（核心函数，供 Qt/Tk 结果页/历史页调用）
# ---------------------------------------------------------------------------
_SECRET_KEY_HINTS = ("password", "passwd", "pairing_code", "pair_code",
                     "secret", "token", "auth")


# v6 G-9（新 P2-9）：黑名单之外还要删的字段——密码/配对码脱敏本身
# 有效，但完整 Settings 里这些字段同样不该进 zip（zip 是发给别人定位的）：
# saved_wifi_devices（内网 IP:端口列表）、device_remarks /
# device_group_map（键是设备序列号）、ftp_endpoints（主机/端口/用户名）、
# 任何 *_path（本机路径，常含 Windows 用户名）。
_SCRUB_DROP_KEYS = ("saved_wifi_devices", "device_remarks",
                    "device_group_map", "ftp_endpoints")


def _scrub_settings_snapshot(snapshot) -> dict:
    """设置快照脱敏：去密码/配对码类键（递归），只留并发/超时等定位用字段。

    v6 G-9：除密码类键外，再删 saved_wifi_devices / device_remarks /
    device_group_map / ftp_endpoints / *_path——调用方即使误传完整
    Settings，这些半敏感字段也不会进 zip。
    """
    if snapshot is None:
        return {}
    if is_dataclass(snapshot):
        data = asdict(snapshot)
    elif isinstance(snapshot, dict):
        data = dict(snapshot)
    else:
        return {"value": str(snapshot)}

    def _scrub(obj):
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                lk = str(k).lower()
                if any(h in lk for h in _SECRET_KEY_HINTS):
                    continue  # 密码/配对码不出包
                if lk in _SCRUB_DROP_KEYS:
                    continue  # v6 G-9：半敏感字段不出包
                if lk.endswith("_path") or lk == "adb_path":
                    continue  # v6 G-9：本机路径不出包
                out[k] = _scrub(v)
            return out
        if isinstance(obj, list):
            return [_scrub(v) for v in obj]
        return obj

    return _scrub(data)


def build_failure_log_zip(failed_tasks, devices, settings_snapshot, log_text,
                          out_dir) -> str:
    """v5 M9：把失败任务打成一个带时间戳的 zip，供发给别人定位。

    failed_tasks：失败的 InstallTask 列表（FAILED/UNVERIFIED 任务）；
    devices：设备列表（DeviceInfo，用于补型号/系统版本/IP）；
    settings_snapshot：设置快照（Settings 或 dict，并发/超时值）；
    log_text：本次运行的日志原文；
    out_dir：zip 写到哪个目录。
    返回 zip 文件路径（str），文件名 adb-fail-YYYYMMDD-HHMMSS.zip。

    zip 内含：failures.txt（每失败任务：设备+APK+adb 原文）、
    devices.json（设备型号/系统版本/IP）、settings.json（脱敏后的设置快照）、
    install.log（日志原文）。打包前全部内容自动脱敏（复用 utils.redact_secrets，
    密码/配对码不出包）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    zip_path = out_dir / f"adb-fail-{stamp}.zip"

    by_id = {}
    for d in (devices or []):
        by_id[getattr(d, "id", "")] = d

    def _device_lines(dev) -> list[str]:
        if dev is None:
            return ["设备：未知"]
        model = getattr(dev, "model", "") or ""
        manuf = getattr(dev, "manufacturer", "") or ""
        android = getattr(dev, "android_version", "") or ""
        ip = getattr(dev, "wifi_ip", "") or ""
        return [
            f"设备：{getattr(dev, 'display_name', '') or dev.id}（{dev.id}）",
            f"型号：{(manuf + ' ' + model).strip() or '未知'}",
            f"系统版本：Android {android or '未知'}",
            f"IP：{ip or '未知'}",
            f"状态：{getattr(getattr(dev, 'status', ''), 'value', getattr(dev, 'status', ''))}",
        ]

    fail_blocks: list[str] = []
    for t in (failed_tasks or []):
        dev = getattr(t, "device", None)
        apk = getattr(t, "apk", None)
        lines = [f"== 失败任务：{t.id or '?'} =="]
        lines.extend(_device_lines(dev))
        if apk is not None:
            lines.append(f"APK：{getattr(apk, 'file_name', '') or getattr(apk, 'path', '')}")
            lines.append(f"包名：{getattr(apk, 'package_name', '') or '未知'}")
            lines.append(f"版本：{getattr(apk, 'version_name', '') or '?'}"
                         f"（版本码 {getattr(apk, 'version_code', '') or '?'}）")
            lines.append(f"签名 SHA-256：{getattr(apk, 'signature_sha256', '') or '未知'}")
            lines.append(f"文件：{getattr(apk, 'path', '')}")
        lines.append(f"状态：{getattr(getattr(t, 'status', ''), 'value', getattr(t, 'status', ''))}")
        lines.append(f"原因：{getattr(t, 'message', '') or ''}")
        lines.append("adb 原文：")
        lines.append(getattr(t, "raw_output", "") or "（无原文）")
        lines.append("")
        fail_blocks.append("\n".join(lines))
    failures_text = ("ADB 批量安装工具 - 失败任务日志\n"
                     f"生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                     f"失败任务数：{len(failed_tasks or [])}\n\n"
                     + ("\n".join(fail_blocks) if fail_blocks else "（本次无失败任务）\n"))

    devices_json = []
    for d in (devices or []):
        devices_json.append({
            "id": getattr(d, "id", ""),
            "display_name": getattr(d, "display_name", "") or getattr(d, "id", ""),
            "manufacturer": getattr(d, "manufacturer", "") or "",
            "model": getattr(d, "model", "") or "",
            "android_version": getattr(d, "android_version", "") or "",
            "sdk_level": getattr(d, "sdk_level", None),
            "wifi_ip": getattr(d, "wifi_ip", "") or "",
            "status": getattr(getattr(d, "status", ""), "value",
                              getattr(d, "status", "")),
        })

    settings_clean = _scrub_settings_snapshot(settings_snapshot)
    log_clean = redact_secrets(log_text or "")
    failures_clean = redact_secrets(failures_text)
    # v6 G-9（新 P2-9）：devices.json 同样过一遍 redact_secrets
    #（设备 id/备注里若带密码类字样也不出包）。
    devices_clean = redact_secrets(json.dumps(
        devices_json, ensure_ascii=False, indent=2))

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("failures.txt", failures_clean.encode("utf-8"))
        zf.writestr("devices.json", devices_clean.encode("utf-8"))
        zf.writestr("settings.json", json.dumps(
            settings_clean, ensure_ascii=False, indent=2).encode("utf-8"))
        zf.writestr("install.log", log_clean.encode("utf-8"))
    return str(zip_path)
