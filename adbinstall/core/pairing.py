"""无线配对状态机（B3/B4 修复版）。

- 读到 "Enter pairing code" 提示再写码（不用固定等 600ms）；
- 配对后自动连接：mDNS -> 常用端口 5555-5564（每端口独立超时 1.5s，
  不再 30s×10）-> adb devices 匹配。
"""
from __future__ import annotations

import re
import threading
import time

from ..adb.process import TIMEOUT_PAIR, run_adb
from ..errors import AdbCancelledError, AdbTimeoutError, PairingError, translate_pairing_failure
from ..logging_setup import get_logger
from ..utils import parse_ip_port

log = get_logger(__name__)

PAIR_PROMPT_RE = re.compile(r"Enter pairing code", re.IGNORECASE)
PAIR_SUCCESS_RE = re.compile(r"Successfully paired|paired successfully", re.IGNORECASE)
COMMON_CONNECT_PORTS = list(range(5555, 5565))


def validate_pair_inputs(host: str, code: str) -> tuple[str, int]:
    ip, port = parse_ip_port(host)
    if not re.fullmatch(r"\d{6}", code or ""):
        raise ValueError("请输入手机上显示的 6 位数字配对码")
    return ip, port


def pair_wifi(adb_path: str, host: str, code: str,
              cancel: threading.Event | None = None) -> tuple[bool, str]:
    """adb pair，读到提示再写码。返回 (ok, 人话/原文)。

    P1-5：提示一直不出现导致超时时，返回 (False, 人话) 而不是抛异常；
    用户取消时照常抛 AdbCancelledError（绝不吞成 False）。
    """
    ip, port = validate_pair_inputs(host, code)
    address = f"{ip}:{port}"
    code_written = threading.Event()

    def _on_prompt(proc, line: str):
        if PAIR_PROMPT_RE.search(line) and not code_written.is_set():
            code_written.set()
            try:
                if proc.stdin is not None:
                    proc.stdin.write((code + "\n").encode("utf-8"))
                    proc.stdin.flush()
            except Exception as exc:  # noqa: BLE001
                log.debug("写配对码失败：%s", exc)

    try:
        res = run_adb(adb_path, ["pair", address], timeout=TIMEOUT_PAIR,
                      cancel=cancel, prompt_callback=_on_prompt)
    except AdbTimeoutError:
        if code_written.is_set():
            return False, ("配对超时：已输入配对码，但手机 60 秒内无响应。"
                           "请确认手机无线调试页保持打开，且与电脑在同一 WiFi")
        return False, ("配对超时：60 秒内手机没有弹出配对提示。"
                       "请确认手机无线调试页保持打开、配对码未过期，且与电脑在同一 WiFi")
    combined = res.combined
    if PAIR_SUCCESS_RE.search(combined):
        return True, combined
    return False, combined


def auto_connect_after_pair(adb_path: str, paired_ip: str,
                            cancel: threading.Event | None = None,
                            mdns_discover=None, connect_fn=None) -> str | None:
    """配对后自动连接三步，任一步成功即返回 IP:端口，否则 None。

    mdns_discover/connect_fn 为可注入的依赖（测试用假实现）。
    """
    from ..adb.mdns import discover_mdns
    discover = mdns_discover or (lambda: discover_mdns(adb_path, cancel=cancel))
    connect = connect_fn or (lambda addr: _connect_once(adb_path, addr, cancel))

    # 1. mDNS 找同 IP 的非配对服务
    try:
        for d in discover():
            if d.host == paired_ip and not d.is_pairing:
                if connect(d.address):
                    return d.address
    except Exception as exc:  # noqa: BLE001
        log.debug("配对后 mDNS 自动连接失败：%s", exc)
    # 2. 常用端口逐个 connect，每端口独立超时 1.5s（B3）
    for port in COMMON_CONNECT_PORTS:
        if cancel is not None and cancel.is_set():
            return None
        addr = f"{paired_ip}:{port}"
        try:
            if connect(addr):
                return addr
        except Exception as exc:  # noqa: BLE001
            log.debug("尝试 %s 失败：%s", addr, exc)
    # 3. adb devices 里找同 IP 前缀的已连接 id（P2-4：单次超时 30s -> 8s）
    try:
        res = run_adb(adb_path, ["devices"], timeout=8, cancel=cancel)
        from ..adb import parser
        for dev_id, status in parser.parse_devices(res.stdout):
            if dev_id.startswith(paired_ip + ":"):
                return dev_id
    except Exception as exc:  # noqa: BLE001
        log.debug("配对后 devices 匹配失败：%s", exc)
    return None


def _connect_once(adb_path: str, address: str,
                  cancel: threading.Event | None) -> bool:
    """单次 connect，独立超时 1.5s（B3：不要 30s×10）。

    P1-5：取消照常抛 AdbCancelledError，不吞成 False；只有超时才返回 False。
    """
    try:
        res = run_adb(adb_path, ["connect", address], timeout=1.5, cancel=cancel)
    except AdbCancelledError:
        raise
    except AdbTimeoutError:
        return False
    return res.exit_code == 0 and "connected" in res.combined.lower()
