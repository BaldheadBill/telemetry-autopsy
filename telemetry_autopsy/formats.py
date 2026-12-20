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

    def __init__(self):
        self.header = None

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


def jsonl_records(text_stream):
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


def json_array_records(binary_stream, encoding):
    text = binary_stream.read().decode(encoding, errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        yield (None, 1, ("MALFORMED_JSON",
                         f"document does not parse: {exc}", text[:200]))
        return
    if not isinstance(data, list):
        yield (None, 1, ("NOT_AN_ARRAY",
                         "JSON document is not an array of objects",
                         text[:200]))
        return
    aligner = _Aligner()
    for index, obj in enumerate(data, start=1):
        result = aligner.feed(obj, index, json.dumps(obj)[:200])
        yield result
        if result[2] == "HEADER":
            yield aligner.feed(obj, index, json.dumps(obj)[:200])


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
