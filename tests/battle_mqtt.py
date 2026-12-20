"""Battle test against a real Mosquitto broker.  Not a unit test:
run manually with `python3 tests/battle_mqtt.py`.  Requires mosquitto
and mosquitto_sub on PATH.  Exercises auth refusal, QoS 1 delivery,
retained audit, last will, broker kill/restart mid-run with spool,
10,000-row load, unicode, and Sparkplug B birth/data topics."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from telemetry_autopsy.mqtt_out import (MqttError, MqttPublisher,
                                        MqttSink, Spool)

PORT = 18883
results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(f"{'PASS' if condition else 'FAIL'}  {name}  {detail}")


def start_broker(directory, config_extra=""):
    config = Path(directory) / "mosquitto.conf"
    config.write_text(
        f"listener {PORT} 127.0.0.1\nallow_anonymous true\n"
        f"{config_extra}")
    proc = subprocess.Popen(
        ["mosquitto", "-c", str(config)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            import socket as _socket
            _socket.create_connection(("127.0.0.1", PORT),
                                      timeout=1).close()
            return proc
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("broker did not start")


def subscribe_capture(topic, seconds=3):
    proc = subprocess.Popen(
        ["mosquitto_sub", "-h", "127.0.0.1", "-p", str(PORT),
         "-t", topic, "-v", "-W", str(seconds)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return proc


def main():
    with tempfile.TemporaryDirectory() as tmp:
        broker = start_broker(tmp)

        # 1. JSON mode end to end through the real broker.
        capture = subscribe_capture("plant/line3/#", seconds=4)
        time.sleep(0.5)
        publisher = MqttPublisher("127.0.0.1", port=PORT).connect()
        sink = MqttSink(publisher, "plant/line3")
        sink.clean_row({"timestamp": "2026-12-19T04:00:00Z",
                        "vibration_mm_s": 2.5, "note": "bearing ΔT ok"})
        sink.quarantine({"row": 2, "code": "AMBIGUOUS_DATE"})
        sink.audit_summary({"counts": {"data_rows": 2},
                            "reason_counts": {},
                            "reconciliation": {"holds": True},
                            "fatal": None})
        publisher.close()
        out = capture.communicate(timeout=10)[0].decode("utf-8", "replace")
        check("json clean+quarantine+audit delivered",
              out.count("plant/line3/") == 3, f"{len(out.splitlines())} msgs")
        check("unicode payload intact", "ΔT" in out)

        # 2. Retained audit arrives for a late subscriber.
        late = subprocess.run(
            ["mosquitto_sub", "-h", "127.0.0.1", "-p", str(PORT),
             "-t", "plant/line3/audit", "-C", "1", "-W", "3"],
            capture_output=True, text=True)
        check("retained audit delivered late",
              '"holds": true' in late.stdout)

        # 3. Sparkplug B birth (names+aliases) then alias-only data.
        capture = subscribe_capture("spBv1.0/Plant/#", seconds=4)
        time.sleep(0.5)
        publisher = MqttPublisher("127.0.0.1", port=PORT).connect()
        sink = MqttSink(publisher, "unused", mode="sparkplug",
                        group="Plant", node="line3", device="compressor1")
        row = {"timestamp": "2026-12-19T04:00:00Z",
               "vibration_mm_s": 2.5, "temp_degc": None,
               "status": "RUNNING"}
        sink.clean_row(row)
        sink.clean_row(row)
        publisher.close()
        out = capture.communicate(timeout=10)[0].decode("utf-8", "replace")
        check("sparkplug DBIRTH then DDATA topics",
              "spBv1.0/Plant/DBIRTH/line3/compressor1" in out
              and out.count("spBv1.0/Plant/DDATA/line3/compressor1") == 2)

        # 4. Last will fires on ungraceful disconnect.
        capture = subscribe_capture("spBv1.0/Plant/NDEATH/#", seconds=4)
        time.sleep(0.5)
        publisher = MqttPublisher(
            "127.0.0.1", port=PORT,
            will_topic="spBv1.0/Plant/NDEATH/line3",
            will_payload=b"dead").connect()
        publisher.sock.close()  # ungraceful: no DISCONNECT packet
        publisher.sock = None
        out = capture.communicate(timeout=10)[0].decode("utf-8", "replace")
        check("last will delivered", "NDEATH" in out)

        # 5. Load: 10,000 QoS 1 rows.
        publisher = MqttPublisher("127.0.0.1", port=PORT).connect()
        sink = MqttSink(publisher, "plant/load")
        started = time.monotonic()
        for index in range(10000):
            sink.clean_row({"timestamp": "2026-12-19T04:00:00Z",
                            "vibration_mm_s": index / 1000})
        elapsed = time.monotonic() - started
        publisher.close()
        check("10,000 QoS1 rows published", publisher.published == 10000,
              f"{elapsed:.1f}s, {10000 / elapsed:.0f} msg/s")

        # 6. Broker killed mid-run: spool holds, restart flushes.
        spool = Spool(str(Path(tmp) / "spool.db"))
        publisher = MqttPublisher("127.0.0.1", port=PORT,
                                  reconnect_attempts=2,
                                  reconnect_base_delay=0.1).connect()
        sink = MqttSink(publisher, "plant/outage", spool=spool)
        sink.clean_row({"timestamp": "2026-12-19T04:00:00Z", "v": 1})
        broker.kill()
        broker.wait()
        time.sleep(0.3)
        for value in (2, 3, 4):
            sink.clean_row({"timestamp": "2026-12-19T04:00:00Z",
                            "v": value})
        check("outage rows spooled, not lost", spool.pending() == 3,
              f"pending={spool.pending()}")
        broker = start_broker(tmp)
        capture = subscribe_capture("plant/outage/clean", seconds=4)
        time.sleep(0.5)
        publisher.reconnect()
        sent = spool.flush(publisher)
        publisher.close()
        out = capture.communicate(timeout=10)[0].decode("utf-8", "replace")
        check("spool flushed after restart",
              sent == 3 and out.count("plant/outage/clean") == 3)
        spool.close()

        # 6b. Live ingest: CLI subscribes, processes JSON messages.
        ingest = subprocess.Popen(
            [sys.executable, "-m", "telemetry_autopsy", "ignored.csv",
             "--mqtt-host", "127.0.0.1", "--mqtt-port", str(PORT),
             "--mqtt-ingest-topic", "plant/live/telemetry",
             "--ingest-max-messages", "3", "--ingest-seconds", "15",
             "--out", str(Path(tmp) / "live.jsonl"),
             "--audit", str(Path(tmp) / "live-audit.json")],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        time.sleep(1.5)
        publisher = MqttPublisher("127.0.0.1", port=PORT).connect()
        for value in (2.5, 2.6, 2.7):
            publisher.publish(
                "plant/live/telemetry",
                json.dumps({"timestamp": "2026-12-19T04:00:00Z",
                            "vibration_mm_s": value}).encode())
        publisher.close()
        ingest_out, ingest_err = ingest.communicate(timeout=30)
        live_rows = Path(tmp, "live.jsonl").read_text().splitlines()
        check("live MQTT ingest processed 3 messages",
              ingest.returncode == 0 and len(live_rows) == 3,
              ingest_err.strip()[-120:])

        # 7. Auth refusal is a named error, not a hang.
        broker.kill(); broker.wait()
        passwd = Path(tmp) / "passwd"
        subprocess.run(["mosquitto_passwd", "-b", "-c", str(passwd),
                        "operator", "correct-horse"], check=True,
                       capture_output=True)
        Path(tmp).chmod(0o755)
        passwd.chmod(0o644)
        broker = start_broker(
            tmp, f"allow_anonymous false\npassword_file {passwd}\n")
        os.environ["MQTT_USERNAME"] = "operator"
        os.environ["MQTT_PASSWORD"] = "wrong"
        try:
            MqttPublisher("127.0.0.1", port=PORT).connect()
            check("bad password refused with named error", False)
        except MqttError as exc:
            check("bad password refused with named error",
                  "refused" in str(exc), str(exc))
        os.environ["MQTT_PASSWORD"] = "correct-horse"
        publisher = MqttPublisher("127.0.0.1", port=PORT).connect()
        publisher.publish("plant/auth/clean", b"{}")
        publisher.close()
        check("correct password publishes", True)
        del os.environ["MQTT_USERNAME"], os.environ["MQTT_PASSWORD"]

        # 8. TLS listener with a self-signed certificate.
        broker.kill(); broker.wait()
        cert = Path(tmp) / "cert.pem"
        key = Path(tmp) / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048",
             "-keyout", str(key), "-out", str(cert), "-days", "1",
             "-nodes", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, capture_output=True)
        cert.chmod(0o644); key.chmod(0o644)
        broker = start_broker(
            tmp, f"cafile {cert}\ncertfile {cert}\nkeyfile {key}\n")
        os.environ["MQTT_CAFILE"] = str(cert)
        publisher = MqttPublisher("127.0.0.1", port=PORT,
                                  use_tls=True).connect()
        publisher.publish("plant/tls/clean", b"{}")
        publisher.close()
        del os.environ["MQTT_CAFILE"]
        check("TLS publish with pinned CA", True)

        broker.kill(); broker.wait()

    failed = [name for name, ok, _d in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} battle "
          "checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
