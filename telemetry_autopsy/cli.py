"""Command line interface.

Exit codes: 0 means the input was processed (quarantined rows are data,
not failure).  2 means a fatal problem stopped processing; the audit
file is still written whenever one was requested.
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

from .engine import DELIMITERS, Options, process, verify_audit_chain
from .adjudication import DecisionError, load_decisions, write_template
from .mqtt_out import MqttError, MqttPublisher, MqttSink, Spool, sparkplug_payload
from .parquet_out import write_parquet
from .profiles import ProfileError, load_profile
from .report import write_html_report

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
    import re
    fixed = re.match(r"^UTC([+-])(\d{1,2})(?::(\d{2}))?$",
                     name.upper())
    if fixed:
        from datetime import timedelta, timezone
        sign = 1 if fixed.group(1) == "+" else -1
        return timezone(sign * timedelta(
            hours=int(fixed.group(2)),
            minutes=int(fixed.group(3) or 0)))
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
    parser.add_argument("input", nargs="?",
                        help="delimited telemetry export to read")
    parser.add_argument("--out", help="clean output path "
                                      "(default: standard output)")
    parser.add_argument("--audit", help="audit JSON path "
                                        "(default: audit.json)")
    parser.add_argument("--profile",
                        help="plant profile JSON or TOML file; command "
                             "line flags override profile values")
    parser.add_argument("--input-format",
                        choices=("delimited", "jsonl", "json", "xml"),
                        help="input format (default: detect from "
                             "extension and content)")
    parser.add_argument("--sample-interval", type=float, metavar="SECONDS",
                        help="declared sample interval; larger gaps are "
                             "flagged as SAMPLE_GAP")
    parser.add_argument("--excel-date-system", type=int,
                        choices=(1900, 1904),
                        help="treat numeric timestamps as Excel serial "
                             "dates in this date system")
    parser.add_argument("--html-report",
                        help="also write a self-contained HTML audit "
                             "report to this path")
    parser.add_argument("--decisions",
                        help="adjudication decisions JSON from a human "
                             "review of quarantined rows")
    parser.add_argument("--decisions-template",
                        help="write a decisions template for this "
                             "run's quarantines to this path")
    parser.add_argument("--mqtt-host",
                        help="publish clean rows, quarantines, and the "
                             "audit summary to this MQTT broker")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--mqtt-prefix", default="telemetry-autopsy",
                        help="topic prefix for JSON MQTT mode")
    parser.add_argument("--mqtt-mode", choices=("json", "sparkplug"),
                        default="json",
                        help="json topics, or Sparkplug B NBIRTH/NDATA")
    parser.add_argument("--mqtt-tls", action="store_true",
                        help="wrap the MQTT connection in TLS")
    parser.add_argument("--mqtt-group", default="TelemetryAutopsy",
                        help="Sparkplug B group id")
    parser.add_argument("--mqtt-node", default="autopsy",
                        help="Sparkplug B edge node id")
    parser.add_argument("--mqtt-device",
                        help="Sparkplug B device id; publishes DBIRTH "
                             "and DDATA instead of NBIRTH and NDATA")
    parser.add_argument("--mqtt-template", action="store_true",
                        help="Sparkplug B: declare a TelemetryRow "
                             "template in the birth certificate and "
                             "publish template instances with data")
    parser.add_argument("--mqtt-spool",
                        help="SQLite offline spool: publishes queue "
                             "here during a broker outage and flush "
                             "on reconnect")
    parser.add_argument("--mqtt-ingest-topic",
                        help="live ingest: subscribe to this topic and "
                             "process JSON messages as the input "
                             "instead of a file")
    parser.add_argument("--ingest-seconds", type=float, default=30,
                        help="live ingest collection window")
    parser.add_argument("--ingest-max-messages", type=int,
                        help="stop live ingest after this many messages")
    parser.add_argument("--verify-audit",
                        help="verify the hash chain of an audit JSON "
                             "file and exit")
    parser.add_argument("--state",
                        help="SQLite state file for idempotent "
                             "reprocessing across runs")
    parser.add_argument("--format", choices=("jsonl", "csv", "sqlite", "parquet"),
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
    if args.verify_audit:
        try:
            document = json.loads(
                Path(args.verify_audit).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error: cannot read audit: {exc}", file=sys.stderr)
            return 2
        ok = verify_audit_chain(document)
        print("audit chain: " + ("verified" if ok else "TAMPERED"))
        return 0 if ok else 2
    if not args.input and not args.mqtt_ingest_topic:
        print("error: input is required unless --verify-audit or "
              "--mqtt-ingest-topic is used", file=sys.stderr)
        return 2
    profile = {}
    if args.profile:
        try:
            profile = load_profile(args.profile)
        except ProfileError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    timezone_name = args.timezone or profile.get("timezone")
    delimiter_name = args.delimiter or profile.get("delimiter")
    if delimiter_name is not None and delimiter_name not in DELIMITERS:
        print(f"error: unknown delimiter {delimiter_name!r}",
              file=sys.stderr)
        return 2
    sentinels = args.sentinel or profile.get("sentinels", [])
    options = Options(
        locale=args.locale or profile.get("locale"),
        timezone=_load_timezone(timezone_name),
        timezone_name=timezone_name,
        delimiter=DELIMITERS[delimiter_name] if delimiter_name else None,
        sentinels=frozenset(float(v) for v in sentinels),
        skip_rows=max(0, args.skip_rows or profile.get("skip_rows", 0)),
        profile_name=profile.get("name") or (
            args.profile.rsplit("/", 1)[-1] if args.profile else None),
        timestamp_column=profile.get("timestamp_column"),
        column_map=profile.get("column_map", {}),
        column_units=profile.get("column_units", {}),
        ranges={k: tuple(v) for k, v in profile.get("ranges", {}).items()},
        max_rates=profile.get("max_rates", {}),
        calibrations=profile.get("calibrations", {}),
        sample_interval_seconds=args.sample_interval
        or profile.get("sample_interval_seconds"),
        excel_date_system=args.excel_date_system
        or profile.get("excel_date_system"),
        input_format=args.input_format or profile.get("input_format"),
        state_path=args.state,
        asset_path=profile.get("asset_path"),
        asset_column=profile.get("asset_column"),
        tick_bits=profile.get("tick_bits"),
        tick_hz=profile.get("tick_hz") or 1000.0,
        tick_epoch=profile.get("tick_epoch"),
        flatline_suppress_statuses=profile.get(
            "flatline_suppress_statuses") or [],
        reference_date=profile.get("reference_date"),
        schema=profile.get("schema") or "first",
    )
    if args.decisions:
        try:
            options.decisions = load_decisions(args.decisions)
        except DecisionError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    input_path = Path(args.input)
    if args.mqtt_ingest_topic:
        if not args.mqtt_host:
            print("error: --mqtt-ingest-topic needs --mqtt-host",
                  file=sys.stderr)
            return 2
        import io as _io
        collector = MqttPublisher(args.mqtt_host, port=args.mqtt_port,
                                  use_tls=args.mqtt_tls,
                                  client_id="telemetry-autopsy-ingest")
        try:
            collector.connect()
            lines = []
            collector.subscribe(
                args.mqtt_ingest_topic,
                lambda _topic, payload: lines.append(payload))
            collector.listen(duration=args.ingest_seconds,
                             max_messages=args.ingest_max_messages)
            collector.close()
        except (MqttError, OSError) as exc:
            print(f"error: live ingest failed: {exc}", file=sys.stderr)
            return 2
        binary = _io.BytesIO(b"\n".join(lines) + b"\n")
        input_path = Path("mqtt-ingest.jsonl")
        options.input_format = "jsonl"
    else:
        try:
            binary = input_path.open("rb")
        except OSError as exc:
            print(f"error: cannot read {args.input}: {exc}",
                  file=sys.stderr)
            return 2

    if args.format in ("sqlite", "parquet") and not args.out:
        print(f"error: --format {args.format} requires --out PATH",
              file=sys.stderr)
        return 2
    out_stream = open(args.out, "w", encoding="utf-8", newline="") \
        if args.out and args.format not in ("sqlite", "parquet") \
        else sys.stdout
    parquet_rows = []
    csv_writer = None
    csv_header_written = False
    sqlite_db = sqlite3.connect(args.out) \
        if args.format == "sqlite" else None
    sqlite_columns = None

    def sink(row: dict) -> None:
        nonlocal csv_writer, csv_header_written, sqlite_columns
        if args.format == "parquet":
            parquet_rows.append(dict(row))
            return
        if args.format == "sqlite":
            if sqlite_columns is None:
                sqlite_columns = list(row.keys())
                columns_sql = ", ".join(
                    f'"{name}" TEXT' if name == "timestamp"
                    else f'"{name}"' for name in sqlite_columns)
                sqlite_db.execute(
                    f"CREATE TABLE IF NOT EXISTS telemetry "
                    f"({columns_sql})")
            placeholders = ", ".join("?" for _ in sqlite_columns)
            sqlite_db.execute(
                f"INSERT INTO telemetry VALUES ({placeholders})",
                [row.get(name) for name in sqlite_columns])
            return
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

    mqtt_sink = None
    publisher = None
    if args.mqtt_host:
        will_topic = will_payload = None
        if args.mqtt_mode == "sparkplug":
            will_topic = (f"spBv1.0/{args.mqtt_group}/NDEATH/"
                          f"{args.mqtt_node}")
            will_payload = sparkplug_payload(
                {"timestamp": "1970-01-01T00:00:00Z"}, 0, bd_seq=0)
        publisher = MqttPublisher(
            args.mqtt_host, port=args.mqtt_port, use_tls=args.mqtt_tls,
            will_topic=will_topic, will_payload=will_payload)
        try:
            publisher.connect()
        except (MqttError, OSError) as exc:
            print(f"error: cannot connect to MQTT broker "
                  f"{args.mqtt_host}:{args.mqtt_port}: {exc}",
                  file=sys.stderr)
            return 2
        spool = Spool(args.mqtt_spool) if args.mqtt_spool else None
        if spool is not None and spool.pending():
            spool.flush(publisher)
        mqtt_sink = MqttSink(publisher, args.mqtt_prefix,
                             mode=args.mqtt_mode,
                             group=args.mqtt_group, node=args.mqtt_node,
                             device=args.mqtt_device, spool=spool,
                             template=args.mqtt_template)
        if args.mqtt_mode == "sparkplug":
            command_topic = (f"spBv1.0/{args.mqtt_group}/"
                             f"{'DCMD' if args.mqtt_device else 'NCMD'}/"
                             f"{args.mqtt_node}"
                             + (f"/{args.mqtt_device}"
                                if args.mqtt_device else ""))
            try:
                publisher.subscribe(command_topic,
                                    mqtt_sink.handle_rebirth_command)
            except (MqttError, OSError):
                pass  # rebirth is best-effort; publishing continues
        options.on_quarantine = mqtt_sink.quarantine
        file_sink = sink

        def sink(row, _file_sink=file_sink):
            _file_sink(row)
            mqtt_sink.clean_row(row)
    try:
        with binary:
            audit = process(binary, input_path.name, options, sink)
    except (MqttError, OSError) as exc:
        print(f"error: MQTT publish failed: {exc}", file=sys.stderr)
        if publisher is not None:
            publisher.close()
        return 2
    if args.format == "parquet":
        write_parquet(parquet_rows, args.out)
    if sqlite_db is not None:
        sqlite_db.commit()
        sqlite_db.close()
    elif args.out and args.format not in ("sqlite", "parquet"):
        out_stream.close()

    audit_path = args.audit or "audit.json"
    audit_dict = audit.to_dict(options)
    Path(audit_path).write_text(
        json.dumps(audit_dict, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")
    if args.html_report:
        write_html_report(audit_dict, args.html_report)
    if args.decisions_template:
        count = write_template(audit_dict, args.decisions_template)
        print(f"decisions template: {args.decisions_template} "
              f"({count} entries)", file=sys.stderr)
    if mqtt_sink is not None:
        try:
            mqtt_sink.audit_summary(audit_dict)
        finally:
            publisher.close()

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
