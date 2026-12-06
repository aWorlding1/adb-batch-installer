"""v4 M7/M8：APK 详情（签名/权限/架构）与分包检测/安装。

签名验证方式：本机无 apksigner/aapt/java，用 openssl 生成自签名证书
再包成 PKCS#7（.RSA），解析器输出与 openssl 算出的证书 DER SHA-256
逐字节比对；另用两个真实 vivo APK（conftest.REAL_APKS）抽查，与
openssl pkcs7 提取的证书指纹比对。
"""
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from conftest import REAL_APKS

from adbinstall.apk.bundletool import (
    BUNDLETOOL_DOWNLOAD_URL, build_install_apks_command, find_bundletool,
    install_split_apks, missing_bundletool_message)
from adbinstall.apk.cache import ApkCache
from adbinstall.apk.details import (abi_text, detail_rows, format_apk_details,
                                   permission_text)
from adbinstall.apk.parser import parse_apk
from adbinstall.apk.splits import detect_split
from adbinstall.core.install_engine import (
    InstallEngine, InstallOptions, build_tasks)
from adbinstall.models import (ApkInfo, ConnectionType, DeviceInfo,
                               DeviceStatus, InstallStatus)

ANDROID_NS = "http://schemas.android.com/apk/res/android"


# --- 手工构造 AXML（UTF-16 字符串池，通用版）------------------------------
def _build_axml(elements):
    # elements: [(元素名, [(命名空间或 None, 属性名, 's' 或 'i', 值), ...])]
    strings = []

    def sidx(s):
        if s not in strings:
            strings.append(s)
        return strings.index(s)

    for name, attrs in elements:
        sidx(name)
        for ns, attr, kind, val in attrs:
            if ns:
                sidx(ns)
            sidx(attr)
            if kind == "s":
                sidx(val)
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
    chunks = bytearray()
    for name, attrs in elements:
        raw_attrs = []
        for ns, attr, kind, val in attrs:
            ns_i = sidx(ns) if ns else -1
            if kind == "s":
                raw_attrs.append(struct.pack(
                    "<iiiHBBI", ns_i, sidx(attr), sidx(val), 8, 0, 0x03,
                    sidx(val)))
            else:
                raw_attrs.append(struct.pack(
                    "<iiiHBBI", ns_i, sidx(attr), -1, 8, 0, 0x10, val))
        el = struct.pack("<HHI", 0x0102, 36, 36 + len(raw_attrs) * 20)
        el += struct.pack("<II", 1, 0xFFFFFFFF)
        el += struct.pack("<iiHHHHHH", -1, sidx(name), 20, 20,
                          len(raw_attrs), 0xFFFF, 0xFFFF, 0xFFFF)
        for a in raw_attrs:
            el += a
        chunks += el
    header = struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(chunks))
    return header + bytes(pool) + bytes(chunks)


def _manifest_axml(package="com.example.test", version="1.0", code=1,
                   permissions=(), min_sdk=None, target_sdk=None,
                   app_name="TestApp"):
    elements = [
        ("manifest", [(None, "package", "s", package),
                      (ANDROID_NS, "versionName", "s", version),
                      (ANDROID_NS, "versionCode", "i", code)]),
    ]
    if min_sdk is not None or target_sdk is not None:
        sdk_attrs = []
        if min_sdk is not None:
            sdk_attrs.append((ANDROID_NS, "minSdkVersion", "i", min_sdk))
        if target_sdk is not None:
            sdk_attrs.append((ANDROID_NS, "targetSdkVersion", "i", target_sdk))
        elements.append(("uses-sdk", sdk_attrs))
    for perm in permissions:
        elements.append(("uses-permission",
                         [(ANDROID_NS, "name", "s", perm)]))
    elements.append(("application",
                     [(ANDROID_NS, "label", "s", app_name)]))
    return _build_axml(elements)


def _make_apk_bytes(package="com.example.test", version="1.0", code=1,
                    permissions=(), abis=(), min_sdk=None, target_sdk=None,
                    rsa_bytes=None, app_name="TestApp"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("AndroidManifest.xml",
                    _manifest_axml(package, version, code, permissions,
                                   min_sdk, target_sdk, app_name))
        for abi in abis:
            zf.writestr("lib/%s/libtest.so" % abi, b"\x7fELF fake")
        if rsa_bytes is not None:
            zf.writestr("META-INF/TEST.RSA", rsa_bytes)
    return buf.getvalue()


def _write_apk(tmp_path, name, **kw):
    p = tmp_path / name
    p.write_bytes(_make_apk_bytes(**kw))
    return p


def _dev(id_="emulator-5554"):
    return DeviceInfo(id=id_, connection_type=ConnectionType.USB,
                      model="M", status=DeviceStatus.ONLINE)


# --- openssl 自签名证书 + PKCS#7（.RSA）------------------------------------
@pytest.fixture(scope="module")
def signed_cert(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("本机无 openssl，无法生成自签名证书")
    d = tmp_path_factory.mktemp("cert")
    key, cert, data, rsa = (d / "k.pem", d / "c.pem",
                            d / "data.txt", d / "TEST.RSA")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", str(key), "-out", str(cert), "-days", "3650",
                    "-nodes", "-subj", "/CN=Test Signer/O=Test Org"],
                   check=True, capture_output=True)
    data.write_text("hello")
    subprocess.run(["openssl", "smime", "-sign", "-binary", "-in", str(data),
                    "-signer", str(cert), "-inkey", str(key),
                    "-outform", "DER", "-out", str(rsa), "-nodetach"],
                   check=True, capture_output=True)
    der = subprocess.run(["openssl", "x509", "-in", str(cert),
                          "-outform", "DER"], check=True,
                         capture_output=True).stdout
    return {"rsa_bytes": rsa.read_bytes(),
            "sha256": hashlib.sha256(der).hexdigest()}


# --- M7：签名 ---------------------------------------------------------------
def test_signature_matches_openssl(signed_cert, tmp_path):
    """解析器输出 == openssl 算出的证书 DER SHA-256（自签名 PKCS#7）。"""
    apk_path = _write_apk(tmp_path, "signed.apk",
                          rsa_bytes=signed_cert["rsa_bytes"])
    apk = parse_apk(str(apk_path))
    assert apk.parse_status.value in ("OK", "PARTIAL")
    assert apk.signature_sha256 == signed_cert["sha256"]
    assert len(apk.signature_sha256) == 64


def test_signature_garbage_rsa_is_unknown(tmp_path):
    apk_path = _write_apk(tmp_path, "bad-sig.apk", rsa_bytes=b"not a pkcs7 blob")
    apk = parse_apk(str(apk_path))
    assert apk.signature_sha256 is None
    assert apk.package_name == "com.example.test"  # 签名失败不拦解析/安装
    assert "签名未知" in format_apk_details(apk)


def test_signature_absent_is_unknown(tmp_path):
    apk_path = _write_apk(tmp_path, "nosig.apk")
    apk = parse_apk(str(apk_path))
    assert apk.signature_sha256 is None


def test_real_apk_signature_matches_openssl():
    """真实 APK 抽查：解析器指纹 == openssl pkcs7 提取的证书指纹。"""
    if shutil.which("openssl") is None:
        pytest.skip("本机无 openssl")
    for key in ("bbkmusic", "gallery"):
        path = REAL_APKS[key]
        if not os.path.exists(path):
            pytest.skip("真实 APK 不存在：%s" % path)
        apk = parse_apk(path)
        assert apk.signature_sha256, "%s 应解析出签名" % key
        with zipfile.ZipFile(path) as zf:
            rsa_names = [n for n in zf.namelist()
                         if n.upper().startswith("META-INF/")
                         and n.upper().endswith((".RSA", ".DSA", ".EC"))]
        assert rsa_names, "%s 应有 META-INF 签名块" % key
        with zipfile.ZipFile(path) as zf:
            rsa_bytes = zf.read(rsa_names[0])
        pem = subprocess.run(["openssl", "pkcs7", "-inform", "DER",
                              "-print_certs"], input=rsa_bytes,
                             capture_output=True, check=True).stdout
        der = subprocess.run(["openssl", "x509", "-outform", "DER"],
                             input=pem, capture_output=True,
                             check=True).stdout
        assert apk.signature_sha256 == hashlib.sha256(der).hexdigest()


# --- M7：权限 / 架构 / 详情 --------------------------------------------------
def test_permissions_and_abis(tmp_path):
    perms = ["android.permission.PERM_%02d" % i for i in range(12)]
    apk_path = _write_apk(tmp_path, "full.apk", permissions=perms,
                          abis=["arm64-v8a", "armeabi-v7a"],
                          min_sdk=28, target_sdk=34)
    apk = parse_apk(str(apk_path))
    assert apk.permissions == perms
    assert apk.abis == ["arm64-v8a", "armeabi-v7a"]
    assert apk.min_sdk == 28 and apk.target_sdk == 34
    text = permission_text(apk)
    assert "android.permission.PERM_09" in text
    assert "android.permission.PERM_10" not in text
    assert "等 2 个" in text  # 前 10 + 等 2 个


def test_no_native_libs_text(tmp_path):
    apk_path = _write_apk(tmp_path, "nolib.apk")
    apk = parse_apk(str(apk_path))
    assert apk.abis == []
    assert abi_text(apk) == "无 native 库"
    assert permission_text(apk) == "无"


def test_detail_rows_ten_items(tmp_path):
    # v6 S10：详情从 8 项加到 10 项（新增“文件 SHA-256”“渠道”）。
    apk_path = _write_apk(tmp_path, "d.apk",
                          permissions=["android.permission.INTERNET"],
                          abis=["x86_64"], min_sdk=26, target_sdk=33)
    apk = parse_apk(str(apk_path))
    rows = detail_rows(apk)
    labels = [label for label, _ in rows]
    assert labels == ["包名", "版本", "版本码", "最低/目标 SDK", "大小",
                      "签名 SHA-256", "文件 SHA-256", "渠道", "权限", "架构"]
    values = dict(rows)
    assert values["包名"] == "com.example.test"
    assert values["版本"] == "1.0"
    assert values["版本码"] == "1"
    assert values["最低/目标 SDK"] == "最低 API 26 / 目标 API 33"
    assert values["签名 SHA-256"] == "签名未知"
    assert values["文件 SHA-256"] == hashlib.sha256(
        apk_path.read_bytes()).hexdigest()
    assert values["渠道"] == "未知渠道"
    assert values["权限"] == "android.permission.INTERNET"
    assert values["架构"] == "x86_64"
    text = format_apk_details(apk)
    for label in labels:
        assert label in text


# --- M8：分包检测 ------------------------------------------------------------
def _inner_apk(package="com.example.split", version="2.0", code=7):
    return _make_apk_bytes(package=package, version=version, code=code)


def test_apks_detected_as_split(tmp_path):
    p = tmp_path / "app.apks"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("base.apk", _inner_apk())
        zf.writestr("split_config.arm64_v8a.apk", _inner_apk())
        zf.writestr("split_config.xxhdpi.apk", _inner_apk())
    apk = parse_apk(str(p))
    assert apk.is_split is True
    assert apk.split_kind == "apks"
    assert apk.split_apks == ["base.apk", "split_config.arm64_v8a.apk",
                              "split_config.xxhdpi.apk"]
    # 元数据读内层 base APK
    assert apk.package_name == "com.example.split"
    assert apk.version_name == "2.0"
    assert apk.version_code == 7
    assert apk.parse_status.value in ("OK", "PARTIAL")


def test_xapk_and_apkm_detected_as_split(tmp_path):
    for ext, extra in (("xapk", {"manifest.json": json.dumps(
            {"package_name": "com.example.split"})}),
                       ("apkm", {})):
        p = tmp_path / ("app.%s" % ext)
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("base.apk", _inner_apk())
            zf.writestr("split_config.en.apk", _inner_apk())
            for name, data in extra.items():
                zf.writestr(name, data)
        apk = parse_apk(str(p))
        assert apk.is_split is True, ext
        assert apk.split_kind == ext, ext
        assert apk.package_name == "com.example.split"


def test_plain_apk_not_split(tmp_path):
    apk_path = _write_apk(tmp_path, "plain.apk")
    assert detect_split(str(apk_path)).is_split is False
    assert parse_apk(str(apk_path)).is_split is False


def test_apk_with_two_inner_apks_is_split(tmp_path):
    """扩展名是 .apk，但 zip 内含 2 个 *.apk 条目 -> 仍判分包。"""
    p = tmp_path / "weird.apk"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("AndroidManifest.xml", _manifest_axml())
        zf.writestr("inner1.apk", _inner_apk())
        zf.writestr("inner2.apk", _inner_apk())
    info = detect_split(str(p))
    assert info.is_split is True
    assert info.kind == "zip-splits"


# --- M8：bundletool ----------------------------------------------------------
def _split_apk_info(tmp_path, name="app.apks"):
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("base.apk", _inner_apk())
        zf.writestr("split_config.arm64_v8a.apk", _inner_apk())
    return parse_apk(str(p))


def test_missing_bundletool_no_fake_install(monkeypatch, tmp_path):
    """无 bundletool：任务 FAILED、消息含下载链接、且不 spawn 任何进程。"""
    monkeypatch.setattr("adbinstall.core.install_engine.find_bundletool",
                        lambda **kw: None)

    def _no_popen(*a, **k):
        raise AssertionError("无 bundletool 时绝不能调 subprocess")

    monkeypatch.setattr("subprocess.Popen", _no_popen)
    apk = _split_apk_info(tmp_path)
    task = build_tasks([_dev()], [apk])[0]
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False))
    summary = engine.run([task])
    assert task.status == InstallStatus.FAILED
    assert "bundletool" in task.message
    assert BUNDLETOOL_DOWNLOAD_URL in task.message
    assert "没有执行任何安装" in task.message
    assert task.raw_output == ""
    assert summary.split_failed == 1
    assert summary.success == 0
    assert summary.failed == 1


class _FakePopen:
    """mock 的 bundletool 进程：记录命令，返回成功。"""
    calls = []

    def __init__(self, cmd, **kw):
        type(self).calls.append(list(cmd))
        self.returncode = 0

    def communicate(self, timeout=None):
        return ("[BT] install-apks done\n", "")

    def kill(self):
        pass

    def wait(self):
        return 0


def test_bundletool_jar_command_and_split_success(monkeypatch, tmp_path):
    # 有 bundletool（jar）：调 java -jar install-apks，参数正确；
    # 分包成功计 split_success，不与普通 success 混淆（memo 计数）。
    _FakePopen.calls = []
    monkeypatch.setattr("adbinstall.core.install_engine.find_bundletool",
                        lambda **kw: "/opt/bundletool.jar")
    monkeypatch.setattr("adbinstall.apk.bundletool.subprocess.Popen", _FakePopen)
    apk = _split_apk_info(tmp_path)
    task = build_tasks([_dev()], [apk])[0]
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False))
    summary = engine.run([task])
    assert task.status == InstallStatus.SUCCESS
    assert task.message.startswith("\u3010\u5206\u5305\u3011")
    assert len(_FakePopen.calls) == 1
    assert _FakePopen.calls[0] == [
        "java", "-jar", "/opt/bundletool.jar", "install-apks",
        "--apks=%s" % apk.path, "--device-id=emulator-5554", "--adb=adb"]
    assert summary.split_success == 1
    assert summary.success == 1  # memo：同时计入 success，总量不变
    assert summary.success - summary.split_success == 0  # 普通成功为 0


def test_bundletool_executable_command(monkeypatch, tmp_path):
    # bundletool 是可执行文件时直接调，不经过 java -jar。
    _FakePopen.calls = []
    monkeypatch.setattr("adbinstall.core.install_engine.find_bundletool",
                        lambda **kw: "/usr/local/bin/bundletool")
    monkeypatch.setattr("adbinstall.apk.bundletool.subprocess.Popen", _FakePopen)
    apk = _split_apk_info(tmp_path)
    task = build_tasks([_dev()], [apk])[0]
    engine = InstallEngine("adb", InstallOptions(verify_after_install=False))
    engine.run([task])
    assert _FakePopen.calls[0][:2] == ["/usr/local/bin/bundletool",
                                       "install-apks"]
    assert "java" not in _FakePopen.calls[0]


def test_build_install_apks_command_variants():
    assert build_install_apks_command("/opt/bt.jar", "/x/a.apks", "D1") == [
        "java", "-jar", "/opt/bt.jar", "install-apks",
        "--apks=/x/a.apks", "--device-id=D1"]
    assert build_install_apks_command("/usr/bin/bundletool", "/x/a.apks", "D1",
                                      adb_path="/usr/bin/adb") == [
        "/usr/bin/bundletool", "install-apks",
        "--apks=/x/a.apks", "--device-id=D1", "--adb=/usr/bin/adb"]


def test_find_bundletool_next_to_adb(tmp_path, monkeypatch):
    # adb 旁的 bundletool.jar 能被找到；PATH 上没有也不误报。
    monkeypatch.delenv("BUNDLETOOL_PATH", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    adb_dir = tmp_path / "platform-tools"
    adb_dir.mkdir()
    (adb_dir / "adb").write_text("fake")
    (adb_dir / "bundletool.jar").write_text("fake jar")
    assert find_bundletool(adb_path=str(adb_dir / "adb")) == str(
        adb_dir / "bundletool.jar")
    # 显式路径不存在时回落到自动查找，不会因此找不到
    assert find_bundletool(adb_path=str(adb_dir / "adb"),
                           explicit="/no/such/bt.jar") == str(
        adb_dir / "bundletool.jar")
    # 显式路径存在时优先于自动查找
    other = tmp_path / "bt.jar"
    other.write_text("other jar")
    assert find_bundletool(adb_path=str(adb_dir / "adb"),
                           explicit=str(other)) == str(other)


def test_missing_bundletool_message_has_link():
    msg = missing_bundletool_message("app.apks")
    assert "bundletool" in msg
    assert BUNDLETOOL_DOWNLOAD_URL in msg
    assert "没有执行任何安装" in msg


# --- 缓存往返 -----------------------------------------------------------------
def test_cache_roundtrip_new_fields(tmp_path):
    apk_path = _write_apk(tmp_path, "c.apk",
                          permissions=["android.permission.INTERNET"],
                          abis=["arm64-v8a"])
    apk = parse_apk(str(apk_path))
    cache = ApkCache(cache_file=tmp_path / "cache.json")
    cache.put(apk)
    cache.flush()
    got = ApkCache(cache_file=tmp_path / "cache.json").get(str(apk_path))
    assert got is not None
    assert got.permissions == ["android.permission.INTERNET"]
    assert got.abis == ["arm64-v8a"]
    assert got.signature_sha256 == apk.signature_sha256
    assert got.is_split == apk.is_split
    split = _split_apk_info(tmp_path)
    cache.put(split)
    cache.flush()
    got2 = ApkCache(cache_file=tmp_path / "cache.json").get(split.path)
    assert got2 is not None
    assert got2.is_split is True
    assert got2.split_kind == "apks"
    assert got2.split_apks == split.split_apks


# --- Qt 详情弹窗（offscreen）-------------------------------------------------
def test_qt_details_dialog():
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton
    app = QApplication.instance() or QApplication([])
    from adbinstall.qt_app.dialogs import ApkDetailsDialog
    apk = ApkInfo(path="/tmp/x.apk", file_name="x.apk", file_size=123456,
                  package_name="com.example.test", version_name="1.0",
                  version_code=1, min_sdk=28, target_sdk=34,
                  signature_sha256="a" * 64,
                  permissions=["android.permission.INTERNET"],
                  abis=["arm64-v8a"])
    dlg = ApkDetailsDialog(None, apk)
    labels = [w.text() for w in dlg.findChildren(QLabel)]
    for want in ("包名", "版本", "版本码", "最低/目标 SDK", "大小",
                 "签名 SHA-256", "权限", "架构"):
        assert want in labels, want
    assert "com.example.test" in labels
    assert "a" * 64 in labels
    buttons = {b.text(): b for b in dlg.findChildren(QPushButton)}
    assert "复制包名" in buttons
    assert "复制签名" in buttons
    buttons["复制包名"].click()
    assert QApplication.clipboard().text() == "com.example.test"
    buttons["复制签名"].click()
    assert QApplication.clipboard().text() == "a" * 64


