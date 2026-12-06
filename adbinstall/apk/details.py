"""APK 详情 10 项（M7 + v6 S10）：Qt 详情弹窗与 Tk 只读文本共用同一份数据。

10 项：包名、版本、版本码、最低/目标 SDK、大小、签名 SHA-256、
文件 SHA-256、渠道、权限列表（前 10，超出写“等 N 个”）、架构。
纯核心逻辑，不 import Qt/Tk。
"""
from __future__ import annotations

from ..models import ApkInfo
from ..utils import format_size

UNKNOWN_SIGNATURE = "签名未知"
NO_NATIVE_LIBS = "无 native 库"
MAX_PERMISSIONS_SHOWN = 10


def permission_text(apk: ApkInfo) -> str:
    """权限列表：前 10 条全列，超出写“等 N 个”；没有写“无”。"""
    perms = list(apk.permissions or [])
    if not perms:
        return "无"
    shown = perms[:MAX_PERMISSIONS_SHOWN]
    text = "\n".join(shown)
    extra = len(perms) - len(shown)
    if extra > 0:
        text += f"\n等 {extra} 个"
    return text


def abi_text(apk: ApkInfo) -> str:
    """架构：lib/ 目录推断；无 native 库写“无 native 库”。"""
    abis = list(apk.abis or [])
    if not abis:
        return NO_NATIVE_LIBS
    return "、".join(abis)


def sdk_text(apk: ApkInfo) -> str:
    """最低/目标 SDK：缺失写“未知”。"""
    lo = f"API {apk.min_sdk}" if apk.min_sdk is not None else "未知"
    hi = f"API {apk.target_sdk}" if apk.target_sdk is not None else "未知"
    return f"最低 {lo} / 目标 {hi}"


def detail_rows(apk: ApkInfo) -> list[tuple[str, str]]:
    """详情 10 项（标签，值）。顺序固定，Qt 与 Tk 共用。"""
    rows = [
        ("包名", apk.package_name or "未知"),
        ("版本", apk.version_name or "未知"),
        ("版本码", str(apk.version_code)
         if apk.version_code is not None else "未知"),
        ("最低/目标 SDK", sdk_text(apk)),
        ("大小", f"{format_size(apk.file_size)}（{apk.file_size} 字节）"),
        ("签名 SHA-256", apk.signature_sha256 or UNKNOWN_SIGNATURE),
        # v6 S10：文件 SHA-256 与渠道（解析失败时 SHA-256 为"未知"，
        # 渠道为 "未知渠道"，不猜）。
        ("文件 SHA-256", apk.sha256 or "未知"),
        ("渠道", apk.channel or "未知渠道"),
        ("权限", permission_text(apk)),
        ("架构", abi_text(apk)),
    ]
    if apk.is_split:
        rows.append(("分包", f"是（{apk.split_kind or '分包'}，"
                            f"内含 {len(apk.split_apks)} 个 APK："
                            + "、".join(apk.split_apks[:5])
                            + (" 等" if len(apk.split_apks) > 5 else "") + "）"))
    return rows


def format_apk_details(apk: ApkInfo) -> str:
    """详情纯文本（Tk 只读弹窗用；Qt 弹窗的数据源也是 detail_rows）。"""
    lines = [f"APK 详情：{apk.file_name or apk.path}"]
    for label, value in detail_rows(apk):
        if "\n" in value:
            lines.append(f"{label}：")
            lines.extend(f"  {v}" for v in value.splitlines())
        else:
            lines.append(f"{label}：{value}")
    if apk.is_split:
        lines.append("安装：分包需用 bundletool 安装（本机有 bundletool 才能装，"
                     "没有会明确提示下载链接，不会假装装上）。")
    return "\n".join(lines)
