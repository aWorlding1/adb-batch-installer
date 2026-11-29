"""adb install：拼 -r/-g/-d/-t，流式回调，判 Success；包名来自 APK 解析（B1）。"""
from __future__ import annotations

import threading

from ..errors import AdbCancelledError, AdbTimeoutError, InstallFailed, translate_install_failure
from ..logging_setup import get_logger
from ..models import ApkInfo
from . import parser
from .process import TIMEOUT_INSTALL, run_adb

log = get_logger(__name__)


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


def install_apk(adb_path: str, device_id: str, apk: ApkInfo,
                replace: bool = True, grant: bool = True, downgrade: bool = False,
                test_only: bool = False, launch_after: bool = False,
                cancel: threading.Event | None = None,
                on_line=None, client=None) -> tuple[bool, str, str]:
    """返回 (success, message, raw_output)。失败抛 InstallFailed；超时/取消抛对应异常。"""
    args = build_install_args(device_id, apk.path, replace, grant, downgrade, test_only)
    res = run_adb(adb_path, args, timeout=TIMEOUT_INSTALL, cancel=cancel, on_line=on_line)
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
