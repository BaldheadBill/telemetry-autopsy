"""Command line interface.

Exit codes: 0 means the input was processed (quarantined rows are data,
not failure).  2 means a fatal problem stopped processing; the audit
file is still written whenever one was requested.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from .engine import DELIMITERS, Options, process

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _escape_formula(value):
    """Neutralize spreadsheet formula injection in CSV output."""
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def _load_timezone(name: str | None):
    if name is None:
        return None
    if name.upper() in ("UTC", "Z"):
        from datetime import timezone
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as exc:  # unknown name, or no tz database on Windows
        raise SystemExit(
            f"error: cannot load timezone {name!r} ({exc}). Named "
            "timezones need the system tz database; UTC always works."
        ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="telemetry-autopsy",
        description="Ingest a hostile telemetry export without guessing: "
                    "every row is accepted, repaired by a named rule, or "
                    "quarantined with a reason code, and the counts "
                    "reconcile in the audit file.")
    parser.add_argument("input", help="delimited telemetry export to read")
    parser.add_argument("--out", help="clean output path "
                                      "(default: standard output)")
    parser.add_argument("--audit", help="audit JSON path "
                                        "(default: audit.json)")
    parser.add_argument("--format", choices=("jsonl", "csv"),
                        default="jsonl", help="clean output format")
    parser.add_argument("--locale", choices=("en-US", "en-GB", "de-DE"),
                        help="date order and number convention; without "
                             "it, ambiguous dates and numbers are "
                             "quarantined instead of guessed")
    parser.add_argument("--timezone",
                        help="IANA timezone for timestamps that carry "
                             "no UTC offset, e.g. America/New_York")
    parser.add_argument("--delimiter",
                        choices=tuple(DELIMITERS),
                        help="field delimiter (default: auto-detect)")
    parser.add_argument("--sentinel", action="append", type=float,
                        default=[], metavar="VALUE",
                        help="numeric sentinel meaning 'no reading', "
                             "e.g. --sentinel 9999 (repeatable)")
    parser.add_argument("--skip-rows", type=int, default=0, metavar="N",
                        help="preamble rows to skip before the header")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    options = Options(
        locale=args.locale,
        timezone=_load_timezone(args.timezone),
        timezone_name=args.timezone,
        delimiter=DELIMITERS[args.delimiter] if args.delimiter else None,
        sentinels=frozenset(args.sentinel),
        skip_rows=max(0, args.skip_rows),
    )

    input_path = Path(args.input)
    try:
        binary = input_path.open("rb")
    except OSError as exc:
        print(f"error: cannot read {args.input}: {exc}", file=sys.stderr)
        return 2

    out_stream = open(args.out, "w", encoding="utf-8", newline="") \
        if args.out else sys.stdout
    csv_writer = None
    csv_header_written = False

    def sink(row: dict) -> None:
        nonlocal csv_writer, csv_header_written
        if args.format == "jsonl":
            out_stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        else:
            if csv_writer is None:
                csv_writer = csv.DictWriter(
                    out_stream, fieldnames=list(row.keys()),
                    lineterminator="\n")
            if not csv_header_written:
                csv_writer.writeheader()
                csv_header_written = True
            csv_writer.writerow(
                {key: "" if value is None else _escape_formula(value)
                 for key, value in row.items()})

    with binary:
        audit = process(binary, input_path.name, options, sink)
    if args.out:
        out_stream.close()

    audit_path = args.audit or "audit.json"
    Path(audit_path).write_text(
        json.dumps(audit.to_dict(options), indent=2, ensure_ascii=False)
        + "\n", encoding="utf-8")

    counts = audit.counts
    summary_target = sys.stderr if not args.out else sys.stdout
    print(f"data rows:   {counts['data_rows']}", file=summary_target)
    print(f"accepted:    {counts['accepted']}", file=summary_target)
    print(f"repaired:    {counts['repaired']}", file=summary_target)
    print(f"quarantined: {counts['quarantined']}", file=summary_target)
    print(f"audit:       {audit_path}", file=summary_target)
    if audit.fatal:
        print(f"fatal: {audit.fatal}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
