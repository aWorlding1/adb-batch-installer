"""错误翻译：adb 原文 -> 人话原因 + 下一步。

P1-10（审计）：翻译入口先分模式（ADB/FTP/配对/设备）再查表，FTP 规则不再
优先于核心、错配到 ADB 错误上；无匹配时返回通用人话，绝不原样返回英文原文；
InstallFailed.code（已提取的 Failure [CODE]）在详情里露出。

优先委托核心 adbinstall.errors（translate_install_failure /
translate_device_error / translate_pairing_failure，单一事实来源）；
核心未覆盖的 FTP 传输类错误用本地表补齐（只在 FTP 模式下查）。
UI 只显示 translate() 返回的人话；原文只进详情窗与日志。
"""
from __future__ import annotations

import re

try:
    from adbinstall.errors import (
        translate_device_error as _core_device,
        translate_install_failure as _core_install,
        translate_pairing_failure as _core_pairing,
    )
    _CORE_OK = True
except Exception:
    _CORE_OK = False

# 只在 FTP 模式下查的传输类规则（本地补齐核心未覆盖的部分）
_FTP_RULES: list[tuple[str, str, str]] = [
    ("connection refused",
     "连不上：设备 FTP 服务可能没开，或端口不对",
     "在手机 MT 管理器里打开 FTP 服务，确认端口"),
    ("530",
     "账号或密码不对",
     "在 MT 管理器里核对 FTP 账号密码后重试"),
    ("login incorrect",
     "账号或密码不对",
     "在 MT 管理器里核对 FTP 账号密码后重试"),
    ("550",
     "目录不存在或没有写入权限",
     "检查远程目录，改成 /Download 这类一定可写的目录"),
    ("426",
     "传输中途断开了",
     "点重试从头重传；检查 WiFi 信号是否稳定"),
    ("timed out",
     "连接超时：可能不在同一 WiFi，或路由器开了 AP 隔离",
     "确认手机与电脑连同一 WiFi；检查路由器 AP 隔离 / 防火墙"),
    ("no route to host",
     "找不到这台设备：不在同一局域网",
     "确认手机与电脑连同一 WiFi，核对 IP 地址"),
    ("permission denied",
     "没有写入权限",
     "改用默认目录 /sdcard/Download/ 后重试"),
    ("no space left",
     "设备空间不足",
     "去设备上清理空间后再重试"),
    ("cancelled",
     "已取消",
     "—"),
    ("canceled",
     "已取消",
     "—"),
]

# 各模式无匹配时的通用人话（绝不返回英文原文）
_GENERIC = {
    "ADB": ("安装失败", "查看详情里的 adb 原文，或改用 FTP 推包后在手机上手动安装"),
    "FTP": ("传包失败", "查看详情里的原文，或检查设备 FTP 服务与 WiFi 后重试"),
    "DEVICE": ("连接失败", "确认设备在线、已授权，重新插线或重连 WiFi 后重试"),
    "PAIRING": ("配对失败", "确认手机与电脑在同一 WiFi，且无线调试页保持打开"),
}


def failure_code(raw: str | None) -> str:
    """提取 Failure [CODE]（P1-10：应在 UI 第一行或详情里露出）。"""
    if not raw:
        return ""
    m = re.search(r"Failure\s*\[([A-Z0-9_]+)\]", raw, re.IGNORECASE)
    return m.group(1) if m else ""


# 核心 translate_device_error 无匹配时的中文兜底（见 errors.py）：它不是键命中，
# ADB 分支里不能把它当成设备表命中，否则未知安装错误会被错标成设备错误。
_DEVICE_CATCHALL = "设备连接失败。请确认设备已连接并处于在线状态，详情见日志"


def _split_core_message(message: str) -> tuple[str, str]:
    """核心 message 格式是“原因。下一步”，拆成两段。"""
    if "。" in message:
        reason, nxt = message.split("。", 1)
        return reason.strip() or message, nxt.strip() or "—"
    return message, "—"


def translate(raw: str | None, mode: str = "ADB") -> tuple[str, str]:
    """返回 (人话原因, 下一步)。先分模式再查表；无匹配返回通用人话，不泄漏原文。"""
    if not raw:
        return _GENERIC.get(str(mode).upper(), _GENERIC["ADB"])
    m = str(mode).upper()
    low = raw.lower()
    if m == "FTP":
        for needle, reason, nxt in _FTP_RULES:
            if needle in low:
                return reason, nxt
        return _GENERIC["FTP"]
    if m == "DEVICE":
        if _CORE_OK:
            try:
                dev = _core_device(raw)
                # 核心无匹配时原样返回原文（P1-10）：这里拦住，改通用人话
                if dev and dev != raw:
                    return _split_core_message(dev)
            except Exception:
                pass
        return _GENERIC["DEVICE"]
    if m == "PAIRING":
        return translate_pairing(raw), "确认手机与电脑在同一 WiFi，且无线调试页保持打开"
    # ADB（默认）：只查核心安装表 + 设备表，不查 FTP 规则
    if _CORE_OK:
        try:
            exc = _core_install(raw)
            reason, nxt = _split_core_message(exc.message)
            if reason == "安装失败":
                dev = _core_device(raw)
                # 只有真正的键命中才接受；核心设备表兜底不算命中
                if dev and dev != raw and dev != _DEVICE_CATCHALL:
                    return _split_core_message(dev)
            return reason, nxt
        except Exception:
            pass
    code = failure_code(raw)
    if code:
        return f"安装失败：{code}", "查看详情里的 adb 原文，或按原因码搜索解决办法"
    return _GENERIC["ADB"]


def failure_action(raw: str | None, mode: str = "ADB") -> tuple[str, str]:
    """P2-13：失败行的一键动作。返回 (action, 人话按钮文案)，无推荐动作时
    返回 ("none", "")。ADB 走核心 errors.translate_install_failure 的
    action/action_label；FTP 传输类失败默认“重试”，空间不足给 free_space。"""
    m = str(mode).upper()
    if m == "FTP":
        low = (raw or "").lower()
        if "no space" in low or "空间不足" in low:
            return "free_space", "查看剩余空间并清理"
        return "retry", "重试"
    if _CORE_OK:
        try:
            exc = _core_install(raw or "")
            return exc.action, exc.action_label
        except Exception:
            pass
    return "switch_ftp", "改用 FTP 推包"


def translate_with_code(raw: str | None, mode: str = "ADB") -> tuple[str, str, str]:
    """返回 (人话原因, 下一步, Failure CODE)。"""
    reason, nxt = translate(raw, mode)
    return reason, nxt, failure_code(raw)


def translate_pairing(raw: str | None) -> str:
    """配对失败人话；无匹配返回通用人话，不泄漏英文原文（P1-10）。"""
    raw = raw or ""
    low = raw.lower()
    if "timeout" in low or "timed out" in low or "超时" in raw:
        return "配对超时：60 秒内没收到手机的配对提示。请确认无线调试页保持打开，配对码未过期"
    if _CORE_OK:
        try:
            msg = _core_pairing(raw)
            # 核心无匹配时返回 f"配对失败：{raw}"（P1-10）：拦住，改通用人话
            if msg and not msg.startswith("配对失败："):
                return msg
        except Exception:
            pass
    if "wrong" in low and "pair" in low:
        return "配对码错误或已过期。请在手机无线调试页重新生成配对码后重试"
    if "failed to pair" in low or "could not pair" in low:
        return "配对失败。请确认手机与电脑在同一 WiFi，且无线调试页保持打开"
    if not raw.strip():
        return "配对超时。请确认手机无线调试页保持打开，且在同一 WiFi"
    return _GENERIC["PAIRING"][0] + "。" + _GENERIC["PAIRING"][1]


def translate_ftp(raw: str | None, percent: int | None = None) -> tuple[str, str]:
    """FTP 失败翻译：有已传百分比时第一行一定带上（UX §5.7；P2-14：不限原因）。"""
    reason, nxt = translate(raw, mode="FTP")
    if percent is not None:
        reason = f"{reason}（已传 {percent}%）"
    return reason, nxt
