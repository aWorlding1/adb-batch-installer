"""APK 解析：分层降级。

Tier 1：zipfile + AXML + resources.arsc（纯标准库，主路径）
Tier 2：aapt / aapt2 dump badging（若存在）
Tier 3：文件名 + 大小，parse_status=FAILED（仍可安装）
"""
from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from io import BytesIO
from pathlib import Path

from ..errors import ApkParseError
from ..logging_setup import get_logger
from ..models import ApkInfo, ParseStatus
from .axml import ANDROID_NS, AxmlError, parse_axml
from .resources import load_resources
from .signature import signature_sha256_from_zip
from .splits import detect_split, read_base_apk_bytes

log = get_logger(__name__)


ICON_MAX_BYTES = 512 * 1024  # P1-12：图标超过 512KB 不读进内存

# v6 S10：渠道推断——只认文件名的明确渠道标记（不区分大小写），
# 认不出写 "未知渠道"，绝不猜。顺序按特异性排（先长后短，避免
# "应用宝" 这类短词误伤；"360" 只匹配带分隔符的写法如 "_360_"、
# "360手机助手"，避免版本号里的 360 误命中）。
_CHANNEL_TOKENS: list[tuple[str, tuple[str, ...]]] = [
    ("官网", ("官网", "official")),
    ("应用宝", ("应用宝", "yyb", "yingyongbao")),
    ("华为应用市场", ("华为", "huawei", "appgallery")),
    ("小米应用商店", ("小米", "xiaomi", "miui")),
    ("OPPO 应用商店", ("oppo",)),
    ("vivo 应用商店", ("vivo",)),
    ("三星应用商店", ("三星", "samsung", "galaxy store")),
    ("Google Play", ("google play", "playstore", "play store")),
    ("豌豆荚", ("豌豆荚", "wandoujia")),
    ("360 手机助手", ("360手机助手", "360助手")),
    ("百度手机助手", ("百度", "baidu")),
    ("酷安", ("酷安", "coolapk")),
    ("APKPure", ("apkpure",)),
    ("APKMirror", ("apkmirror",)),
]


def infer_channel(file_name: str, signature_sha256: str | None = None) -> str:
    """v6 S10：从文件名推断 APK 渠道。

    只认上表里的明确标记；文件名里没有任何标记时返回 "未知渠道"。
    signature_sha256 目前不用（签名无法反推渠道），留参数位供以后扩展。
    """
    name = (file_name or "").lower()
    for channel, tokens in _CHANNEL_TOKENS:
        for token in tokens:
            if token in name:
                return channel
    return "未知渠道"


def _file_sha256(path: Path) -> str | None:
    """v6 S10：流式算文件 SHA-256（1MB 分块，大文件不占内存）。失败返 None。"""
    import hashlib
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _coerce_int(value) -> int | None:
    """P1-12：versionCode/minSdk/targetSdk 接受字符串型数字（如 "33"）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.lstrip("+-").isdigit():
            try:
                return int(s)
            except ValueError:
                return None
    return None


def _resolve_label(value, resources):
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, int) and resources is not None:
        v = resources.resolve(value)
        # P1-12：资源解析到非字符串（如整数）时做 str()，不要静默丢弃
        return str(v) if v is not None else None
    if value is not None:
        return str(value)
    return None


def _resolve_icon_path(value, resources):
    if isinstance(value, str):
        return value or None
    if isinstance(value, int) and resources is not None:
        v = resources.resolve(value)
        return str(v) if v is not None else None
    if value is not None:
        return str(value)
    return None


def _parse_tier1(apk: ApkInfo, zf: zipfile.ZipFile) -> None:
    try:
        manifest_bytes = zf.read("AndroidManifest.xml")
    except KeyError as exc:
        raise ApkParseError("APK 内没有 AndroidManifest.xml") from exc
    elements = parse_axml(manifest_bytes)
    manifest = next((e for e in elements if e.name == "manifest"), None)
    if manifest is None:
        raise ApkParseError("Manifest 中没有 <manifest> 元素")
    apk.package_name = manifest.get("package") or None
    apk.version_name = manifest.get("versionName", ANDROID_NS)
    vc = manifest.get("versionCode", ANDROID_NS)
    if vc is None:
        vc = manifest.get("versionCodeMajor", ANDROID_NS)
    apk.version_code = _coerce_int(vc)
    uses_sdk = next((e for e in elements if e.name == "uses-sdk"), None)
    # P1-12：uses-sdk 缺失时兜底 application 上的同名属性（个别厂商包这样写）
    sdk_sources = [uses_sdk] if uses_sdk is not None else []
    app_el = next((e for e in elements if e.name == "application"), None)
    if app_el is not None:
        sdk_sources.append(app_el)
    for src in sdk_sources:
        for key, attr in (("minSdkVersion", "min_sdk"), ("targetSdkVersion", "target_sdk")):
            if getattr(apk, attr) is not None:
                continue
            v = src.get(key, ANDROID_NS)
            coerced = _coerce_int(v)
            if coerced is not None:
                setattr(apk, attr, coerced)
    # M7：权限列表（uses-permission / uses-permission-sdk-23 / -sdk-m，
    # 去重保序；详情只展示前 10）
    perms: list[str] = []
    for e in elements:
        if e.name in ("uses-permission", "uses-permission-sdk-23",
                      "uses-permission-sdk-m"):
            name = e.get("name", ANDROID_NS)
            if isinstance(name, str) and name and name not in perms:
                perms.append(name)
    apk.permissions = perms
    # M7：架构（lib/<abi>/ 目录推断；无 native 库为空列表）
    abis: list[str] = []
    try:
        for name in zf.namelist():
            if name.startswith("lib/"):
                parts = name.split("/")
                if len(parts) >= 3 and parts[1] and parts[1] not in abis:
                    abis.append(parts[1])
    except Exception:  # noqa: BLE001 - 目录读失败不影响已解析字段
        pass
    apk.abis = abis
    # M7：签名 SHA-256（META-INF 证书；失败为 None，详情写“签名未知”）
    apk.signature_sha256 = signature_sha256_from_zip(zf)
    resources = None
    try:
        resources = load_resources(zf.read("resources.arsc"))
    except KeyError:
        resources = None
    app = next((e for e in elements if e.name == "application"), None)
    if app is not None:
        apk.app_name = _resolve_label(app.get("label", ANDROID_NS), resources)
        icon_path = _resolve_icon_path(app.get("icon", ANDROID_NS), resources)
        if icon_path:
            try:
                # P1-12：图标加大小上限，超大图标不读进内存
                if zf.getinfo(icon_path).file_size <= ICON_MAX_BYTES:
                    apk.icon_bytes = zf.read(icon_path)
                else:
                    log.debug("图标 %s 超过 %d 字节，跳过", icon_path, ICON_MAX_BYTES)
                    apk.icon_bytes = None
            except KeyError:
                apk.icon_bytes = None
    if apk.package_name:
        apk.parse_status = (ParseStatus.OK if apk.version_name is not None
                            else ParseStatus.PARTIAL)
    else:
        raise ApkParseError("Manifest 中没有 package 属性")


def _parse_tier2_aapt(apk: ApkInfo) -> bool:
    aapt = shutil.which("aapt2") or shutil.which("aapt")
    if not aapt:
        return False
    try:
        res = subprocess.run([aapt, "dump", "badging", apk.path],
                             capture_output=True, timeout=15)
        out = res.stdout.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        log.debug("aapt 兜底失败：%s", exc)
        return False
    m = re.search(r"package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'",
                  out)
    if not m:
        return False
    apk.package_name = m.group(1)
    apk.version_code = int(m.group(2))
    apk.version_name = m.group(3) or None
    lab = re.search(r"application-label:'([^']*)'", out)
    if lab:
        apk.app_name = lab.group(1)
    sdk = re.search(r"sdkVersion:'(\d+)'", out)
    if sdk:
        apk.min_sdk = int(sdk.group(1))
    tsdk = re.search(r"targetSdkVersion:'(\d+)'", out)
    if tsdk:
        apk.target_sdk = int(tsdk.group(1))
    apk.parse_status = ParseStatus.OK
    return True


def parse_apk(path: str | Path) -> ApkInfo:
    p = Path(path)
    apk = ApkInfo(path=str(p), file_name=p.name,
                  file_size=p.stat().st_size if p.exists() else 0)
    if not p.is_file():
        apk.parse_status = ParseStatus.FAILED
        apk.parse_error = "文件不存在"
        return apk
    # v6 S10：文件 SHA-256 与渠道推断——与解析结果无关，任何返回路径都带上
    # （传错文件时能对上号；渠道只从文件名认，认不出写 "未知渠道"）。
    apk.sha256 = _file_sha256(p)
    apk.channel = infer_channel(p.name)
    # M8：先检测分包。分包的元数据读内层 base APK；外层没有 Manifest。
    split = detect_split(p)
    if split.is_split:
        apk.is_split = True
        apk.split_kind = split.kind
        apk.split_apks = split.split_apks
        if split.corrupt:
            # v5 P2-25：损坏的分包容器不走普通解析失败，直接说明容器损坏。
            apk.parse_error = split.reason
            apk.parse_status = ParseStatus.FAILED
            return apk
        base_bytes = read_base_apk_bytes(p, split)
        if base_bytes is not None:
            try:
                with zipfile.ZipFile(BytesIO(base_bytes)) as inner_zf:
                    _parse_tier1(apk, inner_zf)
            except (AxmlError, ApkParseError, zipfile.BadZipFile, OSError) as exc:
                apk.parse_error = f"分包内层 APK 解析失败：{exc}"
                log.debug("分包 %s 内层解析失败：%s", p.name, exc)
        if apk.package_name:
            apk.parse_status = (ParseStatus.OK if apk.version_name is not None
                                else ParseStatus.PARTIAL)
        else:
            if not apk.parse_error:
                apk.parse_error = f"分包（{split.reason}），内层 APK 无包名"
            apk.parse_status = ParseStatus.PARTIAL
        return apk
    # Tier 1
    try:
        with zipfile.ZipFile(p) as zf:
            _parse_tier1(apk, zf)
        if apk.parse_status in (ParseStatus.OK, ParseStatus.PARTIAL):
            return apk
    except (AxmlError, ApkParseError, zipfile.BadZipFile, OSError) as exc:
        apk.parse_error = str(exc)
        log.debug("APK Tier1 解析失败 %s：%s", p.name, exc)
    # Tier 2
    try:
        if _parse_tier2_aapt(apk):
            return apk
    except Exception as exc:  # noqa: BLE001
        log.debug("APK Tier2 失败：%s", exc)
    # Tier 3
    apk.parse_status = ParseStatus.FAILED
    if not apk.parse_error:
        apk.parse_error = "无法解析 APK 信息（仍可安装）"
    return apk
