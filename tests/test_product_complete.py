"""Completed-product features: asset quality, hash chain, tick unwrap,
flatline context, spool, topic validation."""

import io
import json
import tempfile
import unittest
from pathlib import Path

from telemetry_autopsy.engine import Options, process, verify_audit_chain
from telemetry_autopsy.mqtt_out import MqttError, Spool, validate_topic


def run(data, **kwargs):
    if isinstance(data, str):
        data = data.encode("utf-8")
    rows = []
    audit = process(io.BytesIO(data), "test.csv", Options(**kwargs),
                    rows.append)
    return rows, audit


class AssetQuality(unittest.TestCase):
    def test_asset_path_and_quality_score(self):
        rows, audit = run(
            "timestamp,vibration_mm_s\n"
            "2026-12-19T04:00:00Z,2.5\n"
            "03/04/2026 06:00,2.6\n",
            asset_path="Plant/Line3/Compressor1")
        self.assertEqual(rows[0]["asset"], "Plant/Line3/Compressor1")
        quality = audit.to_dict(Options())["asset_quality"]
        entry = quality["Plant/Line3/Compressor1"]
        self.assertEqual(entry["data_rows"], 2)
        self.assertEqual(entry["quarantined"], 1)
        self.assertEqual(entry["score"], 0.5)


class HashChain(unittest.TestCase):
    def test_chain_verifies_and_tamper_detected(self):
        _rows, audit = run(
            "timestamp,vibration_mm_s\n03/04/2026 06:00,2.6\n")
        document = audit.to_dict(Options())
        self.assertTrue(verify_audit_chain(document))
        document["findings"][0]["detail"] = "edited after the fact"
        self.assertFalse(verify_audit_chain(document))


class TickUnwrap(unittest.TestCase):
    def test_32bit_tick_wraparound_unwraps(self):
        rows, _audit = run(
            "timestamp,vibration_mm_s\n"
            "4294967000,2.5\n"
            "100,2.6\n",
            tick_bits=32, tick_hz=1000,
            tick_epoch="2026-12-19T00:00:00Z")
        self.assertEqual(len(rows), 2)
        from datetime import datetime
        stamps = [datetime.fromisoformat(
            row["timestamp"].replace("Z", "+00:00")) for row in rows]
        self.assertLess(stamps[0], stamps[1])


class FlatlineContext(unittest.TestCase):
    DATA = ("timestamp,vibration_mm_s,status\n"
            + "".join(
                f"2026-12-19T04:0{minute}:00Z,0.0,STOPPED\n"
                for minute in range(6)))

    def test_flatline_flagged_without_context(self):
        _rows, audit = run(self.DATA)
        self.assertGreaterEqual(
            audit.reason_counts["FLATLINE_SUSPECT"], 1)

    def test_flatline_suppressed_when_stopped(self):
        _rows, audit = run(
            self.DATA, flatline_suppress_statuses=["STOPPED", "OFF"])
        self.assertNotIn("FLATLINE_SUSPECT", audit.reason_counts)


class SpoolAndTopics(unittest.TestCase):
    def test_spool_queues_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            spool = Spool(str(Path(tmp) / "spool.db"))
            spool.enqueue("plant/clean", b"{}")
            spool.enqueue("plant/clean", b"{}")
            self.assertEqual(spool.pending(), 2)
            spool.close()

    def test_wildcard_publish_topic_refused(self):
        with self.assertRaises(MqttError):
            validate_topic("plant/+/clean")
        validate_topic("plant/line3/clean")  # concrete topic is fine


if __name__ == "__main__":
    unittest.main()
