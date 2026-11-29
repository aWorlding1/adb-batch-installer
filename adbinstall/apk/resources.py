"""resources.arsc 解析：把 @string/@mipmap 等资源引用解成真实值 / 文件路径。

只做解析 Manifest 所需的最小子集：包 -> 类型 chunk -> 入口 -> 值。
任一环节失败只丢引用解析，不影响已拿到的包名/版本。
"""
from __future__ import annotations

import struct

from .axml import StringPool, TYPE_INT_DEC, TYPE_INT_HEX, TYPE_REFERENCE, TYPE_STRING


class ArscError(Exception):
    pass


class Resources:
    """resource_id (int) -> 已解析值（str 路径/文本，或 int 引用）。"""

    def __init__(self, data: bytes):
        self.values: dict[int, object] = {}
        self._parse(data)

    def _parse(self, data: bytes) -> None:
        if len(data) < 12:
            raise ArscError("arsc 太小")
        (ctype, _hs, _size) = struct.unpack_from("<HHI", data, 0)
        if ctype != 0x0002:
            raise ArscError("不是 resources.arsc")
        # 全局字符串池在文件头之后
        off = 12
        (ptype, _phs, psize) = struct.unpack_from("<HHI", data, off)
        if ptype != 0x0001:
            raise ArscError("arsc 缺少全局字符串池")
        pool = StringPool(data, off, psize)
        off += psize
        while off + 8 <= len(data):
            (ctype, _hs, size) = struct.unpack_from("<HHI", data, off)
            if size < 8:
                break
            end = min(off + size, len(data))
            if ctype == 0x0200:  # package
                self._parse_package(data, off, end, pool)
            off = end

    def _parse_package(self, data: bytes, base: int, end: int, pool: StringPool) -> None:
        (pkg_id,) = struct.unpack_from("<I", data, base + 8)
        # 包头：id(4) name(256) typeStrings(4) lastPublicType(4)
        #       keyStrings(4) lastPublicKey(4) typeIdOffset(4)
        type_strings_off, key_strings_off = struct.unpack_from("<II", data, base + 8 + 4 + 256)
        key_pool = None
        if key_strings_off:
            koff = base + key_strings_off
            (ktype, _khs, ksize) = struct.unpack_from("<HHI", data, koff)
            if ktype == 0x0001:
                key_pool = StringPool(data, koff, ksize)
        off = base + 8 + 4 + 256 + 20
        while off + 8 <= end:
            (ctype, _hs, size) = struct.unpack_from("<HHI", data, off)
            if size < 8:
                break
            cend = min(off + size, end)
            if ctype == 0x0201:  # type chunk
                self._parse_type(data, off, cend, pkg_id, pool, key_pool)
            off = cend

    def _parse_type(self, data: bytes, base: int, end: int, pkg_id: int,
                    pool: StringPool, key_pool) -> None:
        # ResTable_type: type(2) headerSize(2) size(4) id(1) res0(1) res1(2)
        #   entryCount(4) entriesStart(4) config(headerSize-20 字节)
        #   条目偏移表位于 base+headerSize，条目数据位于 base+entriesStart+off
        (header_size,) = struct.unpack_from("<H", data, base + 2)
        type_id = data[base + 8]
        entry_count, entries_start = struct.unpack_from("<II", data, base + 12)
        entries_base = base + header_size
        for i in range(entry_count):
            if entries_base + i * 4 + 4 > end:
                break
            (entry_off,) = struct.unpack_from("<I", data, entries_base + i * 4)
            if entry_off == 0xFFFFFFFF:
                continue
            eoff = base + entries_start + entry_off
            if eoff + 16 > end:
                continue
            (_esize, _flags, _key_idx, vsize, _res0, dtype, vdata) = struct.unpack_from(
                "<HHI HBBI", data, eoff)
            resid = ((pkg_id & 0xFF) << 24) | (type_id << 16) | i
            if resid in self.values:
                continue  # 同一资源多配置：保留第一个（默认配置）的值
            if dtype == TYPE_STRING:
                self.values[resid] = pool.get(vdata)
            elif dtype == TYPE_REFERENCE:
                self.values[resid] = vdata
            elif dtype in (TYPE_INT_DEC, TYPE_INT_HEX):
                # P1-12：整数型资源也存下来，调用方按需 str()，不要静默丢弃
                self.values[resid] = vdata
            # 其他类型（浮点/颜色等）Manifest 不需要，跳过

    def resolve(self, ref: int, depth: int = 0):
        """解引用：int 资源 id -> str 值；链式引用最多跟 3 层。"""
        if not isinstance(ref, int) or depth > 3:
            return None
        v = self.values.get(ref)
        if isinstance(v, int):
            return self.resolve(v, depth + 1)
        return v


def load_resources(data: bytes):
    try:
        return Resources(data)
    except Exception:
        return None
