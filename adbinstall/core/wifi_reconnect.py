"""v5 M10：WiFi 设备断线自动重连（核心层，纯标准库，不 import Qt/Tk）。

接口（与 Qt 侧后备类同签名，核心落地后 Qt/Tk 自动改用本类）：
    WifiReconnectManager(connect_fn, on_reconnected=None, on_gave_up=None,
                         enabled=True, delays=(30, 60, 120), max_attempts=5)
    device_offline(device) / device_online(device) /
    device_disconnected_manually(device) / stop()

语义：
- 掉线后按 delays 退避重试（用完一轮后重复最后一档），最多 max_attempts 次；
  连上调 on_reconnected(device)，max_attempts 次都失败调 on_gave_up(device)
  并停手，同时记入 unstable（“连接不稳定”，供 UI 标灰/提示）。
- 只重连调用方传进来的设备：是否“本工具连上的”由调用方判断
  （Qt 侧只对 saved_wifi_devices 里的设备调 device_offline）；
  手动断开的设备记入 _manual，不再追；device_online 取消待重试。
- connect_fn(device) -> 是否连上（bool 或 DeviceInfo/None 都接受，
  truthy 即成功）；回调异常不炸重连线程。
- enabled 是公开属性，UI 改设置后可直接改 mgr.enabled 即时生效。
- v6 G-8（新 P2-6/7/8）：
  - _attempt 在 connect_fn 返回后、调回调前再检查一次 _manual 与
    _stopped——手动断开撞上正在执行的 connect_fn 时不再报“已自动重连”。
  - 只有 offline（或快照里消失，即调用方不传 state）才进重连；
    unauthorized / no permissions 走授权提示分支（device_offline 返回
    "auth"，不烧 5 次重连）；unknown 等不确定状态不进重连。
  - pending 按稳定键去重：备注（remark）优先，其次序列号（serial），
    最后才是设备 id（WiFi 设备 id 是 IP:端口，换 IP 会变）。设备换 IP
    后上线，device_online 按备注/序列号也能取消旧 pending。
"""
from __future__ import annotations

import threading

from ..logging_setup import get_logger

log = get_logger(__name__)

# v6 G-8（新 P2-7）：掉线判定口径——只有 offline 才进重连；
# unauthorized / no permissions 是权限问题，重连解决不了，走授权提示。
AUTH_STATES = ("unauthorized", "no permissions")
RECONNECTABLE_STATES = ("offline",)


def classify_offline_state(state) -> str:
    """把 watcher/快照里的设备状态分成三类（供 UI 的掉线判定调用）：

    "reconnect"——offline，或 state 为空（调用方只知道“设备从快照里消失”）；
    "auth"——unauthorized / no permissions（去手机上授权，不进重连）；
    "ignore"——unknown 等不确定状态（不烧重连次数，等快照进一步确认）。
    """
    s = str(state or "").strip().lower()
    if not s or s in RECONNECTABLE_STATES or s == "device offline":
        return "reconnect"
    if s in AUTH_STATES:
        return "auth"
    return "ignore"


class WifiReconnectManager:
    """WiFi 断线自动重连管理器（后台 threading.Timer 退避重试）。"""

    def __init__(self, connect_fn, on_reconnected=None, on_gave_up=None,
                 enabled=True, delays=(30, 60, 120), max_attempts=5):
        self.connect_fn = connect_fn
        self.on_reconnected = on_reconnected
        self.on_gave_up = on_gave_up
        self.enabled = bool(enabled)
        self.delays = tuple(delays) or (30,)
        self.max_attempts = max(1, int(max_attempts))
        self._pending: dict[str, dict] = {}
        self._manual: set[str] = set()
        self._unstable: set[str] = set()
        self._lock = threading.Lock()
        self._stopped = False

    # -- 状态查询（供 UI 标“连接不稳定”/查重试进度） ----------------------
    @staticmethod
    def _stable_key(device) -> str:
        """pending 的稳定键：备注 > 序列号 > 设备 id。

        WiFi 设备 id 是 IP:端口，换 IP 会变，不能当去重键；备注（用户给
        设备起的名）与序列号换 IP 不变。备注/序列号都没有时回落到 id
        （与 v5 行为一致）。device 可传 DeviceInfo / dict / 字符串 id。
        """
        if isinstance(device, str):
            return device
        if isinstance(device, dict):
            for field in ("serial", "remark", "id", "key"):
                v = device.get(field)
                if v:
                    return str(v)
            return ""
        for attr in ("serial", "remark"):
            v = getattr(device, attr, None)
            if v:
                return str(v)
        return str(getattr(device, "id", "") or "")

    @staticmethod
    def _key(device) -> str:
        """与 _stable_key 同义（历史名字，保留兼容）。"""
        return WifiReconnectManager._stable_key(device)

    @staticmethod
    def _device_id(device) -> str:
        """设备 id 本身（IP:端口或序列号），与稳定键区分开用。"""
        if isinstance(device, str):
            return device
        if isinstance(device, dict):
            return str(device.get("id") or device.get("key") or "")
        return str(getattr(device, "id", "") or "")

    def _lookup_keys(self, device_or_id) -> set[str]:
        """is_unstable/attempts_for 的查找键集合：稳定键 + 设备 id。

        调用方只拿得到 id 字符串时也能查到按备注建的 pending/不稳定标记。
        """
        if isinstance(device_or_id, str):
            return {device_or_id}
        return {k for k in (self._stable_key(device_or_id),
                            self._device_id(device_or_id)) if k}

    def is_unstable(self, device_or_id) -> bool:
        """该设备是否因重连 max_attempts 次都失败被标“连接不稳定”。"""
        keys = self._lookup_keys(device_or_id)
        with self._lock:
            return bool(keys & self._unstable)

    @property
    def unstable_devices(self) -> set[str]:
        """当前被标“连接不稳定”的设备 id 集合（副本）。"""
        with self._lock:
            return set(self._unstable)

    def attempts_for(self, device_or_id) -> int:
        """该设备当前已重试次数（不在重试中为 0）。"""
        keys = self._lookup_keys(device_or_id)
        with self._lock:
            for key in keys:
                entry = self._pending.get(key)
                if entry is not None:
                    return int(entry["attempt"])
            return 0

    @property
    def pending_devices(self) -> list[str]:
        """正在等重试的设备 id 列表。"""
        with self._lock:
            return list(self._pending)

    # -- 事件 -------------------------------------------------------------
    def device_offline(self, device, state: str | None = None) -> str:
        """设备掉线：按状态决定进重连、走授权提示，还是忽略。

        state：watcher/快照里的设备状态（"offline" / "unauthorized" /
        "no permissions" / "unknown" / None）。None 表示调用方只知道
        “设备从快照里消失”，按 offline 处理。
        返回 "reconnect"（已安排重连）/ "auth"（未授权，去手机上授权，
        不进重连）/ "ignore"（未安排：已禁用/已停止/手动断开过/重复掉线/
        状态不确定）。
        """
        kind = classify_offline_state(state)
        if kind == "auth":
            key = self._key(device)
            log.warning("WiFi 设备 %s 未授权（%s），不自动重连："
                        "请在手机上点“允许 USB 调试”后再手动重连",
                        key, state)
            return "auth"
        if kind == "ignore":
            log.debug("WiFi 设备状态 %r 不确定，不进自动重连", state)
            return "ignore"
        key = self._key(device)
        if not key or not self.enabled or self._stopped:
            return "ignore"
        with self._lock:
            if key in self._manual or key in self._pending:
                return "ignore"
            self._pending[key] = {"device": device, "attempt": 0,
                                  "timer": None,
                                  "device_id": self._device_id(device)}
        log.info("WiFi 设备 %s 掉线，开始自动重连（最多 %d 次）",
                 key, self.max_attempts)
        self._schedule(key)
        return "reconnect"

    def _schedule(self, key: str) -> None:
        with self._lock:
            entry = self._pending.get(key)
            if entry is None or self._stopped or not self.enabled:
                return
            delay = self.delays[min(entry["attempt"], len(self.delays) - 1)]
            timer = threading.Timer(delay, self._attempt, args=(key,))
            timer.daemon = True
            entry["timer"] = timer
        timer.start()

    def _attempt(self, key: str) -> None:
        with self._lock:
            entry = self._pending.get(key)
            if entry is None or self._stopped or not self.enabled:
                return
            device = entry["device"]
            attempt = entry["attempt"] + 1
            entry["attempt"] = attempt
        ok = False
        try:
            ok = bool(self.connect_fn(device))
        except Exception as exc:  # noqa: BLE001 - 重连失败按“没连上”处理
            log.debug("WiFi 重连 %s 第 %d 次异常：%s", key, attempt, exc)
            ok = False
        # v6 G-8（新 P2-6）：connect_fn 返回后、调回调前再检查一次
        # _manual 与 _stopped——用户在 connect 这一秒内手动断开时，
        # 不再报“已自动重连”把设备连回来，也不再继续排下一次。
        with self._lock:
            if self._stopped or key in self._manual:
                self._pending.pop(key, None)
                log.info("WiFi 设备 %s 重连期间被手动断开/管理器已停，"
                         "取消本次重连结果", key)
                return
        if ok:
            with self._lock:
                self._pending.pop(key, None)
                self._unstable.discard(key)
            log.info("WiFi 设备 %s 重连成功（第 %d 次）", key, attempt)
            if self.on_reconnected is not None:
                try:
                    self.on_reconnected(device)
                except Exception:  # noqa: BLE001 - 回调异常不炸重连线程
                    log.warning("on_reconnected 回调异常（已忽略）", exc_info=True)
            return
        log.warning("WiFi 设备 %s 重连第 %d 次失败（共 %d 次）",
                    key, attempt, self.max_attempts)
        if attempt >= self.max_attempts:
            with self._lock:
                self._pending.pop(key, None)
                self._unstable.add(key)
            log.warning("WiFi 设备 %s 重连 %d 次都失败，标“连接不稳定”并停手",
                        key, self.max_attempts)
            if self.on_gave_up is not None:
                try:
                    self.on_gave_up(device)
                except Exception:  # noqa: BLE001 - 回调异常不炸重连线程
                    log.warning("on_gave_up 回调异常（已忽略）", exc_info=True)
            return
        self._schedule(key)

    def _cancel_pending(self, key: str) -> None:
        with self._lock:
            entry = self._pending.pop(key, None)
        if entry is not None and entry.get("timer") is not None:
            try:
                entry["timer"].cancel()
            except Exception:  # noqa: BLE001
                pass

    def _cancel_pending_for_device(self, device) -> None:
        """按稳定键 + 设备 id + 备注三路取消 pending。

        v6 G-8（新 P2-8）：设备换 IP 后上线，device_online 传进来的是
        新 id——只按新 id 取消对不上旧 pending；备注/序列号不变，所以
        三路里任何一路命中都取消（旧 pending 不再对着旧 IP 空转 5 次）。
        """
        keys = self._lookup_keys(device)
        remark = ""
        if isinstance(device, dict):
            remark = str(device.get("remark") or "")
        else:
            remark = str(getattr(device, "remark", "") or "")
        doomed: list[str] = []
        with self._lock:
            for pkey, entry in self._pending.items():
                dev = entry.get("device")
                entry_id = entry.get("device_id") or ""
                entry_remark = ""
                if isinstance(dev, dict):
                    entry_remark = str(dev.get("remark") or "")
                elif dev is not None:
                    entry_remark = str(getattr(dev, "remark", "") or "")
                if (pkey in keys or entry_id in keys
                        or (remark and entry_remark
                            and remark == entry_remark)):
                    doomed.append(pkey)
        for pkey in doomed:
            self._cancel_pending(pkey)

    def device_online(self, device) -> None:
        self._cancel_pending_for_device(device)
        keys = self._lookup_keys(device)
        with self._lock:
            for key in keys:
                self._manual.discard(key)
                self._unstable.discard(key)

    def device_disconnected_manually(self, device) -> None:
        key = self._key(device)
        self._cancel_pending_for_device(device)
        if key:
            with self._lock:
                self._manual.add(key)
                self._unstable.discard(key)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            entries = list(self._pending.values())
            self._pending.clear()
        for entry in entries:
            if entry.get("timer") is not None:
                try:
                    entry["timer"].cancel()
                except Exception:  # noqa: BLE001
                    pass
