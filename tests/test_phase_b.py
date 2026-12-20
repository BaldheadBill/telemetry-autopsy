"""Phase B: adjudication decisions and MQTT publish output."""

import io
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timezone
from pathlib import Path

from telemetry_autopsy.adjudication import write_template
from telemetry_autopsy.engine import Options, process
from telemetry_autopsy.mqtt_out import MqttPublisher, MqttSink, \
    sparkplug_payload

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc


def run(data, **kwargs):
    if isinstance(data, str):
        data = data.encode("utf-8")
    rows = []
    audit = process(io.BytesIO(data), "test.csv", Options(**kwargs),
                    rows.append)
    return rows, audit


class Adjudication(unittest.TestCase):
    AMBIGUOUS = ("timestamp,vibration_mm_s\n"
                 "03/04/2026 06:00,2.5\n")

    def test_accept_with_locale_rescues_ambiguous_date(self):
        rows, audit = run(self.AMBIGUOUS, timezone=UTC, decisions=[{
            "row": 1, "code": "AMBIGUOUS_DATE", "column": "timestamp",
            "original": "03/04/2026 06:00",
            "action": "accept_with_locale:en-US"}])
        self.assertEqual(rows[0]["timestamp"], "2026-03-04T06:00:00Z")
        self.assertEqual(audit.counts["adjudications_applied"], 1)
        self.assertEqual(audit.reason_counts["ADJUDICATED_TIMESTAMP"], 1)

    def test_decision_with_wrong_original_does_not_apply(self):
        rows, audit = run(self.AMBIGUOUS, timezone=UTC, decisions=[{
            "row": 1, "code": "AMBIGUOUS_DATE", "column": "timestamp",
            "original": "99/99/9999 99:99",
            "action": "accept_with_locale:en-US"}])
        self.assertEqual(rows, [])
        self.assertEqual(audit.reason_counts["DECISION_NOT_APPLIED"], 1)

    def test_accept_timestamp_override(self):
        rows, _audit = run(
            "timestamp,vibration_mm_s\ngarbage,2.5\n",
            decisions=[{"row": 1, "code": "UNRECOGNIZED_TIMESTAMP",
                        "column": "timestamp", "original": "garbage",
                        "action": "accept_timestamp:2026-12-19T04:00:00Z"}])
        self.assertEqual(rows[0]["timestamp"], "2026-12-19T04:00:00Z")

    def test_accept_value_for_nulled_cell(self):
        rows, audit = run(
            "timestamp,vibration_mm_s\n"
            "2026-12-19T04:00:00Z,12 furlongs\n",
            decisions=[{"row": 1, "code": "UNKNOWN_UNIT",
                        "column": "vibration_mm_s",
                        "original": "12 furlongs",
                        "action": "accept_value:3.1"}])
        self.assertEqual(rows[0]["vibration_mm_s"], 3.1)
        self.assertEqual(audit.reason_counts["ADJUDICATED_VALUE"], 1)

    def test_confirm_quarantine_counts_as_applied(self):
        rows, audit = run(self.AMBIGUOUS, timezone=UTC, decisions=[{
            "row": 1, "code": "AMBIGUOUS_DATE", "column": "timestamp",
            "original": "03/04/2026 06:00",
            "action": "confirm_quarantine"}])
        self.assertEqual(rows, [])
        self.assertEqual(audit.counts["adjudications_applied"], 1)
        self.assertNotIn("DECISION_NOT_APPLIED", audit.reason_counts)

    def test_template_lists_quarantines_not_routine_repairs(self):
        _rows, audit = run(
            "timestamp,vibration (in/s)\n"
            "2026-12-19T04:00:00Z,0.10\n"
            "03/04/2026 06:00,0.11\n", timezone=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "decisions.json")
            count = write_template(audit.to_dict(Options()), path)
            document = json.loads(Path(path).read_text())
        self.assertEqual(count, 1)
        self.assertEqual(document["decisions"][0]["code"],
                         "AMBIGUOUS_DATE")
        self.assertIsNone(document["decisions"][0]["action"])


class FakeBroker:
    """Minimal MQTT broker: CONNACK, record PUBLISH, PUBACK QoS 1."""

    def __init__(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.published = []   # (topic, payload)
        self.connect_flags = None
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _read_packet(self, conn):
        first = conn.recv(1)
        if not first:
            return None, b""
        multiplier, length = 1, 0
        while True:
            byte = conn.recv(1)[0]
            length += (byte & 0x7F) * multiplier
            if not byte & 0x80:
                break
            multiplier *= 128
        body = b""
        while len(body) < length:
            body += conn.recv(length - len(body))
        return first[0], body

    def _serve(self):
        conn, _addr = self.server.accept()
        with conn:
            while True:
                packet_type, body = self._read_packet(conn)
                if packet_type is None:
                    return
                kind = packet_type & 0xF0
                if kind == 0x10:      # CONNECT
                    self.connect_flags = body[8]
                    conn.sendall(b"\x20\x02\x00\x00")
                elif kind == 0x30:    # PUBLISH
                    qos = (packet_type >> 1) & 0x3
                    topic_len = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + topic_len].decode()
                    rest = body[2 + topic_len:]
                    if qos:
                        packet_id = rest[:2]
                        rest = rest[2:]
                        conn.sendall(b"\x40\x02" + packet_id)
                    self.published.append((topic, rest))
                elif kind == 0xE0:    # DISCONNECT
                    return


class MqttOutput(unittest.TestCase):
    def test_json_mode_publishes_clean_quarantine_audit(self):
        broker = FakeBroker().start()
        publisher = MqttPublisher("127.0.0.1", port=broker.port).connect()
        sink = MqttSink(publisher, "plant/line3")
        sink.clean_row({"timestamp": "2026-12-19T04:00:00Z",
                        "vibration_mm_s": 2.5})
        sink.quarantine({"row": 2, "code": "AMBIGUOUS_DATE"})
        sink.audit_summary({"counts": {"data_rows": 2},
                            "reason_counts": {},
                            "reconciliation": {"holds": True},
                            "fatal": None})
        publisher.close()
        broker.thread.join(timeout=5)
        topics = [topic for topic, _payload in broker.published]
        self.assertEqual(topics, ["plant/line3/clean",
                                  "plant/line3/quarantine",
                                  "plant/line3/audit"])
        clean = json.loads(broker.published[0][1])
        self.assertEqual(clean["vibration_mm_s"], 2.5)

    def test_sparkplug_birth_then_data(self):
        broker = FakeBroker().start()
        publisher = MqttPublisher("127.0.0.1", port=broker.port).connect()
        sink = MqttSink(publisher, "unused", mode="sparkplug",
                        group="Plant", node="line3")
        row = {"timestamp": "2026-12-19T04:00:00Z",
               "vibration_mm_s": 2.5, "status": "RUNNING",
               "temp_degc": None}
        sink.clean_row(row)
        sink.clean_row(row)
        publisher.close()
        broker.thread.join(timeout=5)
        topics = [topic for topic, _payload in broker.published]
        self.assertEqual(topics, ["spBv1.0/Plant/NBIRTH/line3",
                                  "spBv1.0/Plant/NDATA/line3",
                                  "spBv1.0/Plant/NDATA/line3"])
        birth = broker.published[0][1]
        self.assertIn(b"bdSeq", birth)
        self.assertIn(b"vibration_mm_s", birth)

    def test_sparkplug_payload_encodes_double_metric(self):
        payload = sparkplug_payload(
            {"timestamp": "2026-12-19T04:00:00Z", "v": 2.5}, seq=7)
        self.assertIn(b"v", payload)
        self.assertIn(struct.pack("<d", 2.5), payload)

    def test_cli_mqtt_end_to_end(self):
        broker = FakeBroker().start()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "in.csv").write_text(
                "timestamp,vibration_mm_s\n"
                "2026-12-19T04:00:00Z,2.5\n"
                "03/04/2026 06:00,2.6\n")
            result = subprocess.run(
                [sys.executable, "-m", "telemetry_autopsy", "in.csv",
                 "--out", "clean.jsonl", "--audit", "audit.json",
                 "--mqtt-host", "127.0.0.1",
                 "--mqtt-port", str(broker.port),
                 "--mqtt-prefix", "plant/line3"],
                cwd=directory, capture_output=True, text=True,
                env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"})
            self.assertEqual(result.returncode, 0, result.stderr)
        broker.thread.join(timeout=5)
        topics = [topic for topic, _payload in broker.published]
        self.assertEqual(topics, ["plant/line3/clean",
                                  "plant/line3/quarantine",
                                  "plant/line3/audit"])


if __name__ == "__main__":
    unittest.main()
