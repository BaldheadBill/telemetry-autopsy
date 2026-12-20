"""Shortfalls closed: plain-language dates, YAML, streaming JSON,
schema union, Parquet, Sparkplug properties/template, HTML
adjudication, disk duplicate detection, fixed-offset timezone."""

import io
import json
import tempfile
import unittest
from datetime import timezone
from pathlib import Path

from telemetry_autopsy.engine import Options, process
from telemetry_autopsy.mqtt_out import sparkplug_payload
from telemetry_autopsy.parquet_out import write_parquet
from telemetry_autopsy.profiles import ProfileError, load_profile
from telemetry_autopsy.report import write_html_report
from telemetry_autopsy.timestamps import Quarantine, parse_timestamp

UTC = timezone.utc


def run(data, name="test.csv", **kwargs):
    if isinstance(data, str):
        data = data.encode("utf-8")
    rows = []
    audit = process(io.BytesIO(data), name, Options(**kwargs),
                    rows.append)
    return rows, audit


class PlainLanguageDates(unittest.TestCase):
    def test_month_first_with_ampm(self):
        instant, repairs = parse_timestamp("Dec 19, 2026 4:00 PM",
                                           tz=UTC)
        self.assertEqual(instant.hour, 16)
        self.assertIn("PLAIN_LANGUAGE_DATE", repairs)

    def test_day_first_full_month(self):
        instant, _r = parse_timestamp("19 December 2026 at 16:00",
                                      tz=UTC)
        self.assertEqual(instant.day, 19)

    def test_weekday_verified_and_mismatch_quarantined(self):
        instant, repairs = parse_timestamp(
            "Saturday, December 19th, 2026 noon", tz=UTC)
        self.assertIn("WEEKDAY_VERIFIED", repairs)
        with self.assertRaises(Quarantine) as ctx:
            parse_timestamp("Fri, 19 Dec 2026 16:00", tz=UTC)
        self.assertEqual(ctx.exception.code, "WEEKDAY_MISMATCH")

    def test_missing_year_refused(self):
        with self.assertRaises(Quarantine) as ctx:
            parse_timestamp("Dec 19 4:00 PM", tz=UTC)
        self.assertEqual(ctx.exception.code, "MISSING_YEAR")

    def test_timezone_abbreviation_refused(self):
        with self.assertRaises(Quarantine) as ctx:
            parse_timestamp("Dec 19, 2026 4:00 PM EST", tz=UTC)
        self.assertEqual(ctx.exception.code,
                         "AMBIGUOUS_TIMEZONE_ABBREV")

    def test_relative_date_needs_reference(self):
        with self.assertRaises(Quarantine) as ctx:
            parse_timestamp("yesterday 4:00 PM", tz=UTC)
        self.assertEqual(ctx.exception.code, "RELATIVE_DATE")
        instant, _r = parse_timestamp(
            "yesterday 4:00 PM", tz=UTC, reference_date="2026-12-20")
        self.assertEqual(instant.day, 19)


class YamlProfiles(unittest.TestCase):
    def test_yaml_profile_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plant.yaml"
            path.write_text(
                "name: Line 3\ntimezone: America/New_York\n"
                "sentinels: [9999]\nranges:\n"
                "  temp_degc: [-40, 200]\n"
                "flatline_suppress_statuses:\n  - STOPPED\n")
            profile = load_profile(str(path))
        self.assertEqual(profile["ranges"]["temp_degc"], [-40, 200])
        self.assertEqual(profile["flatline_suppress_statuses"],
                         ["STOPPED"])

    def test_yaml_anchor_rejected_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plant.yaml"
            path.write_text("name: &anchor Line 3\n")
            with self.assertRaises(ProfileError):
                load_profile(str(path))


class StructuredUpgrades(unittest.TestCase):
    def test_json_array_streams_and_reconciles(self):
        data = json.dumps([
            {"timestamp": "2026-12-19T04:00:00Z",
             "vibration_mm_s": 2.5},
            {"timestamp": "2026-12-19T05:00:00Z",
             "vibration_mm_s": 2.6}])
        rows, audit = run(data, name="export.json")
        self.assertEqual(len(rows), 2)
        self.assertIsNone(audit.fatal)

    def test_truncated_json_array_quarantined_not_crash(self):
        rows, audit = run('[{"timestamp": "2026-12-19T04:00:00Z"',
                          name="export.json")
        self.assertEqual(audit.reason_counts["MALFORMED_JSON"], 1)

    def test_schema_union_keeps_later_fields(self):
        rows, _audit = run(
            '{"timestamp": "2026-12-19T04:00:00Z", "v": 1}\n'
            '{"timestamp": "2026-12-19T05:00:00Z", "v": 2, '
            '"extra": 3}\n',
            name="export.jsonl", schema="union")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["extra"], 3)
        self.assertIsNone(rows[0]["extra"])


class OutputsUpgraded(unittest.TestCase):
    def test_parquet_file_written_with_magic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "clean.parquet")
            write_parquet([{"timestamp": "2026-12-19T04:00:00Z",
                            "vibration_mm_s": 2.5}], path)
            raw = Path(path).read_bytes()
        self.assertTrue(raw.startswith(b"PAR1"))
        self.assertTrue(raw.endswith(b"PAR1"))

    def test_sparkplug_properties_and_template(self):
        payload = sparkplug_payload(
            {"timestamp": "2026-12-19T04:00:00Z",
             "vibration_mm_s": 2.5}, seq=0, bd_seq=0,
            with_properties=True, template_name="TelemetryRow",
            template_definition=True)
        self.assertIn(b"engUnit", payload)
        self.assertIn(b"Quality", payload)
        self.assertIn(b"TelemetryRow", payload)

    def test_html_report_has_adjudication_export(self):
        _rows, audit = run(
            "timestamp,vibration_mm_s\n03/04/2026 06:00,2.5\n",
            timezone=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "report.html")
            write_html_report(audit.to_dict(Options()), path)
            html = Path(path).read_text()
        self.assertIn("exportDecisions", html)
        self.assertIn("AMBIGUOUS_DATE", html)


class StateAndTimezone(unittest.TestCase):
    def test_duplicate_detection_persists_in_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.db")
            data = ("timestamp,vibration_mm_s\n"
                    "2026-12-19T04:00:00Z,2.5\n")
            run(data, state_path=state)
            _rows, audit = run(
                "timestamp,vibration_mm_s\n"
                "2026-12-19T04:00:00Z,9.9\n", state_path=state)
            self.assertEqual(
                audit.reason_counts["DUPLICATE_TIMESTAMP"], 1)


if __name__ == "__main__":
    unittest.main()
