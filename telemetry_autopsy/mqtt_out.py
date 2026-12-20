"""MQTT publish output, standard library only.

A minimal MQTT 3.1.1 publish client (CONNECT, PUBLISH QoS 0/1,
DISCONNECT, optional TLS, optional last will) plus a Sparkplug B
payload encoder using the Eclipse Tahu field numbers: Payload
timestamp=1, metrics=2, seq=3; Metric name=1, timestamp=3, datatype=4,
is_null=7, int_value=10, long_value=11, double_value=13,
boolean_value=14, string_value=15.  Datatypes: Int32=3, Int64=4,
Double=10, Boolean=11, String=12.

Credentials come from the MQTT_USERNAME and MQTT_PASSWORD environment
variables, never from command-line arguments or profile files.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import ssl
import threading
import time
import struct
from datetime import datetime, timezone


class MqttError(Exception):
    pass


CONNACK_CODES = {
    1: "unacceptable protocol version",
    2: "client identifier rejected",
    3: "broker unavailable",
    4: "bad username or password",
    5: "not authorized",
}


def validate_topic(topic: str) -> None:
    if not topic or "+" in topic or "#" in topic or "\x00" in topic:
        raise MqttError(f"invalid publish topic {topic!r}: publish "
                        "topics are concrete, never wildcards")
    if len(topic.encode("utf-8")) > 65535:
        raise MqttError("publish topic exceeds 65535 bytes")


def _encode_length(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length:
            byte |= 0x80
        out.append(byte)
        if not length:
            return bytes(out)


def _encode_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


class MqttPublisher:
    def __init__(self, host, port=1883, client_id="telemetry-autopsy",
                 use_tls=False, will_topic=None, will_payload=None,
                 timeout=10, keepalive=60, reconnect_attempts=5,
                 reconnect_base_delay=0.5):
        self.host, self.port = host, port
        self.client_id = client_id
        self.use_tls = use_tls
        self.will_topic, self.will_payload = will_topic, will_payload
        self.timeout = timeout
        self.sock = None
        self._packet_id = 0
        self.published = 0
        self.keepalive = keepalive
        self.reconnect_attempts = reconnect_attempts
        self.reconnect_base_delay = reconnect_base_delay
        self._last_send = 0.0
        self._lock = threading.Lock()
        self._subscriptions = {}
        self._listen_thread = None
        self._stop_listening = threading.Event()

    def connect(self):
        raw = socket.create_connection((self.host, self.port),
                                       timeout=self.timeout)
        if self.use_tls:
            context = ssl.create_default_context(
                cafile=os.environ.get("MQTT_CAFILE") or None)
            raw = context.wrap_socket(raw, server_hostname=self.host)
        self.sock = raw
        flags = 0x02  # clean session
        payload = _encode_string(self.client_id)
        if self.will_topic:
            flags |= 0x04 | 0x08  # will present, will QoS 1... 0x08 is QoS1
            payload += _encode_string(self.will_topic)
            will = self.will_payload or b""
            payload += struct.pack("!H", len(will)) + will
        username = os.environ.get("MQTT_USERNAME")
        password = os.environ.get("MQTT_PASSWORD")
        if username:
            flags |= 0x80
            payload += _encode_string(username)
            if password:
                flags |= 0x40
                payload += _encode_string(password)
        variable = _encode_string("MQTT") + bytes([4, flags]) \
            + struct.pack("!H", self.keepalive)
        packet = bytes([0x10]) + _encode_length(len(variable)
                                                + len(payload)) \
            + variable + payload
        self.sock.sendall(packet)
        self._last_send = time.monotonic()
        response = self._read_packet()
        if not response or response[0] != 0x20 or len(response) < 3:
            raise MqttError(
                f"broker sent no valid CONNACK: {response!r}")
        if response[2] != 0:
            raise MqttError(
                "broker refused connection: "
                + CONNACK_CODES.get(response[2],
                                    f"return code {response[2]}"))
        return self

    def reconnect(self):
        """Reconnect with exponential backoff; raises after attempts."""
        delay = self.reconnect_base_delay
        last_error = None
        for _attempt in range(self.reconnect_attempts):
            try:
                if self.sock is not None:
                    try:
                        self.sock.close()
                    except OSError:
                        pass
                    self.sock = None
                return self.connect()
            except (MqttError, OSError) as exc:
                last_error = exc
                time.sleep(delay)
                delay = min(delay * 2, 30)
        raise MqttError(f"reconnect failed after "
                        f"{self.reconnect_attempts} attempts: "
                        f"{last_error}")

    def _read_exact(self, count):
        data = b""
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            if not chunk:
                raise MqttError("broker closed the connection")
            data += chunk
        return data

    def _read_packet(self):
        first = self._read_exact(1)
        multiplier, length = 1, 0
        while True:
            byte = self._read_exact(1)[0]
            length += (byte & 0x7F) * multiplier
            if not byte & 0x80:
                break
            multiplier *= 128
        return first + self._read_exact(length) if length else first

    def _send(self, packet: bytes):
        self.sock.sendall(packet)
        self._last_send = time.monotonic()

    def ping(self):
        self._send(b"\xc0\x00")

    def publish(self, topic: str, payload: bytes, qos: int = 1,
                retain: bool = False):
        validate_topic(topic)
        if self.sock is None:
            raise MqttError("publish before connect")
        with self._lock:
            if time.monotonic() - self._last_send > self.keepalive / 2:
                try:
                    self.ping()
                except OSError:
                    self.reconnect()
            duplicate = False
            for attempt in range(2):
                header = 0x30 | (qos << 1) | (1 if retain else 0) \
                    | (0x08 if duplicate else 0)
                variable = _encode_string(topic)
                packet_id = None
                if qos:
                    self._packet_id = (self._packet_id % 65535) + 1
                    packet_id = self._packet_id
                    variable += struct.pack("!H", packet_id)
                packet = bytes([header]) \
                    + _encode_length(len(variable) + len(payload)) \
                    + variable + payload
                try:
                    self._send(packet)
                    if qos == 1:
                        # Command publishes (rebirth) can interleave
                        # with PUBACK on the same socket; dispatch
                        # them and keep waiting for the ack.
                        while True:
                            response = self._read_packet()
                            if response and response[0] == 0x40:
                                break
                            if response and \
                                    (response[0] & 0xF0) == 0x30:
                                self._dispatch(response)
                                continue
                            raise MqttError(
                                f"no PUBACK for {topic}: {response!r}")
                    self.published += 1
                    return
                except (MqttError, OSError):
                    if attempt == 1:
                        raise
                    # Broker may have died mid-publish.  Reconnect and
                    # republish once with the DUP flag set, per MQTT
                    # QoS 1 redelivery semantics.
                    self.reconnect()
                    duplicate = True

    def subscribe(self, topic: str, callback, qos: int = 1):
        if self.sock is None:
            raise MqttError("subscribe before connect")
        self._subscriptions[topic] = callback
        self._packet_id = (self._packet_id % 65535) + 1
        variable = struct.pack("!H", self._packet_id) \
            + _encode_string(topic) + bytes([qos])
        self._send(bytes([0x82]) + _encode_length(len(variable))
                   + variable)
        response = self._read_packet()
        if not response or response[0] != 0x90:
            raise MqttError(f"no SUBACK for {topic}: {response!r}")
        if response[-1] == 0x80:
            raise MqttError(f"broker refused subscription to {topic}")

    def listen(self, duration: float | None = None,
               max_messages: int | None = None) -> int:
        """Dispatch incoming publishes to subscription callbacks."""
        received = 0
        deadline = time.monotonic() + duration if duration else None
        while not self._stop_listening.is_set():
            if max_messages is not None and received >= max_messages:
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.sock.settimeout(min(remaining, 1.0))
            try:
                packet = self._read_packet()
            except socket.timeout:
                if time.monotonic() - self._last_send \
                        > self.keepalive / 2:
                    self.ping()
                continue
            if not packet:
                continue
            kind = packet[0] & 0xF0
            if kind == 0xD0:      # PINGRESP
                continue
            if kind != 0x30:      # only PUBLISH is dispatched
                continue
            received += 1
            self._dispatch(packet)
        return received

    def _dispatch(self, packet):
        qos = (packet[0] >> 1) & 0x3
        body = packet[1:]
        topic_len = struct.unpack("!H", body[:2])[0]
        topic = body[2:2 + topic_len].decode("utf-8", "replace")
        rest = body[2 + topic_len:]
        if qos:
            packet_id = rest[:2]
            rest = rest[2:]
            if qos == 1:
                self._send(b"\x40\x02" + packet_id)
        for pattern, callback in self._subscriptions.items():
            if _topic_matches(pattern, topic):
                callback(topic, rest)

    def stop_listening(self):
        self._stop_listening.set()

    def close(self):
        self._stop_listening.set()
        if self.sock is not None:
            try:
                self.sock.sendall(b"\xe0\x00")
            finally:
                self.sock.close()
                self.sock = None


# --- Sparkplug B payload encoding -------------------------------------------

def _varint(value: int) -> bytes:
    out = bytearray()
    value &= (1 << 64) - 1
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _field_bytes(number: int, raw: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(raw)) + raw


UNITS = {"mm_s": "mm/s", "degc": "degC", "kpa": "kPa", "kw": "kW",
         "hz": "Hz", "m3_h": "m3/h", "mm": "mm", "kg": "kg",
         "nm": "Nm", "ohm": "ohm", "rpm": "rpm", "pct": "%",
         "a": "A", "v": "V"}


def _property_set(properties: dict) -> bytes:
    body = b""
    for key in properties:
        body += _field_bytes(1, key.encode("utf-8"))
    for value in properties.values():
        if isinstance(value, str):
            prop = _field_varint(1, 12) + _field_bytes(
                8, value.encode("utf-8"))
        elif isinstance(value, bool):
            prop = _field_varint(1, 11) + _field_varint(
                7, 1 if value else 0)
        elif isinstance(value, int):
            prop = _field_varint(1, 3) + _field_varint(
                3, value & 0xFFFFFFFF)
        else:
            prop = _field_varint(1, 10) + _varint((6 << 3) | 1) \
                + struct.pack("<d", float(value))
        body += _field_bytes(2, prop)
    return body


def _metric(name, value, timestamp_ms, alias=None, properties=None):
    body = b""
    if name is not None:
        body += _field_bytes(1, name.encode("utf-8"))
    if alias is not None:
        body += _field_varint(2, alias)
    body += _field_varint(3, timestamp_ms)
    if value is None:
        datatype, value_bytes = 12, b""
        body += _field_varint(4, datatype)
        body += _field_varint(7, 1)       # is_null
    elif isinstance(value, bool):
        body += _field_varint(4, 11)
        value_bytes = _field_varint(14, 1 if value else 0)
    elif isinstance(value, int) and -(2 ** 31) <= value < 2 ** 31:
        body += _field_varint(4, 3)       # Int32
        value_bytes = _field_varint(10, value & 0xFFFFFFFF)
    elif isinstance(value, int):
        body += _field_varint(4, 4)       # Int64
        value_bytes = _field_varint(11, value)
    elif isinstance(value, float):
        body += _field_varint(4, 10)      # Double
        value_bytes = _varint((13 << 3) | 1) + struct.pack("<d", value)
    else:
        body += _field_varint(4, 12)      # String
        value_bytes = _field_bytes(15, str(value).encode("utf-8"))
    if properties:
        body += _field_bytes(9, _property_set(properties))
    body += value_bytes
    return body


def _template_metric(name, row, timestamp_ms, definition):
    """Sparkplug Template definition (birth) or instance (data)."""
    template = _field_bytes(1, b"1.0")  # version
    for member, value in row.items():
        if member == "timestamp":
            continue
        template += _field_bytes(2, _metric(
            member, None if definition else value, timestamp_ms))
    if not definition:
        template += _field_bytes(4, name.encode("utf-8"))
    body = _field_bytes(1, name.encode("utf-8"))
    body += _field_varint(3, timestamp_ms)
    body += _field_varint(4, 19)          # Template datatype
    body += _field_bytes(18, template)    # template_value
    return body


def sparkplug_payload(row: dict, seq: int, bd_seq: int | None = None,
                      aliases: dict | None = None,
                      alias_only: bool = False,
                      with_properties: bool = False,
                      template_name: str | None = None,
                      template_definition: bool = False):
    stamp = row.get("timestamp")
    try:
        instant = datetime.fromisoformat(
            str(stamp).replace("Z", "+00:00"))
        timestamp_ms = int(instant.timestamp() * 1000)
    except (ValueError, TypeError):
        timestamp_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    payload = _field_varint(1, timestamp_ms)
    if bd_seq is not None:
        payload += _field_bytes(
            2, _metric("bdSeq", bd_seq, timestamp_ms))
    for name, value in row.items():
        if name == "timestamp":
            continue
        alias = aliases.get(name) if aliases else None
        properties = None
        if with_properties:
            properties = {"Quality": 192 if value is not None else 0}
            suffix = name.rsplit("_", 1)[-1]
            unit = UNITS.get(suffix) or UNITS.get(
                "_".join(name.rsplit("_", 2)[-2:]))
            if unit:
                properties["engUnit"] = unit
        payload += _field_bytes(2, _metric(
            None if alias_only else name, value, timestamp_ms,
            alias=alias, properties=properties))
    if template_name:
        payload += _field_bytes(2, _template_metric(
            template_name, row, timestamp_ms, template_definition))
    payload += _field_varint(3, seq % 256)
    return payload


class MqttSink:
    """Publish clean rows, quarantine findings, and the audit summary."""

    def __init__(self, publisher: MqttPublisher, prefix: str,
                 mode: str = "json", group: str = "TelemetryAutopsy",
                 node: str = "autopsy", device: str | None = None,
                 spool: Spool | None = None, bd_seq: int = 0,
                 template: bool = False):
        self.publisher = publisher
        self.prefix = prefix.rstrip("/")
        self.mode = mode
        self.group, self.node, self.device = group, node, device
        self.spool = spool
        self.seq = 0
        self.bd_seq = bd_seq
        self._born = False
        self._aliases = {}
        self._last_row = None
        self.template = template

    def _sparkplug_topic(self, kind):
        topic = f"spBv1.0/{self.group}/{kind}/{self.node}"
        if self.device and kind.startswith("D"):
            topic += f"/{self.device}"
        return topic

    def _publish(self, topic, payload, retain=False):
        try:
            self.publisher.publish(topic, payload, retain=retain)
            if self.spool is not None and self.spool.pending():
                self.spool.flush(self.publisher)
        except (MqttError, OSError):
            if self.spool is None:
                raise
            self.spool.enqueue(topic, payload, retain=retain)

    def birth(self, row: dict):
        self._aliases = {name: index + 1 for index, name in enumerate(
            key for key in row if key != "timestamp")}
        kind = "DBIRTH" if self.device else "NBIRTH"
        self._publish(
            self._sparkplug_topic(kind),
            sparkplug_payload(
                row, self.seq, bd_seq=self.bd_seq,
                aliases=self._aliases, with_properties=True,
                template_name="TelemetryRow" if self.template else None,
                template_definition=True))
        self.seq += 1
        self._born = True

    def handle_rebirth_command(self, topic: str, payload: bytes):
        """NCMD/DCMD carrying Node Control/Rebirth true republishes birth."""
        if b"Rebirth" in payload and self._last_row is not None:
            self.birth(self._last_row)

    def clean_row(self, row: dict):
        self._last_row = row
        if self.mode == "sparkplug":
            if not self._born:
                self.birth(row)
            kind = "DDATA" if self.device else "NDATA"
            self._publish(
                self._sparkplug_topic(kind),
                sparkplug_payload(
                    row, self.seq, aliases=self._aliases,
                    alias_only=True,
                    template_name="TelemetryRow" if self.template
                    else None))
            self.seq += 1
        else:
            self._publish(
                f"{self.prefix}/clean",
                json.dumps(row, ensure_ascii=False).encode("utf-8"))

    def quarantine(self, finding: dict):
        self._publish(
            f"{self.prefix}/quarantine",
            json.dumps(finding, ensure_ascii=False,
                       default=str).encode("utf-8"))

    def audit_summary(self, audit: dict):
        summary = {"counts": audit["counts"],
                   "reason_counts": audit["reason_counts"],
                   "reconciliation": audit["reconciliation"],
                   "fatal": audit["fatal"]}
        self._publish(
            f"{self.prefix}/audit",
            json.dumps(summary).encode("utf-8"), retain=True)


def _topic_matches(pattern: str, topic: str) -> bool:
    pattern_parts = pattern.split("/")
    topic_parts = topic.split("/")
    for index, part in enumerate(pattern_parts):
        if part == "#":
            return True
        if index >= len(topic_parts):
            return False
        if part != "+" and part != topic_parts[index]:
            return False
    return len(pattern_parts) == len(topic_parts)


class Spool:
    """SQLite offline queue: publishes survive a broker outage."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS spool "
            "(id INTEGER PRIMARY KEY, topic TEXT, payload BLOB, "
            "retain INTEGER)")
        self.db.commit()

    def enqueue(self, topic: str, payload: bytes, retain: bool = False):
        self.db.execute(
            "INSERT INTO spool (topic, payload, retain) VALUES (?, ?, ?)",
            (topic, payload, 1 if retain else 0))
        self.db.commit()

    def flush(self, publisher: MqttPublisher) -> int:
        rows = self.db.execute(
            "SELECT id, topic, payload, retain FROM spool ORDER BY id"
        ).fetchall()
        sent = 0
        for row_id, topic, payload, retain in rows:
            publisher.publish(topic, bytes(payload),
                              retain=bool(retain))
            self.db.execute("DELETE FROM spool WHERE id = ?", (row_id,))
            self.db.commit()
            sent += 1
        return sent

    def pending(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM spool").fetchone()[0]

    def close(self):
        self.db.close()
