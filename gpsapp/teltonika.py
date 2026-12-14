"""
Teltonika FMB920 Codec 8 / Codec 8 Extended binary protocol decoder and encoder.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from typing import Any


CODEC_8 = 0x08
CODEC_8E = 0x8E


@dataclass
class AVLRecord:
    timestamp: datetime
    priority: int
    longitude: float
    latitude: float
    altitude: int
    angle: int
    satellites: int
    speed: int
    event_io_id: int
    io_data: dict[str, Any] = field(default_factory=dict)

    @property
    def ignition(self) -> bool:
        return bool(self.io_data.get('239', 0))

    @property
    def external_voltage(self) -> float | None:
        raw = self.io_data.get('66')
        return round(raw / 1000.0, 2) if isinstance(raw, (int, float)) else None

    @property
    def battery_voltage(self) -> float | None:
        raw = self.io_data.get('67')
        return round(raw / 1000.0, 2) if isinstance(raw, (int, float)) else None


def crc16_ibm(data: bytes) -> int:
    """Compute Teltonika CRC-16/IBM (polynomial 0xA001, init 0x0000)."""
    crc = 0x0000
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def parse_imei_packet(data: bytes) -> str:
    """Decode Teltonika IMEI handshake packet: 2-byte length + ASCII IMEI."""
    if len(data) < 3:
        raise ValueError("IMEI packet too short")
    imei_len = struct.unpack('>H', data[:2])[0]
    if len(data) < 2 + imei_len:
        raise ValueError("Incomplete IMEI packet")
    return data[2:2 + imei_len].decode('ascii', errors='strict')


def _read_io_group(buf: memoryview, offset: int, count_fmt: str, id_fmt: str, val_fmt: str | None) -> tuple[dict[str, Any], int]:
    count_size = struct.calcsize(count_fmt)
    id_size = struct.calcsize(id_fmt)
    count = struct.unpack_from(count_fmt, buf, offset)[0]
    offset += count_size
    values: dict[str, Any] = {}
    for _ in range(count):
        io_id = struct.unpack_from(id_fmt, buf, offset)[0]
        offset += id_size
        if val_fmt is not None:
            val = struct.unpack_from(val_fmt, buf, offset)[0]
            offset += struct.calcsize(val_fmt)
        else:
            val_len = struct.unpack_from('>H', buf, offset)[0]
            offset += 2
            val = bytes(buf[offset:offset + val_len]).hex()
            offset += val_len
        values[str(io_id)] = val
    return values, offset


def parse_avl_packet(packet: bytes) -> list[AVLRecord]:
    """
    Decode a full Teltonika Codec 8 or Codec 8 Extended TCP packet.

    Packet layout:
      [4B preamble=0][4B data_len][1B codec_id][1B count_1]
      [AVL records...]
      [1B count_2][4B crc16]
    """
    if len(packet) < 15:
        raise ValueError("AVL packet too short")

    preamble, data_len = struct.unpack('>II', packet[:8])
    if preamble != 0:
        raise ValueError(f"Invalid preamble: {preamble:#x}")

    expected_total = 8 + data_len + 4
    if len(packet) < expected_total:
        raise ValueError(f"Incomplete AVL packet: got {len(packet)}, expected {expected_total}")

    payload = memoryview(packet)[8:8 + data_len]
    received_crc = struct.unpack('>I', packet[8 + data_len:expected_total])[0]
    computed_crc = crc16_ibm(bytes(payload))
    if received_crc != computed_crc:
        raise ValueError(f"CRC mismatch: received {received_crc:#06x}, computed {computed_crc:#06x}")

    codec_id = payload[0]
    if codec_id not in (CODEC_8, CODEC_8E):
        raise ValueError(f"Unsupported Teltonika codec: {codec_id:#x}")

    record_count_1 = payload[1]
    offset = 2
    records: list[AVLRecord] = []

    for _ in range(record_count_1):
        ts_ms, priority = struct.unpack_from('>QB', payload, offset)
        offset += 9
        lon_raw, lat_raw, altitude, angle, satellites, speed = struct.unpack_from('>iihHBH', payload, offset)
        offset += 15

        if codec_id == CODEC_8:
            event_io_id, _total_io = struct.unpack_from('>BB', payload, offset)
            offset += 2
            count_fmt, id_fmt = '>B', '>B'
        else:
            event_io_id, _total_io = struct.unpack_from('>HH', payload, offset)
            offset += 4
            count_fmt, id_fmt = '>H', '>H'

        io_data: dict[str, Any] = {}
        for val_fmt in ('>B', '>H', '>I', '>Q'):
            group_vals, offset = _read_io_group(payload, offset, count_fmt, id_fmt, val_fmt)
            io_data.update(group_vals)

        if codec_id == CODEC_8E:
            var_vals, offset = _read_io_group(payload, offset, count_fmt, id_fmt, None)
            io_data.update(var_vals)

        records.append(
            AVLRecord(
                timestamp=datetime.fromtimestamp(ts_ms / 1000.0, tz=dt_timezone.utc),
                priority=priority,
                longitude=lon_raw / 10_000_000.0,
                latitude=lat_raw / 10_000_000.0,
                altitude=altitude,
                angle=angle,
                satellites=satellites,
                speed=speed,
                event_io_id=event_io_id,
                io_data=io_data,
            )
        )

    record_count_2 = payload[offset]
    if record_count_2 != record_count_1:
        raise ValueError(f"Record count mismatch: {record_count_1} != {record_count_2}")

    return records


def build_codec8_packet(records: list[AVLRecord]) -> bytes:
    """Build a valid Codec 8 binary packet (used by the FMB920 simulator and tests)."""
    body = bytearray()
    body.append(CODEC_8)
    body.append(len(records))

    for rec in records:
        ts_ms = int(rec.timestamp.timestamp() * 1000)
        body.extend(struct.pack('>QB', ts_ms, rec.priority))
        body.extend(
            struct.pack(
                '>iihHBH',
                int(round(rec.longitude * 10_000_000)),
                int(round(rec.latitude * 10_000_000)),
                rec.altitude,
                rec.angle,
                rec.satellites,
                rec.speed,
            )
        )

        io_1b: list[tuple[int, int]] = []
        io_2b: list[tuple[int, int]] = []
        io_4b: list[tuple[int, int]] = []
        io_8b: list[tuple[int, int]] = []

        for k, v in rec.io_data.items():
            io_id = int(k)
            val = int(v)
            if val <= 0xFF:
                io_1b.append((io_id, val))
            elif val <= 0xFFFF:
                io_2b.append((io_id, val))
            elif val <= 0xFFFFFFFF:
                io_4b.append((io_id, val))
            else:
                io_8b.append((io_id, val))

        total_io = len(io_1b) + len(io_2b) + len(io_4b) + len(io_8b)
        body.extend(struct.pack('>BB', rec.event_io_id, total_io))

        for group, fmt in ((io_1b, '>BB'), (io_2b, '>BH'), (io_4b, '>BI'), (io_8b, '>BQ')):
            body.append(len(group))
            for io_id, val in group:
                body.extend(struct.pack(fmt, io_id, val))

    body.append(len(records))
    crc = crc16_ibm(bytes(body))
    return struct.pack('>II', 0, len(body)) + bytes(body) + struct.pack('>I', crc)
