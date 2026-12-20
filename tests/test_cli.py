"""CLI behaviour: exit codes, audit on fatal, formula escaping, round trip."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cli(*args, cwd):
    return subprocess.run(
        [sys.executable, "-m", "telemetry_autopsy", *args],
        cwd=cwd, capture_output=True, text=True,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"})


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_success_exit_zero_and_audit_reconciles(self):
        source = self.write(
            "in.csv",
            "timestamp,vibration_mm_s\n2026-12-19T04:00:00Z,2.5\n")
        result = cli(str(source), "--out", "clean.jsonl",
                     "--audit", "audit.json", cwd=self.dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        audit = json.loads((self.dir / "audit.json").read_text())
        self.assertTrue(audit["reconciliation"]["holds"])
        self.assertIn("accepted:    1", result.stdout)

    def test_quarantines_are_not_failure(self):
        source = self.write(
            "in.csv",
            "timestamp,vibration_mm_s\n03/04/2026 06:00,2.5\n")
        result = cli(str(source), "--out", "clean.jsonl",
                     "--audit", "audit.json", cwd=self.dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        audit = json.loads((self.dir / "audit.json").read_text())
        self.assertEqual(audit["counts"]["quarantined"], 1)

    def test_fatal_exit_two_but_audit_still_written(self):
        source = self.write("in.csv", "vibration,temp\n2.5,70\n")
        result = cli(str(source), "--out", "clean.jsonl",
                     "--audit", "audit.json", cwd=self.dir)
        self.assertEqual(result.returncode, 2)
        audit = json.loads((self.dir / "audit.json").read_text())
        self.assertIn("NO_TIMESTAMP_COLUMN", audit["fatal"])

    def test_missing_input_exit_two(self):
        result = cli("does-not-exist.csv", cwd=self.dir)
        self.assertEqual(result.returncode, 2)

    def test_csv_output_escapes_formula_injection(self):
        source = self.write(
            "in.csv",
            "timestamp,status\n"
            "2026-12-19T04:00:00Z,=cmd|' /C calc'!A0\n"
            "2026-12-19T05:00:00Z,@SUM(1+1)\n")
        result = cli(str(source), "--format", "csv", "--out", "clean.csv",
                     "--audit", "audit.json", cwd=self.dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        clean = (self.dir / "clean.csv").read_text()
        self.assertIn("'=cmd", clean)
        self.assertIn("'@SUM", clean)

    def test_clean_csv_round_trip_is_byte_identical(self):
        source = self.write(
            "in.csv",
            "timestamp,vibration (in/s),temp (degF),status\n"
            "2026-12-19T04:00:00Z,0.10,72,RUNNING\n"
            "2026-12-19T05:00:00Z,NA,73,=cmd\n")
        first = cli(str(source), "--format", "csv", "--out", "clean1.csv",
                    "--audit", "audit1.json", cwd=self.dir)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = cli("clean1.csv", "--format", "csv", "--out", "clean2.csv",
                     "--audit", "audit2.json", cwd=self.dir)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.dir / "clean1.csv").read_bytes(),
                         (self.dir / "clean2.csv").read_bytes())

    def test_stdout_mode_keeps_summary_off_stdout(self):
        source = self.write(
            "in.csv",
            "timestamp,vibration_mm_s\n2026-12-19T04:00:00Z,2.5\n")
        result = cli(str(source), "--audit", "audit.json", cwd=self.dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"vibration_mm_s": 2.5', result.stdout)
        self.assertIn("accepted:", result.stderr)


if __name__ == "__main__":
    unittest.main()
