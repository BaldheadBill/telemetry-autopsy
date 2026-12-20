"""Streaming ingest engine with a provenance ledger.

Invariant: every data row is counted exactly once as accepted, repaired,
or quarantined, so ``accepted + repaired + quarantined == data_rows``
holds for every input, hostile or not.  The audit records the reason
code behind every transformation, flag, and quarantine.
"""

from __future__ import annotations

import codecs
import csv
import io
from collections import Counter
from dataclasses import dataclass, field

from .timestamps import Quarantine, format_utc, parse_timestamp
from .values import canonical_column_name, canonical_unit, parse_cell, \
    split_header_unit

VERSION = "0.1.0"
MAX_COLUMNS = 512
MAX_FIELD_BYTES = 1_000_000
MAX_STORED_FINDINGS = 10_000
FLATLINE_RUN = 5
TIMESTAMP_HEADERS = {
    "timestamp", "time", "ts", "datetime", "date_time", "date",
    "epoch", "epoch_ms", "sample_time", "recorded_at",
}
DELIMITERS = {",": ",", ";": ";", "\t": "\t", "|": "|",
              "comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}


@dataclass
class Options:
    locale: str | None = None
    timezone: object = None          # tzinfo or None
    timezone_name: str | None = None
    delimiter: str | None = None     # one character, or None for auto
    sentinels: frozenset = frozenset()
    skip_rows: int = 0


@dataclass
class Audit:
    input_name: str = ""
    encoding: str | None = None
    delimiter: str | None = None
    columns: list = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    reason_counts: Counter = field(default_factory=Counter)
    findings: list = field(default_factory=list)
    findings_truncated: int = 0
    fatal: str | None = None

    def record(self, code, severity, detail, row=None, line=None,
               column=None, original=None):
        self.reason_counts[code] += 1
        if len(self.findings) >= MAX_STORED_FINDINGS:
            self.findings_truncated += 1
            return
        finding = {"code": code, "severity": severity, "detail": detail}
        if row is not None:
            finding["row"] = row
        if line is not None:
            finding["line"] = line
        if column is not None:
            finding["column"] = column
        if original is not None:
            finding["original"] = original
        self.findings.append(finding)

    def to_dict(self, options: Options) -> dict:
        counts = {key: self.counts.get(key, 0) for key in (
            "data_rows", "accepted", "repaired", "quarantined",
            "blank_lines", "comment_lines", "preamble_skipped",
            "cells_nulled")}
        return {
            "tool": "telemetry-autopsy",
            "version": VERSION,
            "input": self.input_name,
            "encoding": self.encoding,
            "delimiter": self.delimiter,
            "options": {
                "locale": options.locale,
                "timezone": options.timezone_name,
                "sentinels": sorted(options.sentinels),
                "skip_rows": options.skip_rows,
            },
            "columns": self.columns,
            "counts": counts,
            "reconciliation": {
                "accepted_plus_repaired_plus_quarantined":
                    counts["accepted"] + counts["repaired"]
                    + counts["quarantined"],
                "data_rows": counts["data_rows"],
                "holds": counts["accepted"] + counts["repaired"]
                + counts["quarantined"] == counts["data_rows"],
            },
            "reason_counts": dict(sorted(self.reason_counts.items())),
            "findings": self.findings,
            "findings_truncated": self.findings_truncated,
            "fatal": self.fatal,
        }


def _sniff_encoding(sample: bytes, audit: Audit) -> str:
    if sample.startswith(codecs.BOM_UTF32_LE) or \
            sample.startswith(codecs.BOM_UTF32_BE):
        audit.record("ENCODING_DETECTED", "file",
                     "UTF-32 byte order mark detected")
        return "utf-32"
    if sample.startswith(codecs.BOM_UTF16_LE) or \
            sample.startswith(codecs.BOM_UTF16_BE):
        audit.record("ENCODING_DETECTED", "file",
                     "UTF-16 byte order mark detected")
        return "utf-16"
    if sample.startswith(codecs.BOM_UTF8):
        audit.record("ENCODING_DETECTED", "file",
                     "UTF-8 byte order mark stripped")
        return "utf-8-sig"
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        decoder.decode(sample, final=False)
        return "utf-8"
    except UnicodeDecodeError:
        audit.record("ENCODING_FALLBACK", "file",
                     "input is not valid UTF-8; decoded as Latin-1, "
                     "which maps every byte and loses nothing")
        return "latin-1"


def _sniff_delimiter(sample_text: str, audit: Audit) -> str | None:
    lines = [line for line in sample_text.splitlines()
             if line.strip() and not line.lstrip().startswith("#")][:20]
    if not lines:
        return None
    scored = []
    for candidate in (",", ";", "\t", "|"):
        widths = []
        for line in lines:
            try:
                widths.append(len(next(csv.reader([line],
                                                  delimiter=candidate))))
            except csv.Error:
                widths.append(1)
        modal = Counter(widths).most_common(1)[0]
        if modal[0] > 1:
            scored.append((modal[1], modal[0], candidate))
    if not scored:
        return None
    scored.sort(reverse=True)
    best = scored[0]
    tied = [s for s in scored if s[0] == best[0] and s[1] == best[1]]
    if len(tied) > 1:
        audit.fatal = (
            "AMBIGUOUS_DELIMITER: delimiters "
            + ", ".join(repr(s[2]) for s in tied)
            + " fit the sample equally well; pass --delimiter to choose")
        audit.record("AMBIGUOUS_DELIMITER", "file", audit.fatal)
        return None
    return best[2]


def _line_source(text_stream, audit: Audit):
    """Yield lines, marking NUL bytes so their rows can be quarantined."""
    for line in text_stream:
        if "\x00" in line:
            audit.counts["nul_lines"] += 1
            line = line.replace("\x00", "\ufffd")
        yield line


def process(binary_stream, input_name: str, options: Options, sink) -> Audit:
    """Process a binary stream, sending each clean row (dict) to ``sink``.

    Never raises on hostile input; fatal problems land in ``audit.fatal``.
    """
    audit = Audit(input_name=input_name)
    buffered = io.BufferedReader(binary_stream) \
        if not isinstance(binary_stream, io.BufferedReader) else binary_stream
    sample = buffered.peek(65536)[:65536]
    audit.encoding = _sniff_encoding(sample, audit)
    if not sample.strip():
        audit.fatal = "EMPTY_INPUT: input contains no rows at all"
        audit.record("EMPTY_INPUT", "file", audit.fatal)
        return audit
    delimiter = options.delimiter
    if delimiter is None:
        sample_text = sample.decode(audit.encoding, errors="replace")
        delimiter = _sniff_delimiter(sample_text, audit)
        if audit.fatal:
            return audit
        if delimiter is None:
            audit.fatal = ("NO_DELIMITER: no candidate delimiter produces "
                           "more than one column; is this a delimited "
                           "export?")
            audit.record("NO_DELIMITER", "file", audit.fatal)
            return audit
    audit.delimiter = delimiter

    text_stream = io.TextIOWrapper(buffered, encoding=audit.encoding,
                                   errors="replace", newline="")
    csv.field_size_limit(MAX_FIELD_BYTES)
    reader = csv.reader(_line_source(text_stream, audit),
                        delimiter=delimiter)

    header = None
    columns = []          # (canonical name, source header, unit or None)
    timestamp_index = None
    seen_timestamps = set()
    last_timestamp = None
    flatline = {}         # column -> (last value, run length)
    row_number = 0

    try:
        for record in reader:
            line_number = reader.line_num
            if not record or all(not field.strip() for field in record):
                audit.counts["blank_lines"] += 1
                continue
            if record[0].lstrip().startswith("#"):
                audit.counts["comment_lines"] += 1
                continue
            if header is None:
                if audit.counts["preamble_skipped"] < options.skip_rows:
                    audit.counts["preamble_skipped"] += 1
                    continue
                header = record
                if len(header) > MAX_COLUMNS:
                    audit.fatal = (f"TOO_MANY_COLUMNS: header has "
                                   f"{len(header)} columns, limit is "
                                   f"{MAX_COLUMNS}")
                    audit.record("TOO_MANY_COLUMNS", "file", audit.fatal)
                    return audit
                names_seen = Counter()
                for index, raw_name in enumerate(header):
                    base, unit = split_header_unit(raw_name.strip())
                    normalized = canonical_column_name(base, None)
                    if normalized in TIMESTAMP_HEADERS \
                            and timestamp_index is None:
                        timestamp_index = index
                        columns.append(("timestamp", raw_name, None))
                        continue
                    name = canonical_column_name(base, unit)
                    names_seen[name] += 1
                    if names_seen[name] > 1:
                        renamed = f"{name}_{names_seen[name]}"
                        audit.record(
                            "DUPLICATE_HEADER", "file",
                            f"header {raw_name!r} duplicates an earlier "
                            f"column; renamed to {renamed}",
                            line=line_number, original=raw_name)
                        name = renamed
                    columns.append((name, raw_name, unit))
                audit.columns = [
                    {"name": name, "source_header": source,
                     "declared_unit": unit,
                     "canonical_unit": canonical_unit(unit)}
                    for name, source, unit in columns
                ]
                if timestamp_index is None:
                    audit.fatal = (
                        "NO_TIMESTAMP_COLUMN: header "
                        f"{header!r} contains no recognized timestamp "
                        "column (timestamp, time, ts, datetime, ...); "
                        "use --skip-rows if a preamble precedes the header")
                    audit.record("NO_TIMESTAMP_COLUMN", "file", audit.fatal,
                                 line=line_number)
                    return audit
                continue

            row_number += 1
            audit.counts["data_rows"] += 1

            if any("\ufffd" in field for field in record):
                audit.counts["quarantined"] += 1
                audit.record("INVALID_ENCODING_OR_NUL", "quarantine",
                             "row contains NUL bytes or bytes that do not "
                             "decode in the detected encoding",
                             row=row_number, line=line_number)
                continue
            if len(record) > len(header):
                audit.counts["quarantined"] += 1
                audit.record("RAGGED_ROW_EXTRA_FIELDS", "quarantine",
                             f"row has {len(record)} fields for "
                             f"{len(header)} columns; extra values cannot "
                             "be mapped without guessing",
                             row=row_number, line=line_number,
                             original=delimiter.join(record))
                continue

            repaired = False
            if len(record) < len(header):
                repaired = True
                audit.record("RAGGED_ROW_MISSING_FIELDS", "repair",
                             f"row has {len(record)} fields for "
                             f"{len(header)} columns; missing cells nulled",
                             row=row_number, line=line_number)
                record = record + [""] * (len(header) - len(record))

            raw_timestamp = record[timestamp_index]
            try:
                instant, ts_repairs = parse_timestamp(
                    raw_timestamp, locale=options.locale,
                    tz=options.timezone)
            except Quarantine as exc:
                audit.counts["quarantined"] += 1
                audit.record(exc.code, "quarantine", exc.detail,
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)
                continue
            for code in ts_repairs:
                repaired = True
                audit.record(code, "repair",
                             f"timestamp {raw_timestamp!r} normalized "
                             f"to {format_utc(instant)}",
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)

            stamp = format_utc(instant)
            if stamp in seen_timestamps:
                audit.record("DUPLICATE_TIMESTAMP", "flag",
                             f"timestamp {stamp} already appeared; "
                             "row kept, never dropped",
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)
            seen_timestamps.add(stamp)
            if last_timestamp is not None and instant < last_timestamp:
                audit.record("OUT_OF_ORDER_TIMESTAMP", "flag",
                             f"timestamp {stamp} is earlier than the "
                             "previous row; order preserved, never sorted "
                             "silently",
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)
            last_timestamp = instant

            clean = {"timestamp": stamp}
            for index, (name, _source, unit) in enumerate(columns):
                if index == timestamp_index:
                    continue
                cell = parse_cell(record[index], column_unit=unit,
                                  locale=options.locale,
                                  sentinels=options.sentinels)
                clean[name] = cell.value
                if cell.repaired:
                    repaired = True
                for code, severity, detail in cell.findings:
                    if code in ("INVALID_NUMBER", "AMBIGUOUS_NUMBER",
                                "UNKNOWN_UNIT", "DIMENSION_MISMATCH",
                                "SENTINEL_VALUE", "NON_FINITE_NUMBER"):
                        audit.counts["cells_nulled"] += 1
                    audit.record(code, severity, detail, row=row_number,
                                 line=line_number, column=name,
                                 original=record[index])
                if isinstance(cell.value, (int, float)):
                    last_value, run = flatline.get(name, (None, 0))
                    run = run + 1 if cell.value == last_value else 1
                    flatline[name] = (cell.value, run)
                    if run >= FLATLINE_RUN:
                        audit.record(
                            "FLATLINE_SUSPECT", "flag",
                            f"{name} has held {cell.value} for {run} "
                            "consecutive rows; possible stuck sensor, "
                            "value kept",
                            row=row_number, line=line_number, column=name,
                            original=record[index])
                else:
                    flatline[name] = (None, 0)

            audit.counts["repaired" if repaired else "accepted"] += 1
            sink(clean)
    except csv.Error as exc:
        audit.fatal = (f"CSV_STRUCTURE_ERROR: {exc}; a field may exceed "
                       f"the {MAX_FIELD_BYTES}-byte limit")
        audit.record("CSV_STRUCTURE_ERROR", "file", audit.fatal)
    except (UnicodeError, OSError) as exc:
        audit.fatal = f"READ_ERROR: {exc}"
        audit.record("READ_ERROR", "file", audit.fatal)

    if header is None and audit.fatal is None:
        if audit.counts["blank_lines"] or audit.counts["comment_lines"]:
            audit.fatal = ("NO_HEADER: input contains no header row")
        else:
            audit.fatal = "EMPTY_INPUT: input contains no rows at all"
        audit.record(audit.fatal.split(":")[0], "file", audit.fatal)
    return audit
