import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 真实 APK 仅用于“解析真实包”的冒烟用例；默认路径不存在时用例自动跳过。
# 本地跑真实包解析时用环境变量 ADB_TEST_REAL_APKS 传入 JSON，例如：
#   {"bbkmusic": "/path/to/bbkmusic.apk", "gallery": "/path/to/gallery.apk"}
_DEFAULT_REAL_APKS = {
    "bbkmusic": "tests/fixtures/bbkmusic.apk",
    "gallery": "tests/fixtures/gallery.apk",
}
try:
    REAL_APKS = json.loads(os.environ.get("ADB_TEST_REAL_APKS", "") or "{}")
    if not isinstance(REAL_APKS, dict):
        REAL_APKS = {}
except ValueError:
    REAL_APKS = {}
REAL_APKS = {**_DEFAULT_REAL_APKS, **REAL_APKS}

FAKE_ADB = """#!/usr/bin/env python3
import sys, time
args = sys.argv[1:]
def out(s):
    print(s, flush=True)
if args[:1] == ["version"]:
    out("Android Debug Bridge version 1.0.41")
elif args[:1] == ["devices"]:
    out("List of devices attached")
    out("emulator-5554\\tdevice")
    out("R5C123ABC\\tunauthorized")
    out("OFFLINE1\\toffline")
elif args[:1] == ["sleep"]:
    time.sleep(30)
elif args[:1] == ["pair"]:
    out("Enter pairing code")
    line = sys.stdin.readline()
    if line.strip() == "123456":
        out("Successfully paired to 192.168.1.10:37123")
    else:
        out("Failed to pair")
        sys.exit(1)
elif args[:1] == ["mdns"]:
    out("List of mdns services")
    out("Xiaomi 14 Pro\\t_adb-tls-connect._tcp.\\t192.168.1.10:5555")
    out("Xiaomi 14 Pro\\t_adb-tls-pairing._tcp.\\t192.168.1.10:37123")
elif args[:2] == ["-s", "emulator-5554"] and args[2:4] == ["shell", "getprop"]:
    out("[ro.product.model]: [Pixel 8]")
    out("[ro.product.manufacturer]: [Google]")
    out("[ro.build.version.release]: [14]")
    out("[ro.build.version.sdk]: [34]")
elif args[-2:] == ["install", "OK.apk"] or (len(args) >= 2 and args[-2] == "install"):
    out("Success")
elif args[:1] == ["connect"]:
    out(f"connected to {args[1]}")
else:
    out("ok")
"""
