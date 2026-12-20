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
import ssl
import struct
from datetime import datetime, timezone


class MqttError(Exception):
    pass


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
                 timeout=10):
        self.host, self.port = host, port
        self.client_id = client_id
        self.use_tls = use_tls
        self.will_topic, self.will_payload = will_topic, will_payload
        self.timeout = timeout
        self.sock = None
        self._packet_id = 0
        self.published = 0

    def connect(self):
        raw = socket.create_connection((self.host, self.port),
                                       timeout=self.timeout)
        if self.use_tls:
            raw = ssl.create_default_context().wrap_socket(
                raw, server_hostname=self.host)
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
            + struct.pack("!H", 60)
        packet = bytes([0x10]) + _encode_length(len(variable)
                                                + len(payload)) \
            + variable + payload
        self.sock.sendall(packet)
        response = self._read_packet()
        if not response or response[0] != 0x20 or len(response) < 3 \
                or response[2] != 0:
            raise MqttError(
                f"broker refused connection: {response!r}")
        return self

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

    def publish(self, topic: str, payload: bytes, qos: int = 1,
                retain: bool = False):
        if self.sock is None:
            raise MqttError("publish before connect")
        header = 0x30 | (qos << 1) | (1 if retain else 0)
        variable = _encode_string(topic)
        packet_id = None
        if qos:
            self._packet_id = (self._packet_id % 65535) + 1
            packet_id = self._packet_id
            variable += struct.pack("!H", packet_id)
        packet = bytes([header]) \
            + _encode_length(len(variable) + len(payload)) \
            + variable + payload
        self.sock.sendall(packet)
        if qos == 1:
            response = self._read_packet()
            if not response or response[0] != 0x40:
                raise MqttError(f"no PUBACK for {topic}: {response!r}")
        self.published += 1

    def close(self):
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


def _metric(name, value, timestamp_ms):
    body = _field_bytes(1, name.encode("utf-8"))
    body += _field_varint(3, timestamp_ms)
    if value is None:
        body += _field_varint(4, 12)      # String datatype, null value
        body += _field_varint(7, 1)       # is_null
    elif isinstance(value, bool):
        body += _field_varint(4, 11)
        body += _field_varint(14, 1 if value else 0)
    elif isinstance(value, int):
        if -(2 ** 31) <= value < 2 ** 31:
            body += _field_varint(4, 3)   # Int32
            body += _field_varint(10, value & 0xFFFFFFFF)
        else:
            body += _field_varint(4, 4)   # Int64
            body += _field_varint(11, value)
    elif isinstance(value, float):
        body += _field_varint(4, 10)      # Double
        body += _varint((13 << 3) | 1) + struct.pack("<d", value)
    else:
        body += _field_varint(4, 12)      # String
        body += _field_bytes(15, str(value).encode("utf-8"))
    return body


def sparkplug_payload(row: dict, seq: int, bd_seq: int | None = None):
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
        payload += _field_bytes(2, _metric(name, value, timestamp_ms))
    payload += _field_varint(3, seq % 256)
    return payload


class MqttSink:
    """Publish clean rows, quarantine findings, and the audit summary."""

    def __init__(self, publisher: MqttPublisher, prefix: str,
                 mode: str = "json", group: str = "TelemetryAutopsy",
                 node: str = "autopsy"):
        self.publisher = publisher
        self.prefix = prefix.rstrip("/")
        self.mode = mode
        self.group, self.node = group, node
        self.seq = 0
        self.bd_seq = 0
        self._born = False

    def _sparkplug_topic(self, kind):
        return f"spBv1.0/{self.group}/{kind}/{self.node}"

    def clean_row(self, row: dict):
        if self.mode == "sparkplug":
            if not self._born:
                self.publisher.publish(
                    self._sparkplug_topic("NBIRTH"),
                    sparkplug_payload(row, self.seq, bd_seq=self.bd_seq),
                    retain=False)
                self.seq += 1
                self._born = True
            self.publisher.publish(
                self._sparkplug_topic("NDATA"),
                sparkplug_payload(row, self.seq))
            self.seq += 1
        else:
            self.publisher.publish(
                f"{self.prefix}/clean",
                json.dumps(row, ensure_ascii=False).encode("utf-8"))

    def quarantine(self, finding: dict):
        self.publisher.publish(
            f"{self.prefix}/quarantine",
            json.dumps(finding, ensure_ascii=False,
                       default=str).encode("utf-8"))

    def audit_summary(self, audit: dict):
        summary = {"counts": audit["counts"],
                   "reason_counts": audit["reason_counts"],
                   "reconciliation": audit["reconciliation"],
                   "fatal": audit["fatal"]}
        self.publisher.publish(
            f"{self.prefix}/audit",
            json.dumps(summary).encode("utf-8"), retain=True)
