"""APK 签名指纹：解析 META-INF/*.RSA|*.DSA|*.EC（PKCS#7 SignedData）里的证书，
取证书 DER 的 SHA-256。纯标准库，不用 apksigner / openssl。

- 只覆盖 v1（jar）签名：证书在 META-INF 里。仅 v2/v3 签名的包没有
  META-INF 证书，返回 None，调用方显示“签名未知”，绝不拦安装。
- 多签名者时返回全部指纹，调用方取第一个展示。
"""
from __future__ import annotations

import hashlib
import zipfile

from ..logging_setup import get_logger

log = get_logger(__name__)

_SIGNATURE_SUFFIXES = (".RSA", ".DSA", ".EC")

# PKCS#7 SignedData 的 contentType
_OID_SIGNED_DATA = bytes([0x06, 0x09, 0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D,
                          0x01, 0x07, 0x02])


def _read_tlv(data: bytes, off: int):
    """读一个 DER TLV。返回 (tag, content_off, content_len, total_len)，
    越界/非法时返回 None。"""
    if off + 2 > len(data):
        return None
    tag = data[off]
    # 多字节 tag（证书里用不到，但别在这里炸）
    if tag & 0x1F == 0x1F:
        return None
    lb = data[off + 1]
    pos = off + 2
    if lb & 0x80:
        n = lb & 0x7F
        if n == 0 or n > 4 or pos + n > len(data):
            return None
        length = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    else:
        length = lb
    if pos + length > len(data):
        return None
    return tag, pos, length, (pos + length) - off


def _iter_tlv(data: bytes, off: int, end: int):
    """顺序读出 [off, end) 内的全部顶层 TLV，
    每项 (tag, content_off, content_len, total_len)。"""
    while off < end:
        item = _read_tlv(data, off)
        if item is None:
            break
        yield item
        off += item[3]


def _looks_like_cert(raw: bytes) -> bool:
    """粗判：SEQUENCE { tbsCertificate SEQUENCE, ... }，至少 3 个子项。"""
    item = _read_tlv(raw, 0)
    if item is None or item[0] != 0x30 or item[3] != len(raw):
        return False
    children = list(_iter_tlv(raw, item[1], item[1] + item[2]))
    return len(children) >= 3 and children[0][0] == 0x30


def _certs_from_pkcs7(data: bytes) -> list[bytes]:
    """从 PKCS#7 SignedData 里取出全部证书 DER。结构不对返回 []。"""
    top = _read_tlv(data, 0)
    if top is None or top[0] != 0x30:
        return []
    content_end = top[1] + top[2]
    children = list(_iter_tlv(data, top[1], content_end))
    if len(children) < 2 or children[0][0] != 0x06:
        return []
    oid_off, oid_len = children[0][1], children[0][2]
    if data[oid_off - 2:oid_off + oid_len] != _OID_SIGNED_DATA:
        return []
    # [0] EXPLICIT，里面是 SignedData SEQUENCE
    explicit = children[1]
    if explicit[0] != 0xA0:
        return []
    signed = list(_iter_tlv(data, explicit[1], explicit[1] + explicit[2]))
    if not signed or signed[0][0] != 0x30:
        return []
    # SignedData 内：version、digestAlgorithms SET、contentInfo，
    # 之后可选的 [0] IMPLICIT 是证书集合（0xA0 内直接拼证书 SEQUENCE）
    for tag, coff, clen, _total in _iter_tlv(
            data, signed[0][1], signed[0][1] + signed[0][2]):
        if tag != 0xA0:
            continue
        certs = []
        for ctag, ccoff, clen2, ctotal in _iter_tlv(data, coff, coff + clen):
            if ctag == 0x30:
                raw = data[ccoff - (ctotal - clen2):ccoff + clen2]
                if _looks_like_cert(raw):
                    certs.append(raw)
        if certs:
            return certs
    return []


def extract_signature_sha256(data: bytes) -> list[str]:
    """一个签名块文件（.RSA/.DSA/.EC 内容）-> 证书 SHA-256 指纹列表。
    解析失败返回 []。"""
    try:
        certs = _certs_from_pkcs7(data)
        if not certs and _looks_like_cert(data):
            certs = [data]  # 兜底：文件本身就是一张裸 X.509 证书
        return [hashlib.sha256(c).hexdigest() for c in certs]
    except Exception as exc:  # noqa: BLE001 - 签名解析失败不影响安装
        log.debug("签名解析失败：%s", exc)
        return []


def signature_sha256_from_zip(zf: zipfile.ZipFile) -> str | None:
    """从已打开的 APK zip 取第一个签名证书的 SHA-256；没有/解析失败返回 None。"""
    try:
        names = zf.namelist()
    except Exception:  # noqa: BLE001
        return None
    for name in names:
        upper = name.upper()
        if not upper.startswith("META-INF/"):
            continue
        if not upper.endswith(_SIGNATURE_SUFFIXES):
            continue
        try:
            fps = extract_signature_sha256(zf.read(name))
        except Exception as exc:  # noqa: BLE001
            log.debug("读签名块 %s 失败：%s", name, exc)
            continue
        if fps:
            return fps[0]
    return None
