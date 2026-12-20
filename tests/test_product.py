"""Productized v0.2: profiles, formats, checks, outputs, state."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import timezone
from pathlib import Path

from telemetry_autopsy.engine import Options, process
from telemetry_autopsy.profiles import ProfileError, load_profile
from telemetry_autopsy.timestamps import Quarantine, parse_timestamp

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc


def run(data, name="test.csv", **kwargs):
    if isinstance(data, str):
        data = data.encode("utf-8")
    rows = []
    audit = process(io.BytesIO(data), name, Options(**kwargs), rows.append)
    return rows, audit


class ExcelSerials(unittest.TestCase):
    def test_serial_1900(self):
        instant, repairs = parse_timestamp(
            "46000.5", tz=UTC, excel_date_system=1900)
        self.assertEqual(instant.isoformat(), "2025-12-09T12:00:00+00:00")
        self.assertIn("EXCEL_SERIAL_1900_CONVERTED", repairs)

    def test_fake_leap_day_quarantined(self):
        with self.assertRaises(Quarantine) as ctx:
            parse_timestamp("60", tz=UTC, excel_date_system=1900)
        self.assertEqual(ctx.exception.code, "EXCEL_FAKE_LEAP_DAY")

    def test_serial_without_declaration_is_not_excel(self):
        with self.assertRaises(Quarantine):
            parse_timestamp("46000.5", tz=UTC)


class Profiles(unittest.TestCase):
    def test_unknown_profile_key_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            path.write_text('{"timezome": "UTC"}')
            with self.assertRaises(ProfileError):
                load_profile(str(path))

    def test_bad_range_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            path.write_text('{"ranges": {"temp_degc": [100, 0]}}')
            with self.assertRaises(ProfileError):
                load_profile(str(path))

    def test_column_map_and_declared_units(self):
        rows, _audit = run(
            "SampleTime,Vib\n2026-12-19T04:00:00Z,0.10\n",
            timestamp_column="SampleTime",
            column_map={"Vib": "vibration"},
            column_units={"vibration": "in/s"})
        self.assertEqual(rows[0]["vibration_mm_s"], 2.54)


class PlausibilityChecks(unittest.TestCase):
    def test_sample_gap_flagged(self):
        _rows, audit = run(
            "timestamp,vibration_mm_s\n"
            "2026-12-19T04:00:00Z,2.5\n"
            "2026-12-19T04:10:00Z,2.6\n",
            sample_interval_seconds=60)
        self.assertEqual(audit.reason_counts["SAMPLE_GAP"], 1)

    def test_out_of_range_flagged_and_kept(self):
        rows, audit = run(
            "timestamp,temp_degc\n2026-12-19T04:00:00Z,900\n",
            ranges={"temp_degc": (-40, 200)})
        self.assertEqual(rows[0]["temp_degc"], 900)
        self.assertEqual(audit.reason_counts["OUT_OF_RANGE"], 1)

    def test_rate_of_change_flagged(self):
        _rows, audit = run(
            "timestamp,vibration_mm_s\n"
            "2026-12-19T04:00:00Z,2.5\n"
            "2026-12-19T04:00:01Z,250\n",
            max_rates={"vibration_mm_s": 10})
        self.assertEqual(audit.reason_counts["RATE_OF_CHANGE"], 1)

    def test_calibration_applied_and_named(self):
        rows, audit = run(
            "timestamp,vibration_mm_s\n2026-12-19T04:00:00Z,2.5\n",
            calibrations={"vibration_mm_s": {"scale": 2, "offset": 0.5}})
        self.assertEqual(rows[0]["vibration_mm_s"], 5.5)
        self.assertEqual(audit.reason_counts["CALIBRATION_APPLIED"], 1)


class StructuredFormats(unittest.TestCase):
    def test_jsonl_with_nested_object_and_malformed_line(self):
        rows, audit = run(
            '{"timestamp": "2026-12-19T04:00:00Z", '
            '"bearing": {"temp_degc": 70}}\n'
            '{"timestamp": broken\n'
            '{"timestamp": "2026-12-19T05:00:00Z", '
            '"bearing": {"temp_degc": 71}}\n',
            name="export.jsonl")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["bearing_temp_degc"], 70)
        self.assertEqual(audit.reason_counts["MALFORMED_JSON"], 1)
        counts = audit.counts
        self.assertEqual(counts["accepted"] + counts["repaired"]
                         + counts["quarantined"], counts["data_rows"])

    def test_jsonl_extra_keys_quarantined(self):
        _rows, audit = run(
            '{"timestamp": "2026-12-19T04:00:00Z", "v": 1}\n'
            '{"timestamp": "2026-12-19T05:00:00Z", "v": 2, "new": 3}\n',
            name="export.jsonl")
        self.assertEqual(audit.reason_counts["EXTRA_FIELDS"], 1)

    def test_json_array(self):
        rows, _audit = run(
            '[{"timestamp": "2026-12-19T04:00:00Z", "vibration_mm_s": 2.5}]',
            name="export.json")
        self.assertEqual(rows[0]["vibration_mm_s"], 2.5)

    def test_xml_records(self):
        rows, _audit = run(
            "<export>"
            "<row><timestamp>2026-12-19T04:00:00Z</timestamp>"
            "<vibration_mm_s>2.5</vibration_mm_s></row>"
            "<row><timestamp>2026-12-19T05:00:00Z</timestamp>"
            "<vibration_mm_s>2.6</vibration_mm_s></row>"
            "</export>",
            name="export.xml")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["vibration_mm_s"], 2.6)

    def test_malformed_xml_is_fatal_but_audited(self):
        _rows, audit = run("<export><row><timestamp>x",
                           name="export.xml")
        self.assertIsNotNone(audit.fatal)


class ForensicsAndState(unittest.TestCase):
    def test_nul_cell_nulled_row_kept_raw_bytes_preserved(self):
        rows, audit = run(
            b"timestamp,vibration_mm_s\n"
            b"2026-12-19T04:00:00Z,2.\x005\n")
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["vibration_mm_s"])
        finding = audit.findings[0]
        self.assertEqual(finding["code"], "INVALID_ENCODING_OR_NUL")
        self.assertIn("original_bytes_b64", finding)
        json.dumps(audit.to_dict(Options()))  # audit must serialize

    def test_state_dedupe_makes_reprocessing_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.db")
            data = ("timestamp,vibration_mm_s\n"
                    "2026-12-19T04:00:00Z,2.5\n")
            rows1, _a1 = run(data, state_path=state)
            rows2, audit2 = run(data, state_path=state)
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows2, [])
            self.assertEqual(
                audit2.reason_counts["DUPLICATE_ALREADY_PROCESSED"], 1)


class ProductCli(unittest.TestCase):
    def cli(self, *args, cwd):
        return subprocess.run(
            [sys.executable, "-m", "telemetry_autopsy", *args],
            cwd=cwd, capture_output=True, text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"})

    def test_profile_html_report_and_sqlite_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "in.csv").write_text(
                "timestamp,temp\n2026-12-19 04:00:00,72\n")
            (directory / "plant.json").write_text(json.dumps({
                "name": "Line 3", "timezone": "America/New_York",
                "column_units": {"temp": "degF"},
                "ranges": {"temp_degc": [-40, 200]},
            }))
            result = self.cli(
                "in.csv", "--profile", "plant.json",
                "--format", "sqlite", "--out", "clean.db",
                "--audit", "audit.json", "--html-report", "report.html",
                cwd=directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            db = sqlite3.connect(directory / "clean.db")
            rows = db.execute(
                "SELECT timestamp, temp_degc FROM telemetry").fetchall()
            self.assertEqual(rows, [("2026-12-19T09:00:00Z",
                                     22.2222222222)])
            report = (directory / "report.html").read_text()
            self.assertIn("Telemetry Autopsy audit", report)
            self.assertIn("Reconciliation holds", report)


if __name__ == "__main__":
    unittest.main()
