"""Structured input formats: JSON Lines, JSON array, and XML.

Each reader yields ``(record, line_number, quarantine)`` tuples where
``record`` is a list of strings aligned to the first record's keys, and
``quarantine`` is either None or a ``(code, detail, original)`` tuple for
a row that cannot be aligned honestly (malformed JSON, extra keys).
The first yielded record is the header.
"""

from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET


def detect_format(sample: bytes, input_name: str,
                  declared: str | None) -> str:
    if declared:
        return declared
    lowered = input_name.lower()
    if lowered.endswith((".jsonl", ".ndjson")):
        return "jsonl"
    if lowered.endswith(".json"):
        return "json"
    if lowered.endswith(".xml"):
        return "xml"
    stripped = sample.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(b"{"):
        return "jsonl"
    if stripped.startswith(b"["):
        return "json"
    if stripped.startswith(b"<"):
        return "xml"
    return "delimited"


def _flatten(obj: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in obj.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, prefix=f"{name}."))
        elif isinstance(value, list):
            flat[name] = json.dumps(value, ensure_ascii=False)
        elif value is None:
            flat[name] = ""
        elif isinstance(value, bool):
            flat[name] = "true" if value else "false"
        else:
            flat[name] = str(value)
    return flat


class _Aligner:
    """Align dict records to the first record's keys, or quarantine."""

    def __init__(self, header=None):
        self.header = list(header) if header else None

    def feed(self, obj, line_number, original):
        if not isinstance(obj, dict):
            return (None, line_number,
                    ("NOT_AN_OBJECT",
                     "record is not a JSON/XML object with named fields",
                     original))
        flat = _flatten(obj)
        if self.header is None:
            self.header = list(flat.keys())
            return (self.header, line_number, "HEADER")
        extra = [key for key in flat if key not in self.header]
        if extra:
            return (None, line_number,
                    ("EXTRA_FIELDS",
                     f"record carries fields {extra} that the first "
                     "record did not declare; schema drift is "
                     "quarantined, never silently dropped",
                     original))
        return ([flat.get(key, "") for key in self.header],
                line_number, None)


def jsonl_records(text_stream, schema="first"):
    if schema == "union":
        buffered = []
        header = []
        for line_number, line in enumerate(text_stream, start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                buffered.append((None, line_number,
                                 ("MALFORMED_JSON",
                                  f"line does not parse: {exc}",
                                  line.strip()[:200])))
                continue
            buffered.append((obj, line_number, None))
            if isinstance(obj, dict):
                for key in _flatten(obj):
                    if key not in header:
                        header.append(key)
        aligner = _Aligner(header=header)
        yield (header, 1, "HEADER")
        for obj, line_number, quarantine in buffered:
            if quarantine is not None:
                yield (None, line_number, quarantine)
            else:
                yield aligner.feed(obj, line_number,
                                   json.dumps(obj)[:200])
        return
    aligner = _Aligner()
    for line_number, line in enumerate(text_stream, start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            yield (None, line_number,
                   ("MALFORMED_JSON", f"line does not parse: {exc}",
                    line.strip()[:200]))
            continue
        result = aligner.feed(obj, line_number, line.strip()[:200])
        yield result
        if result[2] == "HEADER":
            # The header record itself is also the first data row.
            yield aligner.feed(obj, line_number, line.strip()[:200])


def _stream_json_array(binary_stream, encoding):
    """Yield objects from a top-level JSON array without loading it."""
    decoder = json.JSONDecoder()
    buffer = ""
    position = 0
    started = False
    finished = False
    while not finished:
        chunk = binary_stream.read(65536)
        if chunk:
            buffer += chunk.decode(encoding, errors="replace")
        while True:
            while position < len(buffer) and \
                    buffer[position] in " \t\r\n,":
                position += 1
            if position >= len(buffer):
                break
            char = buffer[position]
            if not started:
                if char != "[":
                    raise ValueError(
                        "JSON document is not an array of objects")
                started = True
                position += 1
                continue
            if char == "]":
                finished = True
                position += 1
                break
            try:
                obj, end = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                if not chunk:
                    raise
                break  # need more data
            position = end
            yield obj
        if not chunk:
            if not started:
                raise ValueError("empty JSON document")
            if not finished:
                raise ValueError("JSON array is truncated")
            break
        if position > 1_000_000:
            buffer = buffer[position:]
            position = 0


def json_array_records(binary_stream, encoding, schema="first"):
    aligner = _Aligner()
    index = 0
    try:
        objects = _stream_json_array(binary_stream, encoding)
        if schema == "union":
            buffered = list(objects)
            header = []
            for obj in buffered:
                if isinstance(obj, dict):
                    for key in _flatten(obj):
                        if key not in header:
                            header.append(key)
            aligner = _Aligner(header=header)
            yield (header, 1, "HEADER")
            objects = iter(buffered)
        for obj in objects:
            index += 1
            result = aligner.feed(obj, index, json.dumps(obj)[:200])
            yield result
            if result[2] == "HEADER":
                yield aligner.feed(obj, index, json.dumps(obj)[:200])
    except (ValueError, json.JSONDecodeError) as exc:
        yield (None, max(index, 1),
               ("MALFORMED_JSON", f"document does not parse: {exc}",
                ""))


def xml_records(binary_stream):
    aligner = _Aligner()
    context = ET.iterparse(binary_stream, events=("start", "end"))
    depth = 0
    row_number = 0
    for event, element in context:
        if event == "start":
            depth += 1
            continue
        if depth == 2:  # a direct child of the root is one record
            row_number += 1
            obj = dict(element.attrib)
            for child in element:
                obj[child.tag] = (child.text or "").strip()
            if element.text and element.text.strip() and not obj:
                obj["value"] = element.text.strip()
            result = aligner.feed(obj, row_number,
                                  ET.tostring(element,
                                              encoding="unicode")[:200])
            yield result
            if result[2] == "HEADER":
                yield aligner.feed(obj, row_number,
                                   ET.tostring(element,
                                               encoding="unicode")[:200])
            element.clear()
        depth -= 1
