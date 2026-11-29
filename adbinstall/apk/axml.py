"""AXML（二进制 AndroidManifest.xml）解析器。

纯标准库。处理 UTF-8 / UTF-16 两种字符串池；未知 chunk 按长度跳过；
属性按 android 命名空间匹配，不按位置硬编码。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

# chunk 类型
CHUNK_STRING_POOL = 0x0001
CHUNK_RESOURCE_MAP = 0x0180
CHUNK_START_NAMESPACE = 0x0100
CHUNK_END_NAMESPACE = 0x0101
CHUNK_START_ELEMENT = 0x0102
CHUNK_END_ELEMENT = 0x0103
CHUNK_CDATA = 0x0104

UTF8_FLAG = 0x100

# Res_value 数据类型
TYPE_NULL = 0x00
TYPE_REFERENCE = 0x01
TYPE_STRING = 0x03
TYPE_FLOAT = 0x04
TYPE_DIMENSION = 0x05
TYPE_FRACTION = 0x06
TYPE_INT_DEC = 0x10
TYPE_INT_HEX = 0x11
TYPE_INT_BOOLEAN = 0x12
TYPE_INT_COLOR_ARGB8 = 0x1C

ANDROID_NS = "http://schemas.android.com/apk/res/android"


class AxmlError(Exception):
    pass


@dataclass
class AxmlAttribute:
    ns: str | None
    name: str
    raw_value: str | None
    value: object  # 已解码：str / int / bool / float / 资源引用 int


@dataclass
class AxmlElement:
    name: str
    attrs: list[AxmlAttribute] = field(default_factory=list)

    def get(self, name: str, ns: str | None = None):
        for a in self.attrs:
            if a.name == name and (ns is None or a.ns == ns):
                return a.value
        return None

    def get_raw(self, name: str, ns: str | None = None):
        for a in self.attrs:
            if a.name == name and (ns is None or a.ns == ns):
                return a.raw_value
        return None


class StringPool:
    def __init__(self, data: bytes, base: int, chunk_size: int):
        self.strings: list[str] = []
        self._parse(data, base, chunk_size)

    def _read_length_utf16(self, data: bytes, off: int) -> tuple[int, int]:
        (first,) = struct.unpack_from("<H", data, off)
        if first & 0x8000:
            (second,) = struct.unpack_from("<H", data, off + 2)
            return ((first & 0x7FFF) << 16) | second, off + 4
        return first, off + 2

    def _read_length_utf8(self, data: bytes, off: int) -> tuple[int, int]:
        b0 = data[off]
        if b0 & 0x80:
            b1 = data[off + 1]
            return ((b0 & 0x7F) << 8) | b1, off + 2
        return b0, off + 1

    def _parse(self, data: bytes, base: int, chunk_size: int) -> None:
        (count, _style, flags, strings_start, _styles_start) = struct.unpack_from(
            "<IIIII", data, base + 8)
        utf8 = bool(flags & UTF8_FLAG)
        offsets = struct.unpack_from(f"<{count}I", data, base + 28)
        str_base = base + strings_start
        for off in offsets:
            pos = str_base + off
            try:
                if utf8:
                    _u16len, pos = self._read_length_utf8(data, pos)
                    length, pos = self._read_length_utf8(data, pos)
                    raw = data[pos:pos + length]
                    self.strings.append(raw.decode("utf-8", errors="replace"))
                else:
                    length, pos = self._read_length_utf16(data, pos)
                    raw = data[pos:pos + length * 2]
                    self.strings.append(raw.decode("utf-16-le", errors="replace"))
            except Exception:  # noqa: BLE001 - 单个字符串坏了不毁整个池
                self.strings.append("")

    def get(self, index: int) -> str:
        if 0 <= index < len(self.strings):
            return self.strings[index]
        return ""


class AxmlParser:
    """解析 AXML，返回 start-element 列表（按文档顺序）。"""

    def __init__(self, data: bytes):
        if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != 0x0003:
            raise AxmlError("不是有效的 AXML 文件（魔数不符）")
        self.data = data
        self.strings = StringPool(data, 8, len(data)) if self._chunk_at(8)[0] == CHUNK_STRING_POOL else None
        self.resource_ids: list[int] = []
        self.elements: list[AxmlElement] = []

    def _chunk_at(self, off: int):
        if off + 8 > len(self.data):
            raise AxmlError("chunk 越界")
        ctype, _hs, size = struct.unpack_from("<HHI", self.data, off)
        return ctype, size

    def parse(self) -> list[AxmlElement]:
        data = self.data
        off = 8
        # 字符串池
        ctype, size = self._chunk_at(off)
        if ctype != CHUNK_STRING_POOL:
            raise AxmlError("AXML 缺少字符串池")
        self.strings = StringPool(data, off, size)
        off += size
        while off + 8 <= len(data):
            ctype, size = self._chunk_at(off)
            if size < 8:
                break
            end = min(off + size, len(data))
            if ctype == CHUNK_RESOURCE_MAP:
                count = (size - 8) // 4
                self.resource_ids = list(struct.unpack_from(f"<{count}I", data, off + 8))
            elif ctype == CHUNK_START_ELEMENT:
                self.elements.append(self._parse_start_element(off))
            # START/END_NAMESPACE、END_ELEMENT、CDATA、未知 chunk：一律跳过
            off = end
        return self.elements

    def _s(self, index: int) -> str:
        if index == -1 or index is None:
            return ""
        return self.strings.get(index) if self.strings else ""

    def _parse_start_element(self, off: int) -> AxmlElement:
        data = self.data
        (_line, _comment) = struct.unpack_from("<II", data, off + 8)
        (ns_idx, name_idx, _attr_start, attr_size, attr_count,
         _id_idx, _class_idx, _style_idx) = struct.unpack_from("<iiHHHHHH", data, off + 16)
        name = self._s(name_idx)
        ns = self._s(ns_idx) if ns_idx >= 0 else ""
        el = AxmlElement(name=name)
        # START_ELEMENT 固定字段共 36 字节：chunk 头 8 + line/comment/ns/name(16)
        #   + attrStart/attrSize/attrCount/idIndex/classIndex/styleIndex(12)
        attr_base = off + 36
        for i in range(attr_count):
            aoff = attr_base + i * (attr_size or 20)
            if aoff + 20 > len(data):
                break
            (a_ns, a_name, a_raw, _vsize, _res0, dtype, vdata) = struct.unpack_from(
                "<iiiHBBI", data, aoff)
            a_ns_s = self._s(a_ns) if a_ns >= 0 else None
            a_name_s = self._s(a_name)
            raw = self._s(a_raw) if a_raw >= 0 else None
            value = self._decode_value(dtype, vdata, raw)
            el.attrs.append(AxmlAttribute(ns=a_ns_s, name=a_name_s,
                                          raw_value=raw, value=value))
        return el

    def _decode_value(self, dtype: int, vdata: int, raw: str | None):
        if dtype == TYPE_STRING:
            return self._s(vdata)
        if dtype == TYPE_REFERENCE:
            return vdata  # 资源 id（int），由 resources.py 解引用
        if dtype == TYPE_INT_BOOLEAN:
            return bool(vdata)
        if dtype == TYPE_INT_DEC:
            return vdata if vdata < 0x80000000 else vdata - 0x100000000
        if dtype == TYPE_INT_HEX:
            return vdata
        if dtype == TYPE_FLOAT:
            return struct.unpack("<f", struct.pack("<I", vdata))[0]
        if dtype == TYPE_NULL:
            return raw
        return raw if raw is not None else vdata


def parse_axml(data: bytes) -> list[AxmlElement]:
    return AxmlParser(data).parse()
