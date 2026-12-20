"""Minimal Apache Parquet writer, standard library only.

Flat schema, optional fields, PLAIN encoding, RLE definition levels,
no compression, one row group.  Verified by reading the output back
with pyarrow in tests/battle_parquet.py; pyarrow is a test tool, not
a runtime dependency.
"""

from __future__ import annotations

import struct

# Thrift compact protocol types
_CT_STOP = 0
_CT_TRUE = 1
_CT_FALSE = 2
_CT_BYTE = 3
_CT_I16 = 4
_CT_I32 = 5
_CT_I64 = 6
_CT_DOUBLE = 7
_CT_BINARY = 8
_CT_LIST = 9
_CT_STRUCT = 12

# Parquet enums
_TYPE_BOOLEAN = 0
_TYPE_INT64 = 2
_TYPE_DOUBLE = 5
_TYPE_BYTE_ARRAY = 6
_CONVERTED_UTF8 = 0
_ENCODING_PLAIN = 0
_ENCODING_RLE = 3
_CODEC_UNCOMPRESSED = 0
_PAGE_DATA = 0
_REPETITION_OPTIONAL = 1


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _zigzag(value: int) -> int:
    return (value << 1) ^ (value >> 63)


class _Struct:
    """Thrift compact struct writer with field-id delta encoding."""

    def __init__(self):
        self.body = bytearray()
        self.last_id = 0

    def _header(self, field_id, compact_type):
        delta = field_id - self.last_id
        if 0 < delta <= 15:
            self.body.append((delta << 4) | compact_type)
        else:
            self.body.append(compact_type)
            self.body += struct.pack(">h", field_id)
        self.last_id = field_id

    def i32(self, field_id, value):
        self._header(field_id, _CT_I32)
        self.body += _varint(_zigzag(value))
        return self

    def i64(self, field_id, value):
        self._header(field_id, _CT_I64)
        self.body += _varint(_zigzag(value))
        return self

    def string(self, field_id, value):
        raw = value.encode("utf-8")
        self._header(field_id, _CT_BINARY)
        self.body += _varint(len(raw)) + raw
        return self

    def struct(self, field_id, child: bytes):
        self._header(field_id, _CT_STRUCT)
        self.body += child
        return self

    def list_header(self, field_id, element_type, count):
        self._header(field_id, _CT_LIST)
        if count < 15:
            self.body.append((count << 4) | element_type)
        else:
            self.body.append(0xF0 | element_type)
            self.body += _varint(count)
        return self

    def bytes(self):
        return bytes(self.body) + b"\x00"


def _column_type(values):
    kinds = {type(value) for value in values if value is not None}
    if kinds <= {bool}:
        return _TYPE_BOOLEAN
    if kinds <= {int} and bool not in kinds:
        return _TYPE_INT64
    if kinds <= {int, float} and bool not in kinds:
        return _TYPE_DOUBLE
    return _TYPE_BYTE_ARRAY


def _plain_values(values, column_type):
    out = bytearray()
    present = [value for value in values if value is not None]
    if column_type == _TYPE_BOOLEAN:
        for index in range(0, len(present), 8):
            byte = 0
            for bit, value in enumerate(present[index:index + 8]):
                if value:
                    byte |= 1 << bit
            out.append(byte)
    elif column_type == _TYPE_INT64:
        for value in present:
            out += struct.pack("<q", int(value))
    elif column_type == _TYPE_DOUBLE:
        for value in present:
            out += struct.pack("<d", float(value))
    else:
        for value in present:
            raw = str(value).encode("utf-8")
            out += struct.pack("<i", len(raw)) + raw
    return bytes(out)


def _definition_levels(values):
    """RLE-encoded definition levels, bit width 1, length-prefixed."""
    runs = []
    for value in values:
        level = 0 if value is None else 1
        if runs and runs[-1][0] == level:
            runs[-1][1] += 1
        else:
            runs.append([level, 1])
    encoded = bytearray()
    for level, count in runs:
        encoded += _varint(count << 1)  # RLE run header
        encoded.append(level)
    return struct.pack("<i", len(encoded)) + bytes(encoded)


def _page(values, column_type):
    body = _definition_levels(values) \
        + _plain_values(values, column_type)
    data_header = _Struct() \
        .i32(1, len(values)) \
        .i32(2, _ENCODING_PLAIN) \
        .i32(3, _ENCODING_RLE) \
        .i32(4, _ENCODING_RLE) \
        .bytes()
    header = _Struct() \
        .i32(1, _PAGE_DATA) \
        .i32(2, len(body)) \
        .i32(3, len(body)) \
        .struct(5, data_header) \
        .bytes()
    return header + body


def write_parquet(rows: list, path: str) -> None:
    columns = list(rows[0].keys()) if rows else ["timestamp"]
    column_values = {name: [row.get(name) for row in rows]
                     for name in columns}
    column_types = {name: _column_type(column_values[name])
                    for name in columns}

    out = bytearray(b"PAR1")
    chunks = []
    total_size = 0
    for name in columns:
        page = _page(column_values[name], column_types[name])
        offset = len(out)
        out += page
        total_size += len(page)
        meta = _Struct() \
            .i32(1, column_types[name])
        meta.list_header(2, _CT_I32, 2)
        meta.body += _varint(_zigzag(_ENCODING_PLAIN))
        meta.body += _varint(_zigzag(_ENCODING_RLE))
        meta.list_header(3, _CT_BINARY, 1)
        raw = name.encode("utf-8")
        meta.body += _varint(len(raw)) + raw
        meta.i32(4, _CODEC_UNCOMPRESSED) \
            .i64(5, len(rows)) \
            .i64(6, len(page)) \
            .i64(7, len(page)) \
            .i64(9, offset)
        chunk = _Struct().i64(2, offset) \
            .struct(3, meta.bytes()).bytes()
        chunks.append(chunk)

    schema_elements = []
    root = _Struct().i32(3, 0).string(4, "schema") \
        .i32(5, len(columns)).bytes()
    schema_elements.append(root)
    for name in columns:
        element = _Struct().i32(1, column_types[name]) \
            .i32(3, _REPETITION_OPTIONAL) \
            .string(4, name)
        if column_types[name] == _TYPE_BYTE_ARRAY:
            element.i32(6, _CONVERTED_UTF8)
        schema_elements.append(element.bytes())

    row_group = _Struct()
    row_group.list_header(1, _CT_STRUCT, len(chunks))
    for chunk in chunks:
        row_group.body += chunk
    row_group.i64(2, total_size).i64(3, len(rows))

    metadata = _Struct().i32(1, 1)
    metadata.list_header(2, _CT_STRUCT, len(schema_elements))
    for element in schema_elements:
        metadata.body += element
    metadata.i64(3, len(rows))
    metadata.list_header(4, _CT_STRUCT, 1)
    metadata.body += row_group.bytes()
    metadata.string(7, "telemetry-autopsy")
    footer = metadata.bytes()

    out += footer
    out += struct.pack("<i", len(footer))
    out += b"PAR1"
    with open(path, "wb") as handle:
        handle.write(bytes(out))
