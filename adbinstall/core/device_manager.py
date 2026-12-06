"""设备管理：设备列表持有、并行刷新（一次 getprop 全量）、在线检查、断开。

刷新：ThreadPoolExecutor 并行取各设备 getprop 全量 + get-state；
单设备失败只标该设备 OFFLINE，不拖垮整批；props TTL 60s；WiFi IP TTL 5 分钟。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..adb.client import AdbClient
from ..errors import AdbCancelledError, AdbTimeoutError
from ..logging_setup import get_logger
from ..models import ConnectionType, DeviceInfo, DeviceStatus

log = get_logger(__name__)

PROPS_TTL = 60.0
WIFI_IP_TTL = 300.0


class DeviceManager:
    def __init__(self, client: AdbClient | None = None):
        self.client = client or AdbClient()
        self.devices: list[DeviceInfo] = []
        self._lock = threading.Lock()
        self._wifi_ip_at: dict[str, float] = {}
        # 最近一次 connect_wifi() 失败的 adb 原文（成功时清掉）；
        # connect_wifi() 失败只返回 None，调用方读这里拿原文（修审计 B9）。
        self.last_connect_error: str | None = None

    # -- 列表 -------------------------------------------------------------
    def find(self, device_id: str) -> DeviceInfo | None:
        with self._lock:
            for d in self.devices:
                if d.id == device_id:
                    return d
        return None

    def snapshot(self) -> list[DeviceInfo]:
        with self._lock:
            return list(self.devices)

    def _upsert(self, dev: DeviceInfo) -> None:
        with self._lock:
            for i, d in enumerate(self.devices):
                if d.id == dev.id:
                    dev.is_selected = d.is_selected
                    dev.remark = d.remark or dev.remark
                    self.devices[i] = dev
                    return
            self.devices.append(dev)

    def remove(self, device_id: str) -> None:
        with self._lock:
            self.devices = [d for d in self.devices if d.id != device_id]

    # -- 刷新 -------------------------------------------------------------
    def _fetch_one(self, device_id: str, status: DeviceStatus,
                   cancel: threading.Event | None) -> DeviceInfo | None:
        now = time.monotonic()
        existing = self.find(device_id)
        dev = existing or DeviceInfo(id=device_id)
        dev.status = status
        dev.is_online = status == DeviceStatus.ONLINE
        if dev.is_online:
            dev.disconnected = False  # v5 P1-11：再次出现时清掉“已断开”标记
            dev.last_seen_at = now  # S8：上次在线时间（在线时每次刷新都更新）
        dev.connection_type = (ConnectionType.WIFI if ":" in device_id
                               else ConnectionType.USB)
        if status == DeviceStatus.ONLINE:
            if now - dev.props_fetched_at > PROPS_TTL:
                try:
                    props = self.client.get_all_props(device_id, cancel=cancel)
                    dev.manufacturer = props.get("ro.product.manufacturer", "")
                    dev.model = props.get("ro.product.model", "")
                    dev.android_version = props.get("ro.build.version.release", "")
                    sdk = props.get("ro.build.version.sdk", "")
                    try:
                        dev.sdk_level = int(sdk)
                    except (TypeError, ValueError):
                        dev.sdk_level = None
                    dev.props_fetched_at = now
                except (AdbCancelledError, AdbTimeoutError):
                    # P1-2：单台超时/取消只标该设备 OFFLINE，不抛、不拖垮整批
                    dev.status = DeviceStatus.OFFLINE
                    dev.is_online = False
                    log.debug("取 %s 属性超时/取消，标 OFFLINE", device_id)
                except Exception as exc:  # noqa: BLE001 - 单设备失败只记日志
                    log.debug("取 %s 属性失败：%s", device_id, exc)
            # WiFi IP（TTL 5 分钟）
            if now - self._wifi_ip_at.get(device_id, 0) > WIFI_IP_TTL:
                try:
                    ips = self.client.wifi_ips(device_id, cancel=cancel)
                    dev.wifi_ips = ips
                    dev.wifi_ip = ", ".join(ips)
                    self._wifi_ip_at[device_id] = now
                except (AdbCancelledError, AdbTimeoutError):
                    dev.status = DeviceStatus.OFFLINE
                    dev.is_online = False
                    log.debug("取 %s WiFi IP 超时/取消，标 OFFLINE", device_id)
                except Exception as exc:  # noqa: BLE001
                    log.debug("取 %s WiFi IP 失败：%s", device_id, exc)
        return dev

    def refresh(self, cancel: threading.Event | None = None,
                on_progress=None) -> list[DeviceInfo]:
        """刷新设备：adb devices + 每设备并行取属性。返回当前设备快照。

        P1-2：单台超时/取消只标记该设备 OFFLINE/跳过，已取到的设备照常返回，
        不中断整批；整批取消时也返回已取到的部分结果。
        """
        try:
            self.client.start_server(cancel=cancel)
            found = self.client.devices(cancel=cancel)
        except (AdbCancelledError, AdbTimeoutError):
            log.debug("刷新设备被取消/超时，返回已有快照")
            return self.snapshot()
        results: list[DeviceInfo] = []
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(found)))) as ex:
            futs = {ex.submit(self._fetch_one, dev_id, status, cancel): dev_id
                    for dev_id, status in found}
            done = 0
            for fut, dev_id in futs.items():
                try:
                    dev = fut.result()
                except (AdbCancelledError, AdbTimeoutError):
                    # _fetch_one 本应内部消化；兜底：该设备标 OFFLINE 继续
                    dev = self.find(dev_id) or DeviceInfo(id=dev_id)
                    dev.status = DeviceStatus.OFFLINE
                    dev.is_online = False
                except Exception as exc:  # noqa: BLE001
                    log.debug("刷新设备失败：%s", exc)
                    dev = None
                if dev is not None:
                    results.append(dev)
                    self._upsert(dev)
                done += 1
                if on_progress:
                    on_progress(done, len(found))
        # v5 P1-11：刷新后消失的设备（USB 与 WiFi 一样）标 OFFLINE 保留，
        # 带 disconnected=True“已断开”标记，不直接移除；选中不丢
        # （_upsert 已保留 is_selected/remark）。
        found_ids = {dev_id for dev_id, _ in found}
        with self._lock:
            kept = []
            for d in self.devices:
                if d.id in found_ids:
                    kept.append(d)
                else:
                    d.status = DeviceStatus.OFFLINE
                    d.is_online = False
                    d.disconnected = True
                    kept.append(d)
            self.devices = kept
        return self.snapshot()

    def check_online(self, cancel: threading.Event | None = None) -> None:
        """轻量在线检查：只调 get-state，不取属性。"""
        def _check(dev: DeviceInfo) -> None:
            try:
                state = self.client.get_state(dev.id, cancel=cancel)
                dev.status = (DeviceStatus.ONLINE if state == "device"
                              else DeviceStatus.UNAUTHORIZED if state == "unauthorized"
                              else DeviceStatus.OFFLINE)
                dev.is_online = dev.status == DeviceStatus.ONLINE
            except Exception as exc:  # noqa: BLE001
                dev.status = DeviceStatus.OFFLINE
                dev.is_online = False
                log.debug("检查 %s 在线失败：%s", dev.id, exc)

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(self.devices)))) as ex:
            list(ex.map(_check, self.snapshot()))

    # -- M4：设备上已装版本对比 / S1：存储空间 ---------------------------
    def get_installed_versions(
            self, devices: list[DeviceInfo], apks,
            cancel: threading.Event | None = None,
            cache_ttl: float = 60.0,
            timeout_per_device: float = 5.0
    ) -> dict[str, dict[str, tuple[str | None, int | None]]]:
        """M4：批量并行查选中 APK 包名在各设备上的已装版本。

        复用 AdbClient.get_installed_version；结果缓存 60 秒（写回
        DeviceInfo.installed_versions）；每台超时 5 秒；查不到写 (None, None)
        （UI 显示“未知”），绝不拦安装。返回 {device_id: {包名: (vn, vc)}}。
        """
        from ..models import ApkInfo  # 局部 import，避免循环
        packages: list[str] = []
        for apk in apks:
            pkg = getattr(apk, "package_name", None)
            if pkg and pkg not in packages:
                packages.append(pkg)
        out: dict[str, dict[str, tuple[str | None, int | None]]] = {}
        if not packages:
            return out
        now = time.monotonic()
        jobs: list[tuple[DeviceInfo, str]] = []
        for dev in devices:
            if dev.status != DeviceStatus.ONLINE:
                out[dev.id] = {pkg: (None, None) for pkg in packages}
                continue
            fresh = (now - dev.installed_versions_at <= cache_ttl
                     and all(pkg in dev.installed_versions for pkg in packages))
            if fresh:
                out[dev.id] = {pkg: dev.installed_versions[pkg] for pkg in packages}
                continue
            for pkg in packages:
                jobs.append((dev, pkg))

        def _query(job: tuple[DeviceInfo, str]):
            dev, pkg = job
            try:
                return dev.id, pkg, self.client.get_installed_version(
                    dev.id, pkg, cancel=cancel, timeout=timeout_per_device)
            except Exception as exc:  # noqa: BLE001 - 单台查不到写“未知”
                log.debug("查 %s 上 %s 已装版本失败：%s", dev.id, pkg, exc)
                return dev.id, pkg, (None, None)

        if jobs:
            by_id = {d.id: d for d in devices}
            with ThreadPoolExecutor(max_workers=min(16, len(jobs))) as ex:
                for dev_id, pkg, ver in ex.map(_query, jobs):
                    out.setdefault(dev_id, {})[pkg] = ver
                    # 写回调用方传进来的设备对象（不是只写管理器内部列表），
                    # 否则 60 秒缓存永远不命中
                    dev = by_id.get(dev_id)
                    if dev is not None:
                        dev.installed_versions[pkg] = ver
                        dev.installed_versions_at = time.monotonic()
        for dev in devices:
            out.setdefault(dev.id, {pkg: (None, None) for pkg in packages})
        return out

    def get_free_space(self, device: DeviceInfo,
                       cancel: threading.Event | None = None) -> int | None:
        """S1：df /data 剩余空间（字节），查不到返回 None（不拦截）。"""
        try:
            free = self.client.free_space_bytes(device.id, cancel=cancel)
        except Exception as exc:  # noqa: BLE001
            log.debug("查 %s 剩余空间失败：%s", device.id, exc)
            return None
        device.free_space_bytes = free
        return free

    # -- S8：设备信息扩展（电量 + 剩余空间 + Android 版本 + 上次在线时间） --
    def get_device_extras(self, device: DeviceInfo,
                          cancel: threading.Event | None = None,
                          timeout_per_device: float = 5.0
                          ) -> dict:
        """S8：一次调用并行取电量、剩余空间与 Android 版本。

        电量（dumpsys battery）与剩余空间（df /data）并行查；Android 版本
        优先用刷新时已取的 device.android_version，空时再并行取一次 getprop。
        单台总超时 timeout_per_device 秒（默认 5 秒）：超时/查不到的项写
        None（或沿用设备上已有值），绝不拖慢设备刷新、不拦安装。
        返回 {"battery_level": int|None, "free_space_bytes": int|None,
              "android_version": str, "last_seen_at": float|None}，
        同时写回 device.battery_level / free_space_bytes / android_version。
        """
        def _battery():
            try:
                return self.client.battery_level(device.id, cancel=cancel,
                                                 timeout=timeout_per_device)
            except Exception as exc:  # noqa: BLE001
                log.debug("查 %s 电量失败：%s", device.id, exc)
                return None

        def _space():
            try:
                return self.client.free_space_bytes(device.id, cancel=cancel,
                                                    timeout=timeout_per_device)
            except Exception as exc:  # noqa: BLE001
                log.debug("查 %s 剩余空间失败：%s", device.id, exc)
                return None

        def _version():
            if device.android_version:
                return device.android_version
            try:
                return self.client.get_prop(
                    device.id, "ro.build.version.release", cancel=cancel) or ""
            except Exception as exc:  # noqa: BLE001
                log.debug("查 %s Android 版本失败：%s", device.id, exc)
                return ""

        jobs = {"battery_level": _battery, "free_space_bytes": _space,
                "android_version": _version}
        out: dict = {"battery_level": None, "free_space_bytes": None,
                     "android_version": device.android_version or ""}
        deadline = time.monotonic() + max(0.1, timeout_per_device)
        ex = ThreadPoolExecutor(max_workers=3)
        try:
            futs = {ex.submit(fn): key for key, fn in jobs.items()}
            for fut, key in futs.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    out[key] = fut.result(timeout=remaining)
                except Exception as exc:  # noqa: BLE001 - 超时/失败记 None
                    log.debug("取 %s 的 %s 超时/失败：%s", device.id, key, exc)
                    out[key] = None
        finally:
            # 不等超时任务跑完（否则 5 秒上限失效）；跑着的线程随解释器退出收尾。
            ex.shutdown(wait=False, cancel_futures=True)
        if out.get("battery_level") is not None:
            device.battery_level = out["battery_level"]
        if out.get("free_space_bytes") is not None:
            device.free_space_bytes = out["free_space_bytes"]
        if out.get("android_version"):
            device.android_version = out["android_version"]
        out["last_seen_at"] = device.last_seen_at or None
        return out

    # -- WiFi -------------------------------------------------------------
    def connect_wifi(self, address: str,
                     cancel: threading.Event | None = None) -> DeviceInfo | None:
        ok, raw = self.client.connect_wifi(address, cancel=cancel)
        if not ok:
            self.last_connect_error = raw or "adb connect 未返回成功"
            return None
        # P2-10：get_state 不用默认 30s，连接后状态确认 10s 足够；
        # 兼容不接受 timeout 参数的旧 client（如测试桩）
        try:
            state = self.client.get_state(address, cancel=cancel, timeout=10.0)
        except TypeError:
            state = self.client.get_state(address, cancel=cancel)
        if state != "device":
            self.last_connect_error = (
                f"连接后设备状态为 {state!r}，不是 device"
                "（可能未授权，请在手机上点“允许 USB 调试”）")
            return None
        self.last_connect_error = None
        dev = self._fetch_one(address, DeviceStatus.ONLINE, cancel)
        if dev is not None:
            dev.connection_type = ConnectionType.WIFI
            self._upsert(dev)
        return dev

    def disconnect(self, device: DeviceInfo,
                   cancel: threading.Event | None = None) -> bool:
        if device.connection_type == ConnectionType.WIFI:
            ok, _raw = self.client.disconnect_wifi(device.id, cancel=cancel)
            device.status = DeviceStatus.OFFLINE
            device.is_online = False
            return ok
        self.remove(device.id)
        return True
