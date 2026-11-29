"""adb 客户端：每个方法 = 组装参数列表 + run_adb + parser。"""
from __future__ import annotations

import threading

from ..errors import AdbError, AdbNotFound
from ..logging_setup import get_logger
from ..models import DeviceStatus
from . import parser
from .locator import find_adb
from .process import TIMEOUT_GENERAL, run_adb

log = get_logger(__name__)

WIFI_IFACES = ["wlan0", "wifi0", "eth0", "wlan1", "ap0"]


class AdbClient:
    def __init__(self, adb_path: str | None = None, app_root=None):
        self.adb_path = adb_path
        self._app_root = app_root
        self._resolved = False

    def ensure_adb(self) -> str:
        if self.adb_path:
            return self.adb_path
        self.adb_path = find_adb(app_root=self._app_root)
        self._resolved = True
        return self.adb_path

    # -- 基础 -------------------------------------------------------------
    def version(self, cancel: threading.Event | None = None) -> str:
        res = run_adb(self.ensure_adb(), ["version"], cancel=cancel)
        return res.stdout.strip()

    def start_server(self, cancel: threading.Event | None = None) -> None:
        run_adb(self.ensure_adb(), ["start-server"], cancel=cancel)

    def devices(self, cancel: threading.Event | None = None) -> list[tuple[str, DeviceStatus]]:
        res = run_adb(self.ensure_adb(), ["devices"], cancel=cancel)
        if res.exit_code != 0:
            raise AdbError("adb devices 失败", res.combined)
        return parser.parse_devices(res.stdout)

    def get_state(self, device_id: str, cancel: threading.Event | None = None,
                  timeout: float = TIMEOUT_GENERAL) -> str:
        res = run_adb(self.ensure_adb(), ["-s", device_id, "get-state"],
                      timeout=timeout, cancel=cancel)
        return res.stdout.strip().lower()

    def get_all_props(self, device_id: str,
                      cancel: threading.Event | None = None) -> dict[str, str]:
        """一次 getprop 全量（B6），替代每设备 4 次串行 getprop。"""
        res = run_adb(self.ensure_adb(), ["-s", device_id, "shell", "getprop"],
                      cancel=cancel)
        if res.exit_code != 0:
            return {}
        return parser.parse_getprop(res.stdout)

    def get_prop(self, device_id: str, prop: str,
                 cancel: threading.Event | None = None) -> str:
        res = run_adb(self.ensure_adb(), ["-s", device_id, "shell", "getprop", prop],
                      cancel=cancel)
        return res.stdout.strip()

    def wifi_ips(self, device_id: str,
                 cancel: threading.Event | None = None) -> list[str]:
        """一次 ip addr 全量输出本地解析（B6），去重。"""
        res = run_adb(self.ensure_adb(),
                      ["-s", device_id, "shell", "ip", "-f", "inet", "addr", "show"],
                      cancel=cancel)
        if res.exit_code != 0:
            # 旧设备可能不支持 -f，退化为逐网卡查询
            ips: list[str] = []
            for iface in WIFI_IFACES:
                try:
                    r = run_adb(self.ensure_adb(),
                                ["-s", device_id, "shell", "ip", "-f", "inet",
                                 "addr", "show", iface], cancel=cancel)
                    for ip in parser.parse_ip_addr(r.stdout):
                        if ip not in ips:
                            ips.append(ip)
                except Exception:  # noqa: BLE001 - 单网卡失败不影响整体
                    continue
            return ips
        return parser.parse_ip_addr(res.stdout)

    # -- WiFi -------------------------------------------------------------
    def connect_wifi(self, address: str,
                     cancel: threading.Event | None = None) -> tuple[bool, str]:
        res = run_adb(self.ensure_adb(), ["connect", address], cancel=cancel)
        ok = res.exit_code == 0 and "connected" in res.combined.lower()
        return ok, res.combined

    def disconnect_wifi(self, device_id: str,
                        cancel: threading.Event | None = None) -> tuple[bool, str]:
        res = run_adb(self.ensure_adb(), ["disconnect", device_id], cancel=cancel)
        return res.exit_code == 0, res.combined

    def launch_app(self, device_id: str, package: str,
                   cancel: threading.Event | None = None) -> bool:
        res = run_adb(self.ensure_adb(),
                      ["-s", device_id, "shell", "monkey", "-p", package,
                       "-c", "android.intent.category.LAUNCHER", "1"],
                      cancel=cancel)
        return res.exit_code == 0 and parser.parse_monkey_output(res.stdout)

    def get_installed_version(self, device_id: str, package: str,
                              cancel: threading.Event | None = None,
                              timeout: float = 5.0
                              ) -> tuple[str | None, int | None]:
        """dumpsys 全文取回后在 Python 里解析（不用 shell 管道，B23）。

        timeout 默认 5s（M1/M4：单台核对/对比不拖住整批）。
        """
        res = run_adb(self.ensure_adb(),
                      ["-s", device_id, "shell", "dumpsys", "package", package],
                      timeout=timeout, cancel=cancel)
        if res.exit_code != 0:
            return None, None
        return parser.parse_dumpsys_version(res.stdout)

    def uninstall(self, device_id: str, package: str,
                  keep_data: bool = False,
                  cancel: threading.Event | None = None
                  ) -> tuple[bool, str]:
        """M6：adb uninstall <包名>。只供“卸载旧版再装”单行操作调用，
        核心本身绝不批量自动卸载（二次确认在 UI 层）。"""
        args = ["-s", device_id, "uninstall"]
        if keep_data:
            args.append("-k")
        args.append(package)
        res = run_adb(self.ensure_adb(), args, cancel=cancel)
        ok = res.exit_code == 0 and "Success" in res.combined
        return ok, res.combined

    def battery_level(self, device_id: str,
                      cancel: threading.Event | None = None,
                      timeout: float = 5.0) -> int | None:
        """S8：dumpsys battery 的电量百分比（0~100），查不到返回 None。"""
        try:
            res = run_adb(self.ensure_adb(),
                          ["-s", device_id, "shell", "dumpsys", "battery"],
                          timeout=timeout, cancel=cancel)
        except Exception:  # noqa: BLE001 - 查不到电量不拦安装
            return None
        if res.exit_code != 0:
            return None
        return parser.parse_battery_level(res.stdout)

    def free_space_bytes(self, device_id: str,
                         cancel: threading.Event | None = None,
                         timeout: float = 10.0) -> int | None:
        """S1：df /data 剩余空间（字节）。解析失败/无该分区返回 None（不拦截）。"""
        try:
            res = run_adb(self.ensure_adb(),
                          ["-s", device_id, "shell", "df", "/data"],
                          timeout=timeout, cancel=cancel)
        except Exception:  # noqa: BLE001 - 查不到空间不拦安装
            return None
        if res.exit_code != 0:
            return None
        return parser.parse_df_free_space(res.stdout)

    def kill_server(self, cancel: threading.Event | None = None) -> None:
        run_adb(self.ensure_adb(), ["kill-server"], cancel=cancel)
