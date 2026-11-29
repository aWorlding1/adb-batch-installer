"""AXML 解析测试：两个真实 APK + 手工构造的小 AXML。"""
import struct
import zipfile

import pytest

from adbinstall.apk.axml import parse_axml
from adbinstall.apk.parser import parse_apk
from conftest import REAL_APKS


@pytest.mark.parametrize("path,package,version,code", [
    (REAL_APKS["bbkmusic"], "com.android.bbkmusic", "10.7.6.0", 1007060),
    (REAL_APKS["gallery"], "com.vivo.gallery", "8.8.2.6", 8080206),
])
def test_real_apk(path, package, version, code):
    if not __import__("os").path.exists(path):
        pytest.skip("真实 APK 不存在")
    apk = parse_apk(path)
    assert apk.package_name == package
    assert apk.version_name == version
    assert apk.version_code == code
    assert apk.file_size > 0
    assert apk.min_sdk is not None
    assert apk.parse_status.value in ("OK", "PARTIAL")
    assert apk.app_name  # 引用已解出：Music / Albums


def test_real_apk_bbkmusic_fields():
    if not __import__("os").path.exists(REAL_APKS["bbkmusic"]):
        pytest.skip("真实 APK 不存在")
    apk = parse_apk(REAL_APKS["bbkmusic"])
    assert apk.app_name == "Music"
    assert apk.min_sdk == 28
    assert apk.icon_bytes  # 图标已读出


def test_parse_missing_file():
    apk = parse_apk("/tmp/does-not-exist-xyz.apk")
    assert apk.parse_status.value == "FAILED"
    assert apk.package_name is None


def test_parse_not_an_apk(tmp_path):
    bad = tmp_path / "bad.apk"
    bad.write_text("not a zip at all")
    apk = parse_apk(str(bad))
    assert apk.parse_status.value == "FAILED"
    # 解析失败不阻止安装：仍有路径与大小
    assert apk.path == str(bad)


# --- 手工构造最小 AXML（UTF-16 字符串池） -------------------------------
def _build_mini_axml() -> bytes:
    strings = ["manifest", "package", "com.example.test",
               "http://schemas.android.com/apk/res/android",
               "versionName", "1.0", "versionCode"]
    # 字符串池
    pool = bytearray()
    offsets = []
    body = bytearray()
    for s in strings:
        offsets.append(len(body))
        enc = s.encode("utf-16-le")
        body += struct.pack("<H", len(s)) + enc + b"\x00\x00"
    strings_start = 28 + len(strings) * 4
    pool += struct.pack("<HHI", 0x0001, 28, strings_start + len(body))
    pool += struct.pack("<IIIII", len(strings), 0, 0, strings_start, 0)
    for o in offsets:
        pool += struct.pack("<I", o)
    pool += body
    # start-element: <manifest package="com.example.test"
    #   android:versionName="1.0" android:versionCode=1>
    attrs = []
    # package（无命名空间，字符串值）
    attrs.append(struct.pack("<iiiHBBI", -1, 1, 2, 8, 0, 0x03, 2))
    # versionName（android 命名空间，字符串值）
    attrs.append(struct.pack("<iiiHBBI", 3, 4, 5, 8, 0, 0x03, 5))
    # versionCode（android 命名空间，整数）
    attrs.append(struct.pack("<iiiHBBI", 3, 6, -1, 8, 0, 0x10, 1))
    el = struct.pack("<HHI", 0x0102, 36, 36 + len(attrs) * 20)
    el += struct.pack("<II", 1, 0xFFFFFFFF)          # line, comment
    el += struct.pack("<iiHHHHHH", -1, 0, 20, 20, len(attrs), 0xFFFF, 0xFFFF, 0xFFFF)
    for a in attrs:
        el += a
    header = struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(el))
    return header + bytes(pool) + el


def test_mini_axml():
    els = parse_axml(_build_mini_axml())
    assert len(els) == 1
    manifest = els[0]
    assert manifest.name == "manifest"
    assert manifest.get("package") == "com.example.test"
    assert manifest.get("versionName",
                        "http://schemas.android.com/apk/res/android") == "1.0"
    assert manifest.get("versionCode",
                        "http://schemas.android.com/apk/res/android") == 1


def test_mini_axml_in_zip(tmp_path):
    apk_path = tmp_path / "mini.apk"
    with zipfile.ZipFile(apk_path, "w") as zf:
        zf.writestr("AndroidManifest.xml", _build_mini_axml())
    apk = parse_apk(str(apk_path))
    assert apk.package_name == "com.example.test"
    assert apk.version_name == "1.0"
    assert apk.version_code == 1
    assert apk.parse_status.value == "OK"
