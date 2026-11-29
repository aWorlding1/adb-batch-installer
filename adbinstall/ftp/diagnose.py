"""FTP 失败翻译：ftplib 异常 -> 人话 + 下一步。原文存 raw_output。"""
from __future__ import annotations

import ftplib
import socket

from ..errors import FtpError


def translate_ftp_error(exc: Exception) -> FtpError:
    raw = str(exc)
    if isinstance(exc, ConnectionRefusedError) or "Connection refused" in raw:
        return FtpError("连不上设备：设备 FTP 服务可能没开，或端口不对",
                        raw_output=raw)
    if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in raw.lower():
        return FtpError("连接超时：请确认手机与电脑在同一 WiFi，FTP 服务已开启",
                        raw_output=raw)
    if isinstance(exc, socket.gaierror) or "Name or service not known" in raw:
        return FtpError("找不到该设备地址", raw_output=raw)
    if "530" in raw:
        return FtpError("账号或密码不对，请在 MT 管理器里核对 FTP 账号密码",
                        raw_output=raw)
    if "550" in raw:
        return FtpError("目录不存在或没有写入权限：请检查远程目录，改成 /Download 这类可写目录",
                        raw_output=raw)
    if "426" in raw:
        return FtpError("传输中断：传一半断开了，点重试可断点续传",
                        raw_output=raw)
    if "421" in raw:
        return FtpError("FTP 服务暂时不可用（连接数满或服务忙），稍后重试",
                        raw_output=raw)
    if isinstance(exc, ftplib.error_perm):
        return FtpError(f"FTP 服务拒绝了该操作：{raw}", raw_output=raw)
    if isinstance(exc, ftplib.error_temp):
        return FtpError(f"FTP 服务临时错误：{raw}，稍后重试", raw_output=raw)
    return FtpError(f"FTP 错误：{raw}", raw_output=raw)
