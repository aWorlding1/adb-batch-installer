"""配对自动连接（B3）与设备刷新并行（B6）测试：均用注入的假依赖，不调真 adb。"""
import threading
import time

from adbinstall.core.device_manager import DeviceManager
from adbinstall.core.pairing import auto_connect_after_pair
from adbinstall.models import DeviceStatus


def test_auto_connect_per_port_timeout():
    # 10 个端口逐个试：前 9 个失败、第 10 个成功；每次 connect 瞬时返回
    attempts = []

    def connect(addr):
        attempts.append(addr)
        return addr.endswith(":5564")

    got = auto_connect_after_pair("adb", "192.168.1.10",
                                  mdns_discover=lambda: [],
                                  connect_fn=connect)
    assert got == "192.168.1.10:5564"
    assert len(attempts) == 10  # 每个端口只试一次


def test_auto_connect_all_fail_is_fast():
    t0 = time.monotonic()
    got = auto_connect_after_pair("adb", "192.168.1.10",
                                  mdns_discover=lambda: [],
                                  connect_fn=lambda addr: False)
    assert got is None
    # 10 个端口 × 1.5s 独立超时本应最长 15s；假 connect 瞬时失败，
    # 关键是绝不出现原版的 30s×10=300s 行为
    assert time.monotonic() - t0 < 5


def test_auto_connect_mdns_first():
    def discover():
        from adbinstall.models import MdnsDevice
        return [MdnsDevice(instance_name="Phone", service_type="_adb-tls-connect._tcp",
                           host="192.168.1.10", port=5555)]

    got = auto_connect_after_pair("adb", "192.168.1.10",
                                  mdns_discover=discover,
                                  connect_fn=lambda addr: True)
    assert got == "192.168.1.10:5555"


class _StubClient:
    def __init__(self, delay=0.2):
        self.delay = delay
        self.prop_calls = []

    def start_server(self, cancel=None):
        pass

    def devices(self, cancel=None):
        return [("D1", DeviceStatus.ONLINE), ("D2", DeviceStatus.ONLINE),
                ("D3", DeviceStatus.UNAUTHORIZED), ("D4", DeviceStatus.OFFLINE)]

    def get_all_props(self, device_id, cancel=None):
        time.sleep(self.delay)
        self.prop_calls.append(device_id)
        return {"ro.product.model": f"Model-{device_id}",
                "ro.product.manufacturer": "M",
                "ro.build.version.release": "14",
                "ro.build.version.sdk": "34"}

    def wifi_ips(self, device_id, cancel=None):
        return []


def test_device_refresh_parallel_and_unauthorized():
    mgr = DeviceManager(client=_StubClient(delay=0.2))
    t0 = time.monotonic()
    devs = mgr.refresh()
    dt = time.monotonic() - t0
    # 串行要 0.2s×2 台在线设备=0.4s+；并行应明显更快
    assert dt < 0.35, f"刷新用了 {dt:.2f}s，疑似串行"
    by_id = {d.id: d for d in devs}
    assert by_id["D1"].model == "Model-D1"
    assert by_id["D1"].status == DeviceStatus.ONLINE
    assert by_id["D3"].status == DeviceStatus.UNAUTHORIZED  # 未授权保留展示
    assert by_id["D4"].status == DeviceStatus.OFFLINE
    # 一次 getprop 全量：每台在线设备只调一次
    assert sorted(mgr.client.prop_calls) == ["D1", "D2"]


def test_device_manager_groups_by_id_string():
    # B11：分组按 id 字符串，不依赖对象引用相等
    from adbinstall.core.install_engine import build_tasks
    from adbinstall.models import ApkInfo, DeviceInfo
    d1 = DeviceInfo(id="D1")
    d1b = DeviceInfo(id="D1")  # 同一物理设备的另一个对象
    apk = ApkInfo(path="/a.apk", file_name="a.apk")
    tasks = build_tasks([d1, d1b], [apk])
    assert len(tasks) == 2
    assert tasks[0].id == tasks[1].id  # 同一设备+同一 APK => 同一任务 id


class _FailingConnectClient:
    """connect 失败的假 client：返回 adb 原文。"""

    def __init__(self, raw):
        self.raw = raw

    def connect_wifi(self, address, cancel=None):
        return False, self.raw

    def get_state(self, address, cancel=None):
        return "offline"


def test_connect_wifi_failure_keeps_raw_output():
    # B9：connect_wifi() 失败返回 None 时，原文必须留在 last_connect_error 里，
    # 界面才能展示，而不是只给一句通用翻译。
    raw = "failed to connect to 192.168.1.10:5555: Connection refused"
    mgr = DeviceManager(client=_FailingConnectClient(raw))
    assert mgr.connect_wifi("192.168.1.10:5555") is None
    assert mgr.last_connect_error == raw

    # 状态不是 device 的失败也要留原文
    class _BadStateClient(_FailingConnectClient):
        def connect_wifi(self, address, cancel=None):
            return True, "connected to 192.168.1.10:5555"

        def get_state(self, address, cancel=None):
            return "unauthorized"

    mgr2 = DeviceManager(client=_BadStateClient(raw))
    assert mgr2.connect_wifi("192.168.1.10:5555") is None
    assert "unauthorized" in (mgr2.last_connect_error or "")
