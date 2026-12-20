"""Streaming ingest engine with a provenance ledger.

Invariant: every data row is counted exactly once as accepted, repaired,
or quarantined, so ``accepted + repaired + quarantined == data_rows``
holds for every input, hostile or not.  The audit records the reason
code behind every transformation, flag, and quarantine.
"""

from __future__ import annotations

import base64
import codecs
import csv
import hashlib
import io
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from .adjudication import find_decision
from .formats import detect_format, json_array_records, jsonl_records, xml_records
from .timestamps import Quarantine, format_utc, parse_timestamp
from .values import canonical_column_name, canonical_unit, parse_cell, \
    split_header_unit

VERSION = "1.1.0"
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
    profile_name: str | None = None
    timestamp_column: str | None = None
    column_map: dict = field(default_factory=dict)
    column_units: dict = field(default_factory=dict)
    ranges: dict = field(default_factory=dict)
    max_rates: dict = field(default_factory=dict)
    calibrations: dict = field(default_factory=dict)
    sample_interval_seconds: float | None = None
    excel_date_system: int | None = None
    input_format: str | None = None   # delimited, jsonl, json, xml
    state_path: str | None = None
    decisions: list = field(default_factory=list)
    asset_path: str | None = None
    asset_column: str | None = None
    tick_bits: int | None = None
    tick_hz: float = 1000.0
    tick_epoch: str | None = None
    flatline_suppress_statuses: list = field(default_factory=list)
    reference_date: str | None = None
    schema: str = "first"
    on_quarantine: object = None      # callable(finding dict) or None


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
    on_quarantine: object = None
    chain_head: str = "0" * 64
    asset_counts: dict = field(default_factory=dict)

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
            text = str(original)
            if any(0xD800 <= ord(ch) <= 0xDFFF or ord(ch) < 0x20
                   for ch in text):
                finding["original"] = text.encode(
                    "utf-8", "surrogateescape").decode(
                    "latin-1").encode("unicode_escape").decode("ascii")
                finding["original_bytes_b64"] = base64.b64encode(
                    text.encode("utf-8", "surrogateescape")
                ).decode("ascii")
            else:
                finding["original"] = text
        canonical = json.dumps(finding, sort_keys=True,
                               ensure_ascii=False, default=str)
        self.chain_head = hashlib.sha256(
            (self.chain_head + canonical).encode("utf-8")).hexdigest()
        finding["chain_hash"] = self.chain_head
        self.findings.append(finding)
        if severity == "quarantine" and self.on_quarantine is not None:
            self.on_quarantine(dict(finding))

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
                "profile": options.profile_name,
                "sample_interval_seconds":
                    options.sample_interval_seconds,
                "excel_date_system": options.excel_date_system,
                "input_format": options.input_format,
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
            "ledger": {"algorithm": "sha256-hash-chain",
                       "head": self.chain_head,
                       "findings_chained": len(self.findings)},
            "asset_quality": {
                asset: {
                    **counts,
                    "score": round(
                        (counts["accepted"]
                         + 0.5 * counts["repaired"])
                        / counts["data_rows"], 4)
                    if counts["data_rows"] else None,
                }
                for asset, counts in sorted(self.asset_counts.items())
            },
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
    """Yield lines, marking NUL bytes so their cells can be nulled."""
    for line in text_stream:
        if "\x00" in line:
            audit.counts["nul_lines"] += 1
            line = line.replace("\x00", "\udc80")
        yield line


def process(binary_stream, input_name: str, options: Options, sink) -> Audit:
    """Process a binary stream, sending each clean row (dict) to ``sink``.

    Never raises on hostile input; fatal problems land in ``audit.fatal``.
    """
    audit = Audit(input_name=input_name)
    audit.on_quarantine = options.on_quarantine
    matched_decisions = set()
    tick_state = {"last_raw": None, "unwrapped": 0}

    def note_asset(asset, bucket):
        counts = audit.asset_counts.setdefault(
            asset or options.asset_path or "unassigned",
            {"data_rows": 0, "accepted": 0, "repaired": 0,
             "quarantined": 0})
        counts["data_rows"] += 1
        counts[bucket] += 1
    buffered = io.BufferedReader(binary_stream) \
        if not isinstance(binary_stream, io.BufferedReader) else binary_stream
    sample = buffered.peek(65536)[:65536]
    audit.encoding = _sniff_encoding(sample, audit)
    if not sample.strip():
        audit.fatal = "EMPTY_INPUT: input contains no rows at all"
        audit.record("EMPTY_INPUT", "file", audit.fatal)
        return audit
    input_format = detect_format(sample, input_name,
                                 options.input_format)
    options.input_format = input_format
    delimiter = options.delimiter
    if input_format != "delimited":
        delimiter = None
    elif delimiter is None:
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

    if input_format == "jsonl":
        text_stream = io.TextIOWrapper(
            buffered, encoding=audit.encoding,
            errors="surrogateescape", newline="")
        records = jsonl_records(text_stream, schema=options.schema)
    elif input_format == "json":
        records = json_array_records(buffered, audit.encoding,
                                     schema=options.schema)
    elif input_format == "xml":
        records = xml_records(buffered)
    else:
        text_stream = io.TextIOWrapper(
            buffered, encoding=audit.encoding,
            errors="surrogateescape", newline="")
        csv.field_size_limit(MAX_FIELD_BYTES)
        reader = csv.reader(_line_source(text_stream, audit),
                            delimiter=delimiter)
        records = ((record, reader.line_num, None) for record in reader)

    header = None
    columns = []          # (canonical name, source header, unit or None)
    timestamp_index = None
    seen_timestamps = set()
    last_timestamp = None
    flatline = {}         # column -> (last value, run length)
    rate_state = {}       # column -> (last value, instant)
    row_number = 0

    state_db = None
    if options.state_path:
        state_db = sqlite3.connect(options.state_path)
        state_db.execute(
            "CREATE TABLE IF NOT EXISTS processed_rows "
            "(row_hash TEXT PRIMARY KEY, input_name TEXT)")
        state_db.execute(
            "CREATE TABLE IF NOT EXISTS seen_timestamps "
            "(stamp TEXT PRIMARY KEY)")
        state_db.commit()
    try:
        for record, line_number, pre_quarantine in records:
            if pre_quarantine == "HEADER":
                record = list(record)
                # fall through to header handling below
            elif pre_quarantine is not None:
                code, detail, original = pre_quarantine
                row_number += 1
                audit.counts["data_rows"] += 1
                audit.counts["quarantined"] += 1
                note_asset(None, "quarantined")
                audit.record(code, "quarantine", detail,
                             row=row_number, line=line_number,
                             original=original)
                continue
            if not record or all(not str(field).strip()
                                 for field in record):
                audit.counts["blank_lines"] += 1
                continue
            if input_format == "delimited" \
                    and record[0].lstrip().startswith("#"):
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
                    mapped = options.column_map.get(raw_name.strip()) \
                        or options.column_map.get(normalized)
                    if mapped:
                        base, mapped_unit = split_header_unit(mapped)
                        unit = mapped_unit or unit
                        normalized = canonical_column_name(base, None)
                    declared = options.column_units.get(raw_name.strip()) \
                        or options.column_units.get(normalized) \
                        or options.column_units.get(
                            canonical_column_name(base, unit))
                    if declared:
                        unit = declared.lower()
                    is_timestamp = normalized in TIMESTAMP_HEADERS or (
                        options.timestamp_column is not None and (
                            raw_name.strip() == options.timestamp_column
                            or normalized == canonical_column_name(
                                options.timestamp_column, None)))
                    if is_timestamp and timestamp_index is None:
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

            if any("\udc80" in field or "\ufffd" in field
                   for field in [record[timestamp_index]]
                   if timestamp_index < len(record)):
                audit.counts["quarantined"] += 1
                note_asset(None, "quarantined")
                audit.record("INVALID_ENCODING_OR_NUL", "quarantine",
                             "timestamp cell contains NUL bytes or "
                             "undecodable bytes; raw bytes preserved "
                             "in the audit",
                             row=row_number, line=line_number,
                             column="timestamp",
                             original=record[timestamp_index])
                continue
            if len(record) > len(header):
                audit.counts["quarantined"] += 1
                note_asset(None, "quarantined")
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
            if options.tick_bits:
                try:
                    raw_tick = int(float(raw_timestamp))
                except ValueError:
                    raw_tick = None
                if raw_tick is not None:
                    modulus = 1 << options.tick_bits
                    if tick_state["last_raw"] is None:
                        tick_state["unwrapped"] = raw_tick
                    else:
                        delta = (raw_tick - tick_state["last_raw"]) \
                            % modulus
                        tick_state["unwrapped"] += delta
                    tick_state["last_raw"] = raw_tick
                    from datetime import datetime, timedelta, timezone
                    epoch = datetime.fromisoformat(
                        (options.tick_epoch
                         or "1970-01-01T00:00:00Z").replace(
                             "Z", "+00:00"))
                    instant = epoch + timedelta(
                        seconds=tick_state["unwrapped"]
                        / options.tick_hz)
                    raw_timestamp = instant.astimezone(
                        timezone.utc).isoformat().replace("+00:00", "Z")
            try:
                instant, ts_repairs = parse_timestamp(
                    raw_timestamp, locale=options.locale,
                    tz=options.timezone,
                    excel_date_system=options.excel_date_system,
                                reference_date=options.reference_date)
            except Quarantine as exc:
                decision = find_decision(
                    options.decisions, row_number, exc.code,
                    "timestamp", raw_timestamp)
                instant = None
                if decision is not None:
                    matched_decisions.add(id(decision))
                    action = decision["action"]
                    try:
                        if action.startswith("accept_with_locale:"):
                            instant, ts_repairs = parse_timestamp(
                                raw_timestamp,
                                locale=action.split(":", 1)[1],
                                tz=options.timezone,
                                excel_date_system=
                                options.excel_date_system)
                        elif action.startswith("accept_with_timezone:"):
                            from zoneinfo import ZoneInfo
                            instant, ts_repairs = parse_timestamp(
                                raw_timestamp, locale=options.locale,
                                tz=ZoneInfo(action.split(":", 1)[1]),
                                excel_date_system=
                                options.excel_date_system)
                        elif action.startswith("accept_timestamp:"):
                            instant, ts_repairs = parse_timestamp(
                                action.split(":", 1)[1],
                                tz=options.timezone)
                        if instant is not None:
                            ts_repairs = list(ts_repairs) + [
                                "ADJUDICATED_TIMESTAMP"]
                            audit.counts["adjudications_applied"] += 1
                    except Exception:
                        instant = None
                    if instant is None and \
                            action == "confirm_quarantine":
                        audit.counts["adjudications_applied"] += 1
                if instant is None:
                    audit.counts["quarantined"] += 1
                    note_asset(None, "quarantined")
                    audit.record(exc.code, "quarantine", exc.detail,
                                 row=row_number, line=line_number,
                                 column="timestamp",
                                 original=raw_timestamp)
                    continue
            for code in ts_repairs:
                repaired = True
                audit.record(code, "repair",
                             f"timestamp {raw_timestamp!r} normalized "
                             f"to {format_utc(instant)}",
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)

            stamp = format_utc(instant)
            duplicate_stamp = stamp in seen_timestamps
            if not duplicate_stamp and state_db is not None:
                cursor = state_db.execute(
                    "INSERT OR IGNORE INTO seen_timestamps "
                    "(stamp) VALUES (?)", (stamp,))
                state_db.commit()
                duplicate_stamp = cursor.rowcount == 0
            if duplicate_stamp:
                audit.record("DUPLICATE_TIMESTAMP", "flag",
                             f"timestamp {stamp} already appeared; "
                             "row kept, never dropped",
                             row=row_number, line=line_number,
                             column="timestamp", original=raw_timestamp)
            seen_timestamps.add(stamp)
            if last_timestamp is not None \
                    and options.sample_interval_seconds:
                gap = (instant - last_timestamp).total_seconds()
                if gap > 1.5 * options.sample_interval_seconds:
                    missing = round(gap / options.sample_interval_seconds) - 1
                    audit.record(
                        "SAMPLE_GAP", "flag",
                        f"gap of {gap:g}s after the previous row at a "
                        f"declared {options.sample_interval_seconds:g}s "
                        f"interval; about {missing} sample(s) missing",
                        row=row_number, line=line_number,
                        column="timestamp", original=raw_timestamp)
            previous_instant = last_timestamp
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
                if "\udc80" in record[index] \
                        or "\ufffd" in record[index]:
                    from .values import Cell
                    cell = Cell(value=None, repaired=True, findings=[(
                        "INVALID_ENCODING_OR_NUL", "repair",
                        "cell contains NUL bytes or undecodable bytes; "
                        "cell nulled, raw bytes preserved in the audit")])
                    audit.counts["cells_nulled"] += 1
                else:
                    cell = parse_cell(record[index], column_unit=unit,
                                      locale=options.locale,
                                      sentinels=options.sentinels)
                if cell.value is None and cell.findings:
                    for code, _severity, _detail in cell.findings:
                        decision = find_decision(
                            options.decisions, row_number, code, name,
                            record[index])
                        if decision is None:
                            continue
                        matched_decisions.add(id(decision))
                        action = decision["action"]
                        if action.startswith("accept_value:"):
                            try:
                                cell.value = float(
                                    action.split(":", 1)[1])
                                cell.repaired = True
                                cell.findings.append((
                                    "ADJUDICATED_VALUE", "repair",
                                    "human adjudication supplied "
                                    f"{cell.value} for {name}"))
                                audit.counts[
                                    "adjudications_applied"] += 1
                            except ValueError:
                                pass
                        elif action == "confirm_quarantine":
                            audit.counts["adjudications_applied"] += 1
                        break
                calibration = options.calibrations.get(name)
                if calibration and isinstance(cell.value, (int, float)):
                    scale = calibration.get("scale", 1)
                    offset = calibration.get("offset", 0)
                    cell.value = round(cell.value * scale + offset, 10)
                    cell.repaired = True
                    cell.findings.append((
                        "CALIBRATION_APPLIED", "repair",
                        f"profile calibration scale={scale} "
                        f"offset={offset} applied to {name}"))
                clean[name] = cell.value
                if isinstance(cell.value, (int, float)):
                    bounds = options.ranges.get(name)
                    if bounds and not bounds[0] <= cell.value <= bounds[1]:
                        audit.record(
                            "OUT_OF_RANGE", "flag",
                            f"{name}={cell.value} is outside the profile "
                            f"range [{bounds[0]}, {bounds[1]}]; value kept",
                            row=row_number, line=line_number, column=name,
                            original=record[index])
                    max_rate = options.max_rates.get(name)
                    prev_value, prev_instant = rate_state.get(
                        name, (None, None))
                    if max_rate and prev_value is not None \
                            and previous_instant is not None:
                        elapsed = (instant - previous_instant) \
                            .total_seconds()
                        if elapsed > 0:
                            rate = abs(cell.value - prev_value) / elapsed
                            if rate > max_rate:
                                audit.record(
                                    "RATE_OF_CHANGE", "flag",
                                    f"{name} changed at {rate:g}/s, above "
                                    f"the profile limit {max_rate:g}/s; "
                                    "value kept",
                                    row=row_number, line=line_number,
                                    column=name, original=record[index])
                    rate_state[name] = (cell.value, instant)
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
                    status_values = {
                        str(record[i]).strip().upper()
                        for i, (col_name, _h, _u) in enumerate(columns)
                        if col_name == "status" and i < len(record)}
                    suppressed = bool(status_values & {
                        value.upper() for value in
                        options.flatline_suppress_statuses})
                    if run >= FLATLINE_RUN and not suppressed:
                        audit.record(
                            "FLATLINE_SUSPECT", "flag",
                            f"{name} has held {cell.value} for {run} "
                            "consecutive rows; possible stuck sensor, "
                            "value kept",
                            row=row_number, line=line_number, column=name,
                            original=record[index])
                else:
                    flatline[name] = (None, 0)

            if state_db is not None:
                row_hash = hashlib.sha256(json.dumps(
                    clean, sort_keys=True, ensure_ascii=False,
                    default=str).encode("utf-8")).hexdigest()
                cursor = state_db.execute(
                    "INSERT OR IGNORE INTO processed_rows "
                    "(row_hash, input_name) VALUES (?, ?)",
                    (row_hash, input_name))
                state_db.commit()
                if cursor.rowcount == 0:
                    audit.counts["quarantined"] += 1
                    note_asset(None, "quarantined")
                    audit.record(
                        "DUPLICATE_ALREADY_PROCESSED", "quarantine",
                        "identical clean row was processed in an "
                        "earlier run against this state file; skipped "
                        "for idempotent reprocessing",
                        row=row_number, line=line_number)
                    continue
            bucket = "repaired" if repaired else "accepted"
            audit.counts[bucket] += 1
            asset_value = clean.get(options.asset_column) \
                if options.asset_column else None
            if options.asset_path and "asset" not in clean:
                clean["asset"] = options.asset_path
            note_asset(asset_value, bucket)
            sink(clean)
    except csv.Error as exc:
        audit.fatal = (f"CSV_STRUCTURE_ERROR: {exc}; a field may exceed "
                       f"the {MAX_FIELD_BYTES}-byte limit")
        audit.record("CSV_STRUCTURE_ERROR", "file", audit.fatal)
    except Exception as exc:  # XML parse errors and kin
        if isinstance(exc, (UnicodeError, OSError)) or \
                type(exc).__name__ == "ParseError":
            audit.fatal = f"STRUCTURE_ERROR: {exc}"
            audit.record("STRUCTURE_ERROR", "file", audit.fatal)
        else:
            raise
    finally:
        if state_db is not None:
            state_db.close()

    for decision in options.decisions:
        if id(decision) not in matched_decisions:
            audit.record(
                "DECISION_NOT_APPLIED", "flag",
                f"adjudication decision for row "
                f"{decision.get('row')} code {decision.get('code')} "
                "matched nothing in this input; the file may have "
                "changed since review")
    if header is None and audit.fatal is None:
        if audit.counts["blank_lines"] or audit.counts["comment_lines"]:
            audit.fatal = ("NO_HEADER: input contains no header row")
        else:
            audit.fatal = "EMPTY_INPUT: input contains no rows at all"
        audit.record(audit.fatal.split(":")[0], "file", audit.fatal)
    return audit


def verify_audit_chain(audit: dict) -> bool:
    """Recompute the findings hash chain; True when untampered."""
    head = "0" * 64
    for finding in audit.get("findings", []):
        recorded = finding.get("chain_hash")
        body = {key: value for key, value in finding.items()
                if key != "chain_hash"}
        canonical = json.dumps(body, sort_keys=True,
                               ensure_ascii=False, default=str)
        head = hashlib.sha256(
            (head + canonical).encode("utf-8")).hexdigest()
        if head != recorded:
            return False
    return head == audit.get("ledger", {}).get("head", head)
