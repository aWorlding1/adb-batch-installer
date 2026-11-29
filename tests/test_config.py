"""config 测试：原版 settings.json 兼容读取 + 损坏恢复。"""
import json

from adbinstall.config import SettingsStore


LEGACY_JSON = {
    "AdbPath": "C:\\platform-tools\\adb.exe",
    "UsbConcurrency": 6,
    "WifiConcurrency": 4,
    "InstallReplace": True,
    "GrantPermissions": True,
    "AllowDowngrade": False,
    "AllowTestPackages": False,
    "LaunchAfterInstall": True,
    "SavedWifiDevices": ["192.168.1.10:5555"],
    "Theme": "Dark",
    "WindowWidth": 1180,
    "WindowHeight": 780,
}


def test_legacy_settings_compat(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(LEGACY_JSON), encoding="utf-8")
    store = SettingsStore(p)
    s = store.load()
    assert s.adb_path == "C:\\platform-tools\\adb.exe"
    assert s.usb_concurrency == 6
    assert s.wifi_concurrency == 4
    assert s.launch_after_install is True
    assert s.saved_wifi_devices == ["192.168.1.10:5555"]
    assert s.theme == "Dark"
    # v2 新增字段补默认
    assert s.install_mode == "ADB"
    assert s.ftp_endpoints == {}
    assert s.global_concurrency == 8


def test_missing_fields_get_defaults(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"Theme": "Dark"}), encoding="utf-8")
    s = SettingsStore(p).load()
    assert s.theme == "Dark"
    assert s.usb_concurrency == 4  # 缺失补默认
    assert s.wifi_concurrency == 2
    assert s.install_replace is True


def test_corrupt_settings_isolated(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text("{not valid json!!!", encoding="utf-8")
    store = SettingsStore(p)
    s = store.load()
    assert s.usb_concurrency == 4  # 恢复默认
    assert store.corrupt_file is not None
    assert store.corrupt_file.exists()
    assert store.corrupt_file.name.startswith("settings.corrupt.")
    assert not p.exists()  # 原文件已改名隔离


def test_atomic_save_roundtrip(tmp_path):
    p = tmp_path / "settings.json"
    store = SettingsStore(p)
    s = store.load()
    s.usb_concurrency = 7
    s.ftp_endpoints = {"192.168.1.10:2121": {"host": "192.168.1.10", "port": 2121}}
    s.last_scan_subnet = "192.168.1.0/24"
    store.save(s)
    s2 = SettingsStore(p).load()
    assert s2.usb_concurrency == 7
    assert s2.ftp_endpoints["192.168.1.10:2121"]["port"] == 2121
    assert s2.last_scan_subnet == "192.168.1.0/24"


def test_clamp_out_of_range(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"UsbConcurrency": 99, "WifiConcurrency": 0,
                             "install_mode": "XXX"}), encoding="utf-8")
    s = SettingsStore(p).load()
    assert s.usb_concurrency == 16
    assert s.wifi_concurrency == 1
    assert s.install_mode == "ADB"
