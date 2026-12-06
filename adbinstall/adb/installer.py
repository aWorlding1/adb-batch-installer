"""adb install：拼 -r/-g/-d/-t，流式回调，判 Success；包名来自 APK 解析（B1）。

v5 M5：超时自适应——TIMEOUT_INSTALL（600 秒）只是上限，不再是唯一值。
adaptive_install_timeout() 按 APK 大小分档（<50MB 60 秒、50–200MB 180 秒、
200–500MB 300 秒、≥500MB 600 秒），WiFi 设备再 ×1.5，设置里的超时倍率
（0.5×–2×）最后再乘一次；历史平均速度已知时再用“大小/速度×2+30 秒缓冲”
估算一次，取两者较大值，仍封顶 600 秒。超时值由调用方写进任务日志。
"""
from __future__ import annotations

import threading

from ..errors import AdbCancelledError, AdbTimeoutError, InstallFailed, translate_install_failure
from ..logging_setup import get_logger
from ..models import ApkInfo
from . import parser
from .process import TIMEOUT_INSTALL, run_adb

log = get_logger(__name__)

# M5 档位（秒）：<50MB / 50–200MB / 200–500MB / ≥500MB。
_TIMEOUT_TIERS: list[tuple[int, float]] = [
    (50 * 1024 * 1024, 60.0),
    (200 * 1024 * 1024, 180.0),
    (500 * 1024 * 1024, 300.0),
]
_TIMEOUT_LARGE = 600.0       # ≥500MB
_TIMEOUT_MIN = 30.0          # 再小也不低于 30 秒
_WIFI_FACTOR = 1.5           # WiFi 设备放宽一档


def adaptive_install_timeout(file_size: int | None = None,
                             is_wifi: bool = False,
                             timeout_multiplier: float = 1.0,
                             avg_speed_bps: float | None = None) -> float:
    """v5 M5：按 APK 大小与连接类型动态算安装超时（秒），封顶 TIMEOUT_INSTALL。

    file_size 未知（None/<=0）时按 300 秒档起步；avg_speed_bps 已知时
    用“大小/速度×2 + 30 秒缓冲”再估一次，取两者较大值。
    timeout_multiplier 为设置里的超时倍率（0.5–2，非法值按 1 计）。
    """
    size = int(file_size or 0)
    if size <= 0:
        base = 300.0
    else:
        base = _TIMEOUT_LARGE
        for limit, seconds in _TIMEOUT_TIERS:
            if size < limit:
                base = seconds
                break
    if avg_speed_bps and avg_speed_bps > 0 and size > 0:
        estimated = size / float(avg_speed_bps) * 2.0 + 30.0
        base = max(base, estimated)
    if is_wifi:
        base *= _WIFI_FACTOR
    try:
        mult = float(timeout_multiplier)
    except (TypeError, ValueError):
        mult = 1.0
    if mult <= 0:
        mult = 1.0
    value = base * mult
    return max(_TIMEOUT_MIN, min(TIMEOUT_INSTALL, value))


def build_install_args(device_id: str, apk_path: str, replace: bool = True,
                       grant: bool = True, downgrade: bool = False,
                       test_only: bool = False) -> list[str]:
    args = ["-s", device_id, "install"]
    if replace:
        args.append("-r")
    if grant:
        args.append("-g")
    if downgrade:
        args.append("-d")
    if test_only:
        args.append("-t")
    args.append(apk_path)
    return args


def build_install_multiple_args(device_id: str, apk_paths: list[str],
                                replace: bool = True, grant: bool = True,
                                downgrade: bool = False,
                                test_only: bool = False) -> list[str]:
    """v5 P1-1：adb install-multiple 的参数（.xapk/.apkm 解包后用）。"""
    args = ["-s", device_id, "install-multiple"]
    if replace:
        args.append("-r")
    if grant:
        args.append("-g")
    if downgrade:
        args.append("-d")
    if test_only:
        args.append("-t")
    args.extend(apk_paths)
    return args


def install_apk(adb_path: str, device_id: str, apk: ApkInfo,
                replace: bool = True, grant: bool = True, downgrade: bool = False,
                test_only: bool = False, launch_after: bool = False,
                cancel: threading.Event | None = None,
                on_line=None, client=None,
                timeout: float | None = None, is_wifi: bool = False,
                timeout_multiplier: float = 1.0) -> tuple[bool, str, str]:
    """返回 (success, message, raw_output)。失败抛 InstallFailed；超时/取消抛对应异常。

    timeout 为 None 时按 APK 大小自适应（M5）；显式传值时直接用该值
    （仍封顶 TIMEOUT_INSTALL）。
    """
    args = build_install_args(device_id, apk.path, replace, grant, downgrade, test_only)
    if timeout is None:
        timeout = adaptive_install_timeout(apk.file_size, is_wifi,
                                           timeout_multiplier)
    else:
        timeout = max(_TIMEOUT_MIN, min(TIMEOUT_INSTALL, float(timeout)))
    res = run_adb(adb_path, args, timeout=timeout, cancel=cancel, on_line=on_line)
    ok, combined = parser.parse_install_output(res.exit_code, res.stdout, res.stderr)
    if not ok:
        raise translate_install_failure(combined)
    msg = "安装成功"
    # B1：包名来自 APK 解析，绝不用 pm list packages -f 查主机路径
    if launch_after:
        package = apk.package_name
        if package and client is not None:
            try:
                launched = client.launch_app(device_id, package, cancel=cancel)
                msg += "" if launched else "（启动失败：应用未自动打开）"
            except (AdbCancelledError, AdbTimeoutError):
                raise
            except Exception as exc:  # noqa: BLE001 - 启动失败不影响安装成功
                log.warning("启动 %s 失败：%s", package, exc)
                msg += "（启动失败）"
        elif not package:
            msg += "（无法确认包名，未自动启动）"
    return True, msg, combined


def install_multiple_apks(adb_path: str, device_id: str, apk_paths: list[str],
                          replace: bool = True, grant: bool = True,
                          downgrade: bool = False, test_only: bool = False,
                          cancel: threading.Event | None = None,
                          on_line=None, timeout: float | None = None,
                          total_size: int | None = None,
                          is_wifi: bool = False,
                          timeout_multiplier: float = 1.0
                          ) -> tuple[bool, str, str]:
    """v5 P1-1：adb install-multiple 装一组 split APK（.xapk/.apkm 解包后用）。

    超时同样走自适应（按全部 APK 总大小算）；失败抛 InstallFailed，
    超时/取消抛对应异常，与 install_apk 同口径。
    """
    if not apk_paths:
        raise InstallFailed("分包容器里没有可安装的 APK 文件",
                            raw_output="")
    args = build_install_multiple_args(device_id, apk_paths, replace, grant,
                                       downgrade, test_only)
    if timeout is None:
        timeout = adaptive_install_timeout(total_size, is_wifi,
                                           timeout_multiplier)
    else:
        timeout = max(_TIMEOUT_MIN, min(TIMEOUT_INSTALL, float(timeout)))
    res = run_adb(adb_path, args, timeout=timeout, cancel=cancel, on_line=on_line)
    ok, combined = parser.parse_install_output(res.exit_code, res.stdout, res.stderr)
    if not ok:
        raise translate_install_failure(combined)
    return True, f"分包安装成功（install-multiple，共 {len(apk_paths)} 个 APK）", combined
