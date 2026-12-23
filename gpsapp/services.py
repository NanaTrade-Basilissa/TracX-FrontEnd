"""
Shared telemetry ingestion service and background Teltonika TCP server launcher.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import close_old_connections
from django.utils import timezone

from gpsapp.models import Alert, Geofence, MaintenanceRecord, TelemetryRecord, Vehicle
from gpsapp.teltonika import AVLRecord, parse_avl_packet, parse_imei_packet

logger = logging.getLogger(__name__)

_listener_started = False
_listener_lock = threading.Lock()


def save_avl_records(vehicle: Vehicle, records: list[AVLRecord]) -> int:
    """Persist decoded AVL records, update cached vehicle telemetry, and emit alerts."""
    if not records:
        return 0

    latest = max(records, key=lambda r: r.timestamp)
    to_create = [
        TelemetryRecord(
            vehicle=vehicle,
            timestamp=rec.timestamp,
            latitude=rec.latitude,
            longitude=rec.longitude,
            altitude=rec.altitude,
            angle=rec.angle,
            satellites=rec.satellites,
            speed=rec.speed,
            ignition=rec.ignition,
            battery_voltage=rec.battery_voltage,
            external_voltage=rec.external_voltage,
            priority=rec.priority,
            io_data=rec.io_data,
        )
        for rec in records
    ]
    TelemetryRecord.objects.bulk_create(to_create)

    vehicle.last_latitude = latest.latitude
    vehicle.last_longitude = latest.longitude
    vehicle.last_speed = latest.speed
    vehicle.last_angle = latest.angle
    vehicle.last_satellites = latest.satellites
    vehicle.ignition = latest.ignition
    if latest.battery_voltage is not None:
        vehicle.battery_voltage = latest.battery_voltage
    if latest.external_voltage is not None:
        vehicle.external_voltage = latest.external_voltage
    vehicle.last_seen = timezone.now()
    if not vehicle.last_location_name:
        vehicle.last_location_name = f"{latest.latitude:.5f}, {latest.longitude:.5f}"
    vehicle.save(
        update_fields=[
            'last_latitude',
            'last_longitude',
            'last_speed',
            'last_angle',
            'last_satellites',
            'ignition',
            'battery_voltage',
            'external_voltage',
            'last_seen',
            'last_location_name',
        ]
    )

    if latest.speed > 80:
        recent_overspeed = Alert.objects.filter(
            vehicle=vehicle,
            alert_type='overspeed',
            created_at__gte=timezone.now() - timedelta(minutes=2),
        ).exists()
        if not recent_overspeed:
            Alert.objects.create(
                vehicle=vehicle,
                alert_type='overspeed',
                message=f"{vehicle.plate_number} exceeded 80 km/h ({latest.speed} km/h)",
                latitude=latest.latitude,
                longitude=latest.longitude,
            )

    return len(records)


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionResetError("Client closed connection")
        buf.extend(chunk)
    return bytes(buf)


def handle_teltonika_client(
    conn: socket.socket,
    addr: tuple[str, int],
    auto_register: bool = True,
    stdout=None,
) -> None:
    """Handle one Teltonika FMB920 TCP session (IMEI handshake + Codec 8/8E loop)."""
    out = stdout or sys.stdout
    close_old_connections()
    conn.settimeout(120)
    imei = "unknown"
    try:
        header = _recv_exact(conn, 2)
        imei_len = struct.unpack('>H', header)[0]
        if imei_len == 0 or imei_len > 32:
            conn.sendall(b'\x00')
            return
        imei_bytes = _recv_exact(conn, imei_len)
        imei = parse_imei_packet(header + imei_bytes)

        vehicle = Vehicle.objects.filter(imei=imei, is_active=True).first()
        if vehicle is None and auto_register:
            vehicle = Vehicle.objects.create(
                imei=imei,
                plate_number=f"FMB-{imei[-6:]}",
                name="Teltonika FMB920",
            )
            out.write(f"[AUTO-REGISTERED] {vehicle.plate_number} (IMEI: {imei})\n")

        if vehicle is None:
            out.write(f"[REJECTED] Unknown or inactive IMEI {imei} from {addr}\n")
            conn.sendall(b'\x00')
            return

        conn.sendall(b'\x01')
        out.write(f"[CONNECTED] {vehicle.plate_number} (IMEI: {imei}) from {addr}\n")

        while True:
            preamble_and_len = _recv_exact(conn, 8)
            _preamble, data_len = struct.unpack('>II', preamble_and_len)
            if data_len > 65535:
                raise ValueError(f"Packet too large: {data_len}")
            body_and_crc = _recv_exact(conn, data_len + 4)
            records = parse_avl_packet(preamble_and_len + body_and_crc)
            saved = save_avl_records(vehicle, records)
            conn.sendall(struct.pack('>I', saved))
            out.write(
                f"[DATA] {vehicle.plate_number}: saved {saved} record(s) "
                f"(speed={records[-1].speed} km/h, lat={records[-1].latitude:.5f}, lon={records[-1].longitude:.5f})\n"
            )
    except (ConnectionResetError, TimeoutError, EOFError):
        out.write(f"[DISCONNECTED] IMEI {imei} ({addr})\n")
    except Exception as exc:
        out.write(f"[ERROR] IMEI {imei} ({addr}): {exc}\n")
    finally:
        close_old_connections()
        conn.close()


def start_teltonika_listener_background(host: str = '0.0.0.0', port: int = 5027, auto_register: bool = True) -> bool:
    """Start the Teltonika TCP server in a daemon thread once per process."""
    global _listener_started
    with _listener_lock:
        if _listener_started:
            return False
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((host, port))
        except OSError as exc:
            logger.warning("Could not bind Teltonika TCP port %s:%s (%s)", host, port, exc)
            srv.close()
            return False
        srv.listen(64)
        _listener_started = True

        def _accept_loop():
            print(f"[Teltonika TCP] Listening directly on {host}:{port} (auto_register={auto_register})")
            while True:
                try:
                    conn, addr = srv.accept()
                    t = threading.Thread(
                        target=handle_teltonika_client,
                        args=(conn, addr, auto_register),
                        daemon=True,
                    )
                    t.start()
                except Exception as exc:
                    logger.error("Teltonika accept loop error: %s", exc)
                    break

        threading.Thread(target=_accept_loop, daemon=True).start()
        return True


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=dt_timezone.utc)
    except ValueError:
        return None


DEFAULT_OWN_SERVER_URL = 'https://nanatrade-tracx-production.up.railway.app'


def _own_server_url() -> str:
    return os.environ.get('OWN_SERVER_URL', DEFAULT_OWN_SERVER_URL).rstrip('/')


def _own_server_headers() -> dict[str, str]:
    headers = {'Content-Type': 'application/json'}
    api_key = os.environ.get('OWN_SERVER_API_KEY', '').strip()
    if api_key:
        headers['x-api-key'] = api_key
    return headers


def register_device_on_own_server(imei: str, name: str, device_type: str = 'teltonika') -> None:
    """Register a vehicle's IMEI on the Node.js own_server REST API."""
    base_url = _own_server_url()
    payload = json.dumps({'id': imei, 'name': name, 'type': device_type}).encode('utf-8')
    req = urllib.request.Request(
        f"{base_url}/api/devices",
        data=payload,
        headers=_own_server_headers(),
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=4):
            pass
    except Exception as exc:
        logger.debug("Could not register device %s on own_server: %s", imei, exc)


def delete_device_on_own_server(imei: str) -> None:
    """Remove a vehicle's IMEI from the Node.js own_server REST API."""
    base_url = _own_server_url()
    req = urllib.request.Request(
        f"{base_url}/api/devices/{imei}",
        headers=_own_server_headers(),
        method='DELETE',
    )
    try:
        with urllib.request.urlopen(req, timeout=4):
            pass
    except Exception as exc:
        logger.debug("Could not delete device %s on own_server: %s", imei, exc)


def fetch_device_from_own_server(imei: str) -> dict | None:
    """Fetch a single device's real state from own_server (/api/devices/:id)."""
    base_url = _own_server_url()
    req = urllib.request.Request(
        f"{base_url}/api/devices/{imei}",
        headers=_own_server_headers(),
        method='GET',
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return data.get('device')
    except Exception as exc:
        logger.debug("Could not fetch device %s from own_server: %s", imei, exc)
        return None


def send_tracking_ping_to_own_server(imei: str, payload: dict) -> bool:
    """Forward a location ping to the Node.js own_server REST API."""
    base_url = _own_server_url()
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        f"{base_url}/api/tracking/{imei}",
        data=body,
        headers=_own_server_headers(),
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        logger.debug("Could not send tracking ping for %s to own_server: %s", imei, exc)
        return False


def sync_from_own_server() -> int:
    """
    Pull live device telemetry from own_server (/api/devices)
    and update matching registered Vehicles in Django.
    """
    base_url = _own_server_url()
    req = urllib.request.Request(f"{base_url}/api/devices", headers=_own_server_headers(), method='GET')
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except Exception as exc:
        logger.debug("own_server sync skipped: %s", exc)
        return 0

    synced = 0
    for dev in data.get('devices', []):
        imei = str(dev.get('id', '')).strip()
        if not imei:
            continue
        vehicle = Vehicle.objects.filter(imei=imei, is_active=True).first()
        if vehicle is None:
            continue

        loc = dev.get('lastLocation') or {}
        tel = dev.get('telemetry') or {}
        lat = loc.get('lat')
        lng = loc.get('lng')

        seen_at = _parse_iso_dt(dev.get('lastSeenAt') or loc.get('seenAt'))
        updated_at = _parse_iso_dt(dev.get('updatedAt'))

        if lat is not None and lng is not None:
            vehicle.last_latitude = float(lat)
            vehicle.last_longitude = float(lng)
            vehicle.last_location_name = f"{float(lat):.5f}, {float(lng):.5f}"

        if loc.get('speed') is not None:
            vehicle.last_speed = float(loc['speed'])
        if loc.get('heading') is not None:
            vehicle.last_angle = int(loc['heading'])
        if tel.get('satellites') is not None:
            vehicle.last_satellites = int(tel['satellites'])
        if 'ignition' in tel:
            vehicle.ignition = bool(tel['ignition'])

        batt_mv = tel.get('batteryVoltageMv')
        ext_mv = tel.get('externalVoltageMv')
        if batt_mv is not None:
            vehicle.battery_voltage = round(float(batt_mv) / 1000.0, 2)
        if ext_mv is not None:
            vehicle.external_voltage = round(float(ext_mv) / 1000.0, 2)

        if dev.get('status') == 'online' and (seen_at or updated_at):
            vehicle.last_seen = seen_at or updated_at
        elif seen_at is not None:
            vehicle.last_seen = seen_at

        vehicle.save(
            update_fields=[
                'last_latitude',
                'last_longitude',
                'last_location_name',
                'last_speed',
                'last_angle',
                'last_satellites',
                'ignition',
                'battery_voltage',
                'external_voltage',
                'last_seen',
            ]
        )

        latest_rec = vehicle.telemetry_records.first()
        io_payload = tel.get('io')
        if lat is not None and lng is not None and seen_at is not None:
            if latest_rec is None or latest_rec.timestamp < seen_at:
                TelemetryRecord.objects.create(
                    vehicle=vehicle,
                    timestamp=seen_at,
                    latitude=float(lat),
                    longitude=float(lng),
                    angle=int(loc.get('heading') or 0),
                    satellites=int(tel.get('satellites') or 0),
                    speed=float(loc.get('speed') or 0),
                    ignition=bool(tel.get('ignition', False)),
                    battery_voltage=vehicle.battery_voltage,
                    external_voltage=vehicle.external_voltage,
                    priority=int(tel.get('priority') or 0),
                    io_data=io_payload or {},
                )
            elif io_payload and latest_rec.io_data != io_payload:
                latest_rec.io_data = io_payload
                latest_rec.satellites = int(tel.get('satellites') or 0)
                latest_rec.battery_voltage = vehicle.battery_voltage
                latest_rec.external_voltage = vehicle.external_voltage
                latest_rec.ignition = bool(tel.get('ignition', False))
                latest_rec.save(
                    update_fields=[
                        'io_data',
                        'satellites',
                        'battery_voltage',
                        'external_voltage',
                        'ignition',
                    ]
                )
        elif latest_rec is not None and io_payload and latest_rec.io_data != io_payload:
            latest_rec.io_data = io_payload
            latest_rec.satellites = int(tel.get('satellites') or 0)
            latest_rec.battery_voltage = vehicle.battery_voltage
            latest_rec.external_voltage = vehicle.external_voltage
            latest_rec.ignition = bool(tel.get('ignition', False))
            latest_rec.save(
                update_fields=[
                    'io_data',
                    'satellites',
                    'battery_voltage',
                    'external_voltage',
                    'ignition',
                ]
            )

        synced += 1

    evaluate_fleet_alerts()
    return synced


def _haversine_km_local(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    from math import atan2, cos, radians, sin, sqrt
    r = 6371.0
    d_lat = radians(lat2 - lat1)
    d_lon = radians(lon2 - lon1)
    a = sin(d_lat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(d_lon / 2) ** 2
    return r * (2 * atan2(sqrt(a), sqrt(1 - a)))


def build_vehicle_segments(records: list[TelemetryRecord], stop_speed_kmh: float = 3.0, min_stop_mins: int = 2) -> dict:
    """
    Split chronological TelemetryRecord list into traveling segments and parking/stop segments.
    Returns {'traveling': [...], 'parking': [...]}.
    """
    if not records:
        return {'traveling': [], 'parking': []}

    traveling = []
    parking = []

    def is_moving(rec: TelemetryRecord) -> bool:
        return (rec.speed or 0.0) >= stop_speed_kmh

    cur_moving = is_moving(records[0])
    bucket = [records[0]]

    def flush_bucket(moving: bool, pts: list[TelemetryRecord]) -> None:
        if not pts:
            return
        first, last = pts[0], pts[-1]
        dur_secs = max(0, int((last.timestamp - first.timestamp).total_seconds()))
        dur_mins = dur_secs // 60
        if moving:
            dist = 0.0
            for i in range(1, len(pts)):
                dist += _haversine_km_local(pts[i - 1].latitude, pts[i - 1].longitude, pts[i].latitude, pts[i].longitude)
            speeds = [p.speed or 0.0 for p in pts]
            traveling.append({
                'start_time': first.timestamp.isoformat(),
                'end_time': last.timestamp.isoformat(),
                'duration_mins': dur_mins,
                'distance_km': round(dist, 2),
                'max_speed': round(max(speeds), 1),
                'avg_speed': round(sum(speeds) / len(speeds), 1),
                'start_lat': first.latitude,
                'start_lng': first.longitude,
                'end_lat': last.latitude,
                'end_lng': last.longitude,
                'start_coords': f"{first.latitude:.5f}, {first.longitude:.5f}",
                'end_coords': f"{last.latitude:.5f}, {last.longitude:.5f}",
                'points_count': len(pts),
            })
        else:
            if dur_mins >= min_stop_mins or len(pts) >= 2:
                parking.append({
                    'start_time': first.timestamp.isoformat(),
                    'end_time': last.timestamp.isoformat(),
                    'duration_mins': dur_mins,
                    'latitude': first.latitude,
                    'longitude': first.longitude,
                    'coords': f"{first.latitude:.5f}, {first.longitude:.5f}",
                    'ignition_on': any(p.ignition for p in pts),
                    'points_count': len(pts),
                })

    for rec in records[1:]:
        m = is_moving(rec)
        if m == cur_moving:
            bucket.append(rec)
        else:
            flush_bucket(cur_moving, bucket)
            cur_moving = m
            bucket = [rec]
    flush_bucket(cur_moving, bucket)

    return {'traveling': traveling, 'parking': parking}


def evaluate_fleet_alerts() -> int:
    """
    Evaluate real low-fuel, parking/stop, and maintenance-due/overdue conditions across active vehicles
    and emit Alert records (throttled while unresolved).
    """
    created = 0
    today = timezone.localdate()
    soon = today + timedelta(days=3)
    parking_threshold_mins = int(os.environ.get('PARKING_ALERT_MINUTES', '15'))

    for v in Vehicle.objects.filter(is_active=True):
        if v.fuel_level is not None and v.fuel_level <= 20:
            exists = Alert.objects.filter(
                vehicle=v,
                alert_type='low_fuel',
                is_resolved=False,
            ).exists()
            if not exists:
                Alert.objects.create(
                    vehicle=v,
                    alert_type='low_fuel',
                    message=f"{v.plate_number} fuel is low ({v.fuel_level}%)",
                    latitude=v.last_latitude,
                    longitude=v.last_longitude,
                )
                created += 1

        # Parking / prolonged stop detection
        recent = list(v.telemetry_records.order_by('-timestamp')[:30])
        if recent and (recent[0].speed or 0.0) < 3.0:
            stop_start = recent[0].timestamp
            for r in recent[1:]:
                if (r.speed or 0.0) < 3.0:
                    stop_start = r.timestamp
                else:
                    break
            stopped_mins = int((recent[0].timestamp - stop_start).total_seconds() // 60)
            if stopped_mins >= parking_threshold_mins:
                exists = Alert.objects.filter(
                    vehicle=v,
                    alert_type='parking_alert',
                    is_resolved=False,
                ).exists()
                if not exists:
                    loc_str = v.last_location_name or f"{recent[0].latitude:.5f}, {recent[0].longitude:.5f}"
                    Alert.objects.create(
                        vehicle=v,
                        alert_type='parking_alert',
                        message=f"{v.plate_number} stopped/parked for {stopped_mins} min at {loc_str}",
                        latitude=recent[0].latitude,
                        longitude=recent[0].longitude,
                    )
                    created += 1

    due_records = MaintenanceRecord.objects.select_related('vehicle').exclude(status='completed')
    for rec in due_records:
        is_overdue = rec.status == 'overdue' or (rec.due_date is not None and rec.due_date < today)
        is_due_soon = rec.due_date is not None and rec.due_date <= soon
        if is_overdue or is_due_soon:
            if is_overdue and rec.status != 'overdue':
                rec.status = 'overdue'
                rec.save(update_fields=['status'])
            exists = Alert.objects.filter(
                vehicle=rec.vehicle,
                alert_type='maintenance_due',
                is_resolved=False,
            ).exists()
            if not exists:
                label = "OVERDUE" if is_overdue else f"due {rec.due_date.isoformat()}"
                Alert.objects.create(
                    vehicle=rec.vehicle,
                    alert_type='maintenance_due',
                    message=f"{rec.vehicle.plate_number}: {rec.service_type} ({label})",
                    latitude=rec.vehicle.last_latitude,
                    longitude=rec.vehicle.last_longitude,
                )
                created += 1

    # Flag vehicles outside all active geofences
    active_geofences = list(Geofence.objects.filter(is_active=True))
    if active_geofences:
        for v in Vehicle.objects.filter(is_active=True):
            if v.last_latitude is None or v.last_longitude is None:
                continue
            inside_any = any(
                (_haversine_km_local(g.latitude, g.longitude, v.last_latitude, v.last_longitude) * 1000.0) <= g.radius_meters
                for g in active_geofences
            )
            if not inside_any:
                exists = Alert.objects.filter(
                    vehicle=v,
                    alert_type='geofence_exit',
                    is_resolved=False,
                ).exists()
                if not exists:
                    loc_str = v.last_location_name or f"{v.last_latitude:.5f}, {v.last_longitude:.5f}"
                    Alert.objects.create(
                        vehicle=v,
                        alert_type='geofence_exit',
                        message=f"{v.plate_number} is outside all geofences ({loc_str})",
                        latitude=v.last_latitude,
                        longitude=v.last_longitude,
                    )
                    created += 1
            else:
                Alert.objects.filter(
                    vehicle=v,
                    alert_type='geofence_exit',
                    is_resolved=False,
                ).update(is_resolved=True)

    return created
