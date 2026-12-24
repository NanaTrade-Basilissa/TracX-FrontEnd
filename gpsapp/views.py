import csv
import json
import math
import os
import socket
import struct
import sys
from datetime import datetime, timezone as dt_timezone
from functools import wraps

from django.contrib.auth import authenticate, login, logout as auth_logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import Account, Alert, Geofence, MaintenanceRecord, TelemetryRecord, Vehicle
from .services import (
    build_vehicle_segments,
    delete_device_on_own_server,
    evaluate_fleet_alerts,
    fetch_device_from_own_server,
    register_device_on_own_server,
    save_avl_records,
    send_tracking_ping_to_own_server,
    sync_from_own_server,
)
from .teltonika import AVLRecord, build_codec8_packet


logger = None


def api_login_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'error': 'Authentication required.'}, status=401)
        return view_func(request, *args, **kwargs)
    return _wrapped


def _heading_label(angle: int) -> str:
    dirs = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW']
    idx = round((angle % 360) / 45) % 8
    return f"{dirs[idx]} ({angle}°)"


def _human_ago(dt) -> str:
    if not dt:
        return "Never"
    secs = max(0, int((timezone.now() - dt).total_seconds()))
    if secs < 60:
        return f"{secs} sec ago"
    mins = secs // 60
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours} hr ago"
    return f"{hours // 24} d ago"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _vehicle_distance_km(vehicle: Vehicle) -> float:
    pts = list(vehicle.telemetry_records.order_by('timestamp').values_list('latitude', 'longitude'))
    if len(pts) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(pts)):
        total += _haversine_km(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1])
    return round(total, 2)


@api_login_required
def api_live_vehicles(request):
    """Return live fleet telemetry, summary stats, alerts, and recent activity."""
    if 'test' not in sys.argv:
        sync_from_own_server()

    vehicles = Vehicle.objects.select_related('driver').filter(is_active=True)
    now = timezone.now()

    vehicle_list = []
    online_count = 0
    active_trips = 0
    speed_low = speed_mid = speed_high = 0
    distance_ranking = []

    for v in vehicles:
        online = v.is_online
        if online:
            online_count += 1
            if v.ignition or (v.last_speed or 0.0) > 0:
                active_trips += 1

        spd = round(v.last_speed or 0.0, 1)
        if spd <= 40:
            speed_low += 1
        elif spd <= 80:
            speed_mid += 1
        else:
            speed_high += 1

        dist_km = _vehicle_distance_km(v)
        distance_ranking.append({
            'plate_number': v.plate_number,
            'distance_km': dist_km,
        })

        secs_ago = int((now - v.last_seen).total_seconds()) if v.last_seen else None
        driver_name = v.driver.get_full_name() or v.driver.username if v.driver else "Unassigned"
        driver_phone = (v.driver.phone or '') if v.driver else ''
        driver_email = (v.driver.email or '') if v.driver else ''

        vehicle_list.append({
            'id': v.id,
            'plate_number': v.plate_number,
            'name': v.name,
            'imei': v.imei,
            'driver_id': v.driver_id,
            'driver': driver_name,
            'driver_phone': driver_phone,
            'driver_email': driver_email,
            'is_online': online,
            'latitude': v.last_latitude,
            'longitude': v.last_longitude,
            'speed': spd,
            'angle': v.last_angle,
            'heading_label': _heading_label(v.last_angle),
            'satellites': v.last_satellites,
            'ignition': v.ignition,
            'battery_voltage': v.external_voltage or v.battery_voltage,
            'internal_battery_voltage': v.battery_voltage,
            'fuel_level': v.fuel_level,
            'distance_km': dist_km,
            'location_name': v.last_location_name or (
                f"{v.last_latitude:.5f}, {v.last_longitude:.5f}"
                if v.last_latitude is not None and v.last_longitude is not None
                else "No GPS fix yet"
            ),
            'last_seen': v.last_seen.isoformat() if v.last_seen else None,
            'last_seen_ago': _human_ago(v.last_seen),
            'last_seen_seconds': secs_ago,
        })

    total = len(vehicle_list)
    total_drivers = Account.objects.filter(role='driver').count()
    distance_ranking.sort(key=lambda item: item['distance_km'], reverse=True)
    alerts_qs = Alert.objects.select_related('vehicle')[:10]
    alerts_data = [
        {
            'id': a.id,
            'alert_type': a.alert_type,
            'title': a.get_alert_type_display(),
            'message': a.message,
            'plate_number': a.vehicle.plate_number,
            'time_ago': _human_ago(a.created_at),
        }
        for a in alerts_qs
    ]

    recent_records = TelemetryRecord.objects.select_related('vehicle')[:10]
    activity_data = [
        {
            'plate_number': r.vehicle.plate_number,
            'speed': round(r.speed, 1),
            'ignition': r.ignition,
            'coords': f"{r.latitude:.4f}, {r.longitude:.4f}",
            'time_ago': _human_ago(r.timestamp),
        }
        for r in recent_records
    ]

    return JsonResponse({
        'server_time': now.isoformat(),
        'summary': {
            'total': total,
            'online': online_count,
            'offline': total - online_count,
            'total_drivers': total_drivers,
            'active_trips': active_trips,
            'speed_low': speed_low,
            'speed_mid': speed_mid,
            'speed_high': speed_high,
        },
        'top_vehicles': distance_ranking[:3],
        'vehicles': vehicle_list,
        'alerts': alerts_data,
        'activity': activity_data,
    })


@api_login_required
def api_vehicle_history(request, vehicle_id):
    """Return GPS breadcrumbs for a single vehicle: today's data if available, otherwise last active day."""
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    try:
        limit = max(10, min(1000, int(request.GET.get('limit', '300'))))
    except ValueError:
        limit = 300

    today = timezone.localdate()
    qs = vehicle.telemetry_records.all()
    today_qs = qs.filter(timestamp__date=today)
    if today_qs.exists():
        records = list(reversed(list(today_qs[:limit])))
        active_date = today.isoformat()
    else:
        latest = qs.first()
        if latest:
            last_day = timezone.localtime(latest.timestamp).date()
            records = list(reversed(list(qs.filter(timestamp__date=last_day)[:limit])))
            active_date = last_day.isoformat()
        else:
            records = []
            active_date = None

    segs = build_vehicle_segments(records)
    points = [
        {
            'latitude': r.latitude,
            'longitude': r.longitude,
            'speed': round(r.speed, 1),
            'angle': r.angle,
            'ignition': r.ignition,
            'timestamp': r.timestamp.isoformat(),
        }
        for r in records
    ]
    dist_km = 0.0
    for i in range(1, len(records)):
        dist_km += _haversine_km(
            records[i - 1].latitude, records[i - 1].longitude,
            records[i].latitude, records[i].longitude,
        )
    return JsonResponse({
        'vehicle': {
            'id': vehicle.id,
            'plate_number': vehicle.plate_number,
            'imei': vehicle.imei,
            'driver': vehicle.driver.get_full_name() or vehicle.driver.username if vehicle.driver else 'Unassigned',
        },
        'active_date': active_date,
        'start_point': points[0] if points else None,
        'end_point': points[-1] if points else None,
        'stops': segs['parking'],
        'distance_km': round(dist_km, 2),
        'points': points,
    })


@csrf_exempt
@require_POST
def api_ingest_telemetry(request):
    """
    Accept direct HTTP JSON telemetry updates from a tracker or gateway:
      POST /api/telemetry/ingest/
      {"imei": "352093081234561", "latitude": 5.6295, "longitude": -0.1168, "speed": 60, "angle": 45, "ignition": true}
    """
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    imei = str(payload.get('imei', '')).strip()
    if not imei:
        return JsonResponse({'error': 'imei is required'}, status=400)

    try:
        latitude = float(payload['latitude'])
        longitude = float(payload['longitude'])
    except (KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'Valid latitude and longitude are required'}, status=400)

    vehicle, created = Vehicle.objects.get_or_create(
        imei=imei,
        defaults={
            'plate_number': payload.get('plate_number') or f"FMB-{imei[-6:]}",
            'name': payload.get('name') or 'Teltonika FMB920',
        },
    )

    ts_raw = payload.get('timestamp')
    if ts_raw:
        try:
            ts = datetime.fromisoformat(str(ts_raw).replace('Z', '+00:00'))
        except ValueError:
            ts = timezone.now()
    else:
        ts = timezone.now()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt_timezone.utc)

    io_data = {}
    if 'ignition' in payload:
        io_data['239'] = 1 if payload['ignition'] else 0
    if payload.get('external_voltage') is not None:
        io_data['66'] = int(float(payload['external_voltage']) * 1000)
    if payload.get('battery_voltage') is not None:
        io_data['67'] = int(float(payload['battery_voltage']) * 1000)

    rec = AVLRecord(
        timestamp=ts,
        priority=int(payload.get('priority', 1)),
        longitude=longitude,
        latitude=latitude,
        altitude=int(payload.get('altitude', 0)),
        angle=int(payload.get('angle', 0)),
        satellites=int(payload.get('satellites', 0)),
        speed=int(round(float(payload.get('speed', 0)))),
        event_io_id=0,
        io_data=io_data,
    )
    save_avl_records(vehicle, [rec])

    return JsonResponse({
        'status': 'ok',
        'vehicle_id': vehicle.id,
        'plate_number': vehicle.plate_number,
        'created': created,
    }, status=201)


@api_login_required
@csrf_exempt
@require_POST
def api_create_vehicle(request):
    """Register a new vehicle and its Teltonika FMB920 IMEI from the dashboard/vehicles UI."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    plate_number = str(payload.get('plate_number', '')).strip().upper()
    name = str(payload.get('name', '')).strip()
    imei = str(payload.get('imei', '')).strip()
    fuel_raw = payload.get('fuel_level')
    raw_tracker_type = str(payload.get('tracker_type', 'teltonika')).strip().lower()
    tracker_type = 'sinotrack' if raw_tracker_type == 'sinotrack' else 'teltonika'
    default_name = 'SinoTrack GPS' if tracker_type == 'sinotrack' else 'Teltonika FMB920'

    if not plate_number:
        return JsonResponse({'error': 'Plate number is required.'}, status=400)
    if not imei or not imei.isdigit() or not (10 <= len(imei) <= 20):
        return JsonResponse({'error': 'Valid numeric IMEI / Device ID (10-20 digits) is required.'}, status=400)

    fuel_level = None
    if fuel_raw not in (None, ''):
        try:
            fuel_level = max(0, min(100, int(fuel_raw)))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Fuel level must be between 0 and 100.'}, status=400)

    try:
        vehicle = Vehicle.objects.create(
            plate_number=plate_number,
            name=name or default_name,
            imei=imei,
            fuel_level=fuel_level,
        )
    except IntegrityError:
        return JsonResponse({'error': 'A vehicle with this plate number or IMEI already exists.'}, status=409)

    if 'test' not in sys.argv:
        register_device_on_own_server(
            imei=vehicle.imei,
            name=vehicle.name or vehicle.plate_number,
            device_type=tracker_type,
        )

    teltonika_port = int(os.environ.get('TELTONIKA_PORT', '5027'))
    sinotrack_port = int(os.environ.get('SINOTRACK_PORT', '5013'))
    tcp_port = sinotrack_port if tracker_type == 'sinotrack' else teltonika_port
    protocol = 'H02 (SinoTrack TCP)' if tracker_type == 'sinotrack' else 'Codec 8 / Codec 8 Extended'
    return JsonResponse({
        'status': 'ok',
        'vehicle': {
            'id': vehicle.id,
            'plate_number': vehicle.plate_number,
            'name': vehicle.name,
            'imei': vehicle.imei,
            'fuel_level': vehicle.fuel_level,
            'tracker_type': tracker_type,
        },
        'connection_info': {
            'tcp_port': tcp_port,
            'protocol': protocol,
            'tracker_type': tracker_type,
            'send_period_sec': 15,
        },
    }, status=201)


@api_login_required
@csrf_exempt
@require_POST
def api_test_vehicle_ping(request, vehicle_id):
    """
    Check whether a real tracker with this IMEI/Device ID has actually sent
    live packets to the Railway server — never fabricates fake GPS data.
    """
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)

    if 'test' not in sys.argv:
        sync_from_own_server()

    live_dev = fetch_device_from_own_server(vehicle.imei)
    vehicle.refresh_from_db()

    has_live_data = bool(
        live_dev
        and (live_dev.get('lastSeenAt') or (live_dev.get('lastLocation') or {}).get('seenAt'))
    ) or (vehicle.last_seen is not None)

    if not has_live_data:
        return JsonResponse(
            {
                'connected': False,
                'is_online': False,
                'error': (
                    f'No live packets received yet from tracker ID {vehicle.imei}. '
                    'For SinoTrack, make sure you used the 10-digit ID from RCONF/sticker '
                    '(not the 15-digit IMEI), and verify SIM data and Railway server settings.'
                ),
            },
            status=404,
        )

    return JsonResponse({
        'status': 'ok',
        'connected': True,
        'is_online': vehicle.is_online,
        'via': 'live',
        'plate_number': vehicle.plate_number,
        'imei': vehicle.imei,
        'latitude': vehicle.last_latitude,
        'longitude': vehicle.last_longitude,
        'speed': round(vehicle.last_speed or 0.0, 1),
        'last_seen_ago': _human_ago(vehicle.last_seen),
    })


@api_login_required
def api_drivers(request):
    """Return real driver accounts and their assigned vehicles."""
    drivers = Account.objects.filter(role='driver').prefetch_related('vehicles')
    items = []
    for d in drivers:
        assigned = [v.plate_number for v in d.vehicles.all()]
        assigned_ids = [v.id for v in d.vehicles.all()]
        items.append({
            'id': d.id,
            'username': d.username,
            'first_name': d.first_name,
            'last_name': d.last_name,
            'full_name': d.get_full_name() or d.username,
            'phone': d.phone or '--',
            'email': d.email or '--',
            'status': d.status,
            'assigned_vehicles': assigned,
            'assigned_vehicle_id': assigned_ids[0] if assigned_ids else '',
            'is_active': d.is_active,
        })
    return JsonResponse({
        'summary': {
            'total': len(items),
            'approved': sum(1 for x in items if x['status'] == 'approved'),
            'pending': sum(1 for x in items if x['status'] == 'pending'),
            'suspended': sum(1 for x in items if x['status'] == 'suspended'),
        },
        'drivers': items,
    })


@api_login_required
def api_trips(request):
    """Return real vehicle trip summaries derived from recorded TelemetryRecord points, optionally filtered by start/end datetime."""
    if 'test' not in sys.argv:
        sync_from_own_server()

    from django.utils.dateparse import parse_datetime
    start_raw = (request.GET.get('start') or '').strip()
    end_raw = (request.GET.get('end') or '').strip()
    vehicle_filter = (request.GET.get('vehicle_id') or '').strip()

    def _parse_dt_param(val):
        if not val:
            return None
        dt = parse_datetime(val)
        if dt and timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt

    start_dt = _parse_dt_param(start_raw)
    end_dt = _parse_dt_param(end_raw)

    vehicles = Vehicle.objects.filter(is_active=True)
    if vehicle_filter.isdigit():
        vehicles = vehicles.filter(pk=int(vehicle_filter))

    trips = []
    total_distance = 0.0

    today = timezone.localdate()
    for v in vehicles:
        qs = v.telemetry_records.order_by('timestamp')
        if start_dt or end_dt:
            if start_dt:
                qs = qs.filter(timestamp__gte=start_dt)
            if end_dt:
                qs = qs.filter(timestamp__lte=end_dt)
            records = list(qs)
            active_date = None
        else:
            # Default: today's data if live/present today, otherwise last previous active day
            today_qs = qs.filter(timestamp__date=today)
            if today_qs.exists():
                records = list(today_qs)
                active_date = today.isoformat()
            else:
                latest = v.telemetry_records.order_by('-timestamp').first()
                if not latest:
                    continue
                last_day = timezone.localtime(latest.timestamp).date()
                records = list(qs.filter(timestamp__date=last_day))
                active_date = last_day.isoformat()
        if not records:
            continue
        dist = 0.0
        for i in range(1, len(records)):
            dist += _haversine_km(
                records[i - 1].latitude, records[i - 1].longitude,
                records[i].latitude, records[i].longitude,
            )
        dist = round(dist, 2)
        total_distance += dist
        speeds = [r.speed for r in records]
        first_r, last_r = records[0], records[-1]
        duration_mins = max(0, int((last_r.timestamp - first_r.timestamp).total_seconds() // 60))
        playback_records = records[-250:]
        segs = build_vehicle_segments(playback_records)
        trip_alarms = [
            {
                'type': a.alert_type,
                'title': a.get_alert_type_display(),
                'message': a.message,
                'lat': a.latitude,
                'lng': a.longitude,
                'timestamp': a.created_at.isoformat(),
            }
            for a in v.alerts.filter(
                latitude__isnull=False,
                longitude__isnull=False,
                created_at__gte=first_r.timestamp,
                created_at__lte=last_r.timestamp,
            )[:30]
        ]
        trips.append({
            'vehicle_id': v.id,
            'plate_number': v.plate_number,
            'name': v.name,
            'imei': v.imei,
            'driver': v.driver.get_full_name() or v.driver.username if v.driver else 'Unassigned',
            'driver_phone': (v.driver.phone or '') if v.driver else '',
            'status': 'Active' if v.is_online and (v.ignition or (v.last_speed or 0) > 0) else 'Completed',
            'points_count': len(records),
            'distance_km': dist,
            'max_speed': round(max(speeds), 1),
            'avg_speed': round(sum(speeds) / len(speeds), 1),
            'duration_mins': duration_mins,
            'start_time': first_r.timestamp.isoformat(),
            'end_time': last_r.timestamp.isoformat(),
            'active_date': active_date,
            'is_today': active_date == today.isoformat() if active_date else False,
            'start_lat': first_r.latitude,
            'start_lng': first_r.longitude,
            'end_lat': last_r.latitude,
            'end_lng': last_r.longitude,
            'start_coords': f"{first_r.latitude:.5f}, {first_r.longitude:.5f}",
            'end_coords': f"{last_r.latitude:.5f}, {last_r.longitude:.5f}",
            'stops': segs['parking'],
            'alarms': trip_alarms,
            'route': [[r.latitude, r.longitude] for r in playback_records],
            'points': [
                {
                    'lat': r.latitude,
                    'lng': r.longitude,
                    'speed': round(r.speed, 1),
                    'angle': r.angle,
                    'ignition': r.ignition,
                    'satellites': r.satellites,
                    'battery_voltage': r.battery_voltage,
                    'gsm_signal': (r.io_data or {}).get('21') or (r.io_data or {}).get('gsm_signal'),
                    'timestamp': r.timestamp.isoformat(),
                }
                for r in playback_records
            ],
        })

    return JsonResponse({
        'summary': {
            'total_trips': len(trips),
            'active_trips': sum(1 for t in trips if t['status'] == 'Active'),
            'total_distance_km': round(total_distance, 2),
        },
        'trips': trips,
    })


@api_login_required
def api_geofences(request):
    """Return all geofences, vehicles inside/outside each, and fleet geofence compliance status."""
    if 'test' not in sys.argv:
        sync_from_own_server()
    evaluate_fleet_alerts()

    geofences = list(Geofence.objects.all())
    vehicles = list(Vehicle.objects.filter(is_active=True).select_related('driver'))
    items = []
    vehicle_zones = {v.id: [] for v in vehicles}

    for g in geofences:
        inside = []
        outside = []
        for v in vehicles:
            if v.last_latitude is not None and v.last_longitude is not None:
                dist_m = _haversine_km(g.latitude, g.longitude, v.last_latitude, v.last_longitude) * 1000.0
                if dist_m <= g.radius_meters:
                    inside.append(v.plate_number)
                    if g.is_active:
                        vehicle_zones[v.id].append(g.name)
                else:
                    outside.append(v.plate_number)
            else:
                outside.append(v.plate_number)
        items.append({
            'id': g.id,
            'name': g.name,
            'latitude': g.latitude,
            'longitude': g.longitude,
            'radius_meters': g.radius_meters,
            'is_active': g.is_active,
            'vehicles_inside': inside,
            'vehicles_outside': outside,
            'created_at': g.created_at.isoformat(),
        })

    vehicle_status = []
    for v in vehicles:
        zones = vehicle_zones.get(v.id, [])
        has_fix = v.last_latitude is not None and v.last_longitude is not None
        is_inside = len(zones) > 0
        vehicle_status.append({
            'id': v.id,
            'plate_number': v.plate_number,
            'driver': (v.driver.get_full_name() or v.driver.username) if v.driver else 'Unassigned',
            'latitude': v.last_latitude,
            'longitude': v.last_longitude,
            'is_online': v.is_online,
            'has_fix': has_fix,
            'is_inside': is_inside,
            'status_label': 'Inside' if is_inside else ('Outside' if has_fix else 'No GPS Fix'),
            'inside_geofences': zones,
        })

    return JsonResponse({
        'count': len(items),
        'geofences': items,
        'vehicle_status': vehicle_status,
        'summary': {
            'inside_count': sum(1 for vs in vehicle_status if vs['is_inside']),
            'outside_count': sum(1 for vs in vehicle_status if vs['has_fix'] and not vs['is_inside']),
        },
    })


@api_login_required
@csrf_exempt
@require_POST
def api_create_geofence(request):
    """Create a new circular geofence."""
    try:
        payload = json.loads(request.body.decode('utf-8'))
        name = str(payload.get('name', '')).strip()
        lat = float(payload['latitude'])
        lon = float(payload['longitude'])
        radius = int(payload.get('radius_meters', 500))
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'Valid name, latitude, longitude, and radius_meters are required.'}, status=400)

    if not name:
        return JsonResponse({'error': 'Geofence name is required.'}, status=400)

    g = Geofence.objects.create(
        name=name,
        latitude=lat,
        longitude=lon,
        radius_meters=max(50, radius),
    )
    return JsonResponse({
        'status': 'ok',
        'geofence': {
            'id': g.id,
            'name': g.name,
            'latitude': g.latitude,
            'longitude': g.longitude,
            'radius_meters': g.radius_meters,
        },
    }, status=201)


@api_login_required
def api_alerts(request):
    """Return real alerts from the database (evaluating maintenance & fuel conditions)."""
    evaluate_fleet_alerts()
    alerts = Alert.objects.select_related('vehicle').all()[:100]
    items = [
        {
            'id': a.id,
            'plate_number': a.vehicle.plate_number,
            'imei': a.vehicle.imei,
            'alert_type': a.alert_type,
            'title': a.get_alert_type_display(),
            'message': a.message,
            'latitude': a.latitude,
            'longitude': a.longitude,
            'is_resolved': a.is_resolved,
            'time_ago': _human_ago(a.created_at),
            'created_at': a.created_at.isoformat(),
        }
        for a in alerts
    ]
    return JsonResponse({
        'summary': {
            'total': len(items),
            'unresolved': sum(1 for a in items if not a['is_resolved']),
            'resolved': sum(1 for a in items if a['is_resolved']),
            'overspeed': sum(1 for a in items if a['alert_type'] == 'overspeed'),
            'parking': sum(1 for a in items if a['alert_type'] == 'parking_alert'),
        },
        'alerts': items,
    })


@api_login_required
@csrf_exempt
@require_POST
def api_resolve_alert(request, alert_id):
    alert = get_object_or_404(Alert, pk=alert_id)
    alert.is_resolved = True
    alert.save(update_fields=['is_resolved'])
    return JsonResponse({'status': 'ok', 'id': alert.id})


def _collect_fleet_reports():
    """Compute overview, traveling, parking, daily mileage, and fuel reports across active vehicles."""
    vehicles = Vehicle.objects.filter(is_active=True).select_related('driver')
    rows = []
    traveling_report = []
    parking_report = []
    daily_mileage = []
    fuel_report = []
    total_distance = 0.0
    total_records = 0

    for v in vehicles:
        driver_name = (v.driver.get_full_name() or v.driver.username) if v.driver else 'Unassigned'
        records = list(v.telemetry_records.order_by('timestamp'))
        dist = 0.0
        by_day = {}
        for i, rec in enumerate(records):
            day_key = timezone.localtime(rec.timestamp).date().isoformat()
            bucket = by_day.setdefault(day_key, {'pts': [], 'dist': 0.0, 'max_speed': 0.0})
            bucket['pts'].append(rec)
            bucket['max_speed'] = max(bucket['max_speed'], rec.speed or 0.0)
            if i > 0:
                seg_km = _haversine_km(
                    records[i - 1].latitude, records[i - 1].longitude,
                    rec.latitude, rec.longitude,
                )
                dist += seg_km
                prev_day = timezone.localtime(records[i - 1].timestamp).date().isoformat()
                if prev_day == day_key:
                    bucket['dist'] += seg_km

        dist = round(dist, 2)
        rec_count = len(records)
        alert_count = v.alerts.count()
        total_distance += dist
        total_records += rec_count

        rows.append({
            'plate_number': v.plate_number,
            'imei': v.imei,
            'driver': driver_name,
            'status': 'Online' if v.is_online else 'Offline',
            'distance_km': dist,
            'records_count': rec_count,
            'alerts_count': alert_count,
            'last_speed': round(v.last_speed or 0.0, 1),
            'last_seen_ago': _human_ago(v.last_seen),
        })

        segs = build_vehicle_segments(records)
        for seg in segs['traveling']:
            traveling_report.append({
                'plate_number': v.plate_number,
                'driver': driver_name,
                **seg,
            })
        for stop in segs['parking']:
            parking_report.append({
                'plate_number': v.plate_number,
                'driver': driver_name,
                **stop,
            })

        for day_key, info in sorted(by_day.items(), reverse=True):
            daily_mileage.append({
                'date': day_key,
                'plate_number': v.plate_number,
                'driver': driver_name,
                'distance_km': round(info['dist'], 2),
                'points_count': len(info['pts']),
                'max_speed': round(info['max_speed'], 1),
            })

        est_liters = round(dist * 0.11, 1)  # ~11L/100km baseline estimate when tank sensor absent
        fuel_status = 'Critical' if (v.fuel_level is not None and v.fuel_level <= 20) else (
            'Low' if (v.fuel_level is not None and v.fuel_level <= 35) else (
                'Normal' if v.fuel_level is not None else 'No Sensor'
            )
        )
        fuel_report.append({
            'vehicle_id': v.id,
            'plate_number': v.plate_number,
            'driver': driver_name,
            'fuel_level': v.fuel_level,
            'fuel_status': fuel_status,
            'distance_km': dist,
            'estimated_consumption_l': est_liters,
            'external_voltage': v.external_voltage,
            'battery_voltage': v.battery_voltage,
        })

    traveling_report.sort(key=lambda x: x['start_time'], reverse=True)
    parking_report.sort(key=lambda x: x['start_time'], reverse=True)
    daily_mileage.sort(key=lambda x: (x['date'], x['plate_number']), reverse=True)

    return {
        'summary': {
            'total_vehicles': len(rows),
            'total_distance_km': round(total_distance, 2),
            'total_records': total_records,
            'total_alerts': Alert.objects.count(),
            'traveling_count': len(traveling_report),
            'parking_count': len(parking_report),
        },
        'vehicles': rows,
        'traveling_report': traveling_report,
        'parking_report': parking_report,
        'daily_mileage': daily_mileage,
        'fuel_report': fuel_report,
    }


@api_login_required
def api_reports(request):
    """Return real fleet summary and traveling, parking, daily mileage, and fuel reports."""
    if 'test' not in sys.argv:
        sync_from_own_server()
    return JsonResponse(_collect_fleet_reports())


@api_login_required
def api_maintenance(request):
    """Return real maintenance records."""
    records = MaintenanceRecord.objects.select_related('vehicle').all()
    items = [
        {
            'id': r.id,
            'vehicle_id': r.vehicle.id,
            'plate_number': r.vehicle.plate_number,
            'service_type': r.service_type,
            'due_date': r.due_date.isoformat() if r.due_date else '--',
            'status': r.status,
            'notes': r.notes,
        }
        for r in records
    ]
    return JsonResponse({
        'summary': {
            'total': len(items),
            'scheduled': sum(1 for x in items if x['status'] == 'scheduled'),
            'overdue': sum(1 for x in items if x['status'] == 'overdue'),
            'completed': sum(1 for x in items if x['status'] == 'completed'),
        },
        'records': items,
    })


@api_login_required
@csrf_exempt
@require_POST
def api_create_maintenance(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
        vehicle = get_object_or_404(Vehicle, pk=payload['vehicle_id'])
        service_type = str(payload.get('service_type', '')).strip()
        if not service_type:
            return JsonResponse({'error': 'service_type is required'}, status=400)
        due_date = payload.get('due_date') or None
        status = payload.get('status', 'scheduled')
        notes = str(payload.get('notes', '')).strip()
        rec = MaintenanceRecord.objects.create(
            vehicle=vehicle,
            service_type=service_type,
            due_date=due_date,
            status=status,
            notes=notes,
        )
        evaluate_fleet_alerts()
        return JsonResponse({'status': 'ok', 'id': rec.id}, status=201)
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError):
        return JsonResponse({'error': 'Invalid maintenance payload'}, status=400)


@api_login_required
def api_devices(request):
    """Return real FMB920 device telemetry synced from own_server."""
    if 'test' not in sys.argv:
        sync_from_own_server()

    vehicles = Vehicle.objects.filter(is_active=True)
    devices = []
    for v in vehicles:
        latest = v.telemetry_records.first()
        io = latest.io_data if latest and isinstance(latest.io_data, dict) else {}
        odometer_m = io.get('16')
        gsm_signal = io.get('21')
        devices.append({
            'id': v.id,
            'imei': v.imei,
            'plate_number': v.plate_number,
            'name': v.name,
            'is_online': v.is_online,
            'satellites': v.last_satellites,
            'battery_voltage': v.battery_voltage,
            'external_voltage': v.external_voltage,
            'ignition': v.ignition,
            'gsm_signal': gsm_signal,
            'odometer_km': round(odometer_m / 1000.0, 1) if isinstance(odometer_m, (int, float)) else None,
            'last_seen_ago': _human_ago(v.last_seen),
        })
    return JsonResponse({
        'summary': {
            'total': len(devices),
            'online': sum(1 for d in devices if d['is_online']),
            'offline': sum(1 for d in devices if not d['is_online']),
        },
        'devices': devices,
    })


@api_login_required
def api_users(request):
    """Return real Account users."""
    users = Account.objects.all().order_by('-date_joined')
    items = [
        {
            'id': u.id,
            'username': u.username,
            'first_name': u.first_name,
            'last_name': u.last_name,
            'full_name': u.get_full_name() or u.username,
            'email': u.email or '--',
            'phone': u.phone or '--',
            'role': u.role,
            'status': u.status,
            'is_active': u.is_active,
        }
        for u in users
    ]
    return JsonResponse({
        'summary': {
            'total': len(items),
            'admins': sum(1 for x in items if x['role'] == 'admin'),
            'drivers': sum(1 for x in items if x['role'] == 'driver'),
            'approved': sum(1 for x in items if x['status'] == 'approved'),
        },
        'users': items,
    })


@api_login_required
@csrf_exempt
@require_POST
def api_create_user(request):
    try:
        payload = json.loads(request.body.decode('utf-8'))
        username = str(payload.get('username', '')).strip()
        role = payload.get('role', 'driver')
        if role not in ('admin', 'driver'):
            role = 'driver'
        raw_password = str(payload.get('password', '')).strip()
        confirm_password = str(payload.get('confirm_password', '')).strip()

        if not username:
            return JsonResponse({'error': 'Username is required.'}, status=400)
        if Account.objects.filter(username=username).exists():
            return JsonResponse({'error': 'Username already exists.'}, status=409)

        if role == 'admin':
            if len(raw_password) < 6:
                return JsonResponse({'error': 'Admin password must be at least 6 characters.'}, status=400)
            if raw_password != confirm_password:
                return JsonResponse({'error': 'Admin passwords do not match.'}, status=400)
            password = raw_password
        else:
            if raw_password:
                if len(raw_password) < 6:
                    return JsonResponse({'error': 'Password must be at least 6 characters.'}, status=400)
                if confirm_password and raw_password != confirm_password:
                    return JsonResponse({'error': 'Passwords do not match.'}, status=400)
                password = raw_password
            else:
                password = 'Track@1234'

        user = Account.objects.create_user(
            username=username,
            password=password,
            first_name=str(payload.get('first_name', '')).strip(),
            last_name=str(payload.get('last_name', '')).strip(),
            email=str(payload.get('email', '')).strip(),
            phone=str(payload.get('phone', '')).strip(),
            role=role,
            status=payload.get('status', 'approved'),
            is_staff=(role == 'admin'),
            is_superuser=(role == 'admin'),
        )
        return JsonResponse({'status': 'ok', 'id': user.id, 'username': user.username}, status=201)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid user payload'}, status=400)


@csrf_exempt
@require_POST
def api_change_password(request):
    """Change password for the currently signed-in account."""
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Please sign in first to change your password.'}, status=401)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    current_pw = str(payload.get('current_password', ''))
    new_pw = str(payload.get('new_password', ''))
    confirm_pw = str(payload.get('confirm_password', ''))

    if not request.user.check_password(current_pw):
        return JsonResponse({'error': 'Current password is incorrect.'}, status=400)
    if len(new_pw) < 6:
        return JsonResponse({'error': 'New password must be at least 6 characters.'}, status=400)
    if new_pw != confirm_pw:
        return JsonResponse({'error': 'New passwords do not match.'}, status=400)

    request.user.set_password(new_pw)
    request.user.save(update_fields=['password'])
    update_session_auth_hash(request, request.user)
    return JsonResponse({'status': 'ok', 'message': 'Password updated successfully.'})


@api_login_required
@csrf_exempt
@require_POST
def api_update_fuel(request, vehicle_id):
    """Update a vehicle's fuel level percentage and trigger low-fuel alert if <= 20%."""
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    try:
        payload = json.loads(request.body.decode('utf-8'))
        fuel = max(0, min(100, int(payload['fuel_level'])))
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'Valid fuel_level (0-100) is required.'}, status=400)

    vehicle.fuel_level = fuel
    vehicle.save(update_fields=['fuel_level'])
    evaluate_fleet_alerts()
    return JsonResponse({'status': 'ok', 'plate_number': vehicle.plate_number, 'fuel_level': fuel})


@api_login_required
@csrf_exempt
@require_POST
def api_generate_report_alert(request):
    """Generate a live fleet report summary and emit a report_summary Alert."""
    if 'test' not in sys.argv:
        sync_from_own_server()
    evaluate_fleet_alerts()

    vehicles = list(Vehicle.objects.filter(is_active=True))
    if not vehicles:
        return JsonResponse({'error': 'No active vehicles to report on.'}, status=400)

    total_dist = sum(_vehicle_distance_km(v) for v in vehicles)
    online_count = sum(1 for v in vehicles if v.is_online)
    unresolved_alerts = Alert.objects.filter(is_resolved=False).count()

    summary_msg = (
        f"Fleet Report: {online_count}/{len(vehicles)} online, "
        f"{total_dist:.2f} km tracked, {unresolved_alerts} active alert(s)."
    )
    Alert.objects.create(
        vehicle=vehicles[0],
        alert_type='report_summary',
        message=summary_msg,
        latitude=vehicles[0].last_latitude,
        longitude=vehicles[0].last_longitude,
    )
    return JsonResponse({'status': 'ok', 'message': summary_msg}, status=201)


@api_login_required
def api_export_reports_csv(request):
    """Download a live CSV fleet report (overview, traveling, parking, mileage, or fuel)."""
    if 'test' not in sys.argv:
        sync_from_own_server()

    report_type = request.GET.get('type', 'overview').lower()
    data = _collect_fleet_reports()

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="t25_{report_type}_report.csv"'
    writer = csv.writer(response)

    if report_type == 'traveling':
        writer.writerow(['Vehicle', 'Driver', 'Start Time', 'End Time', 'Duration (min)', 'Distance (km)', 'Max Speed (km/h)', 'Avg Speed (km/h)', 'Start Coords', 'End Coords'])
        for r in data['traveling_report']:
            writer.writerow([r['plate_number'], r['driver'], r['start_time'], r['end_time'], r['duration_mins'], r['distance_km'], r['max_speed'], r['avg_speed'], r['start_coords'], r['end_coords']])
    elif report_type == 'parking':
        writer.writerow(['Vehicle', 'Driver', 'Start Time', 'End Time', 'Duration (min)', 'Location Coords', 'Ignition On'])
        for r in data['parking_report']:
            writer.writerow([r['plate_number'], r['driver'], r['start_time'], r['end_time'], r['duration_mins'], r['coords'], 'Yes' if r['ignition_on'] else 'No'])
    elif report_type == 'mileage':
        writer.writerow(['Date', 'Vehicle', 'Driver', 'Distance (km)', 'Max Speed (km/h)', 'Telemetry Points'])
        for r in data['daily_mileage']:
            writer.writerow([r['date'], r['plate_number'], r['driver'], r['distance_km'], r['max_speed'], r['points_count']])
    elif report_type == 'fuel':
        writer.writerow(['Vehicle', 'Driver', 'Fuel Level (%)', 'Status', 'Distance (km)', 'Est. Consumption (L)', 'Ext Voltage (V)', 'Batt Voltage (V)'])
        for r in data['fuel_report']:
            writer.writerow([r['plate_number'], r['driver'], r['fuel_level'] if r['fuel_level'] is not None else '', r['fuel_status'], r['distance_km'], r['estimated_consumption_l'], r['external_voltage'] or '', r['battery_voltage'] or ''])
    else:
        writer.writerow(['Plate Number', 'IMEI', 'Driver', 'Status', 'Distance (km)', 'Telemetry Points', 'Alerts', 'Last Speed (km/h)', 'Last Seen'])
        for r in data['vehicles']:
            writer.writerow([r['plate_number'], r['imei'], r['driver'], r['status'], r['distance_km'], r['records_count'], r['alerts_count'], r['last_speed'], r['last_seen_ago']])

    return response


@api_login_required
@csrf_exempt
@require_POST
def api_update_vehicle(request, vehicle_id):
    """Update vehicle plate, name, IMEI, fuel level, or assigned driver."""
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    if 'plate_number' in payload and str(payload['plate_number']).strip():
        vehicle.plate_number = str(payload['plate_number']).strip().upper()
    if 'name' in payload:
        vehicle.name = str(payload['name']).strip()
    if 'imei' in payload and str(payload['imei']).strip():
        imei = str(payload['imei']).strip()
        if not imei.isdigit() or not (10 <= len(imei) <= 20):
            return JsonResponse({'error': 'Valid numeric IMEI (10-20 digits) is required.'}, status=400)
        vehicle.imei = imei
    if payload.get('fuel_level') not in (None, ''):
        vehicle.fuel_level = max(0, min(100, int(payload['fuel_level'])))
    if 'driver_id' in payload:
        did = payload['driver_id']
        vehicle.driver = Account.objects.filter(pk=did).first() if did else None

    try:
        vehicle.save()
    except IntegrityError:
        return JsonResponse({'error': 'Plate number or IMEI already exists.'}, status=409)

    if 'test' not in sys.argv:
        register_device_on_own_server(imei=vehicle.imei, name=vehicle.name or vehicle.plate_number)

    evaluate_fleet_alerts()
    return JsonResponse({'status': 'ok', 'id': vehicle.id, 'plate_number': vehicle.plate_number})


@api_login_required
@csrf_exempt
@require_POST
def api_delete_vehicle(request, vehicle_id):
    vehicle = get_object_or_404(Vehicle, pk=vehicle_id)
    imei = vehicle.imei
    vehicle.delete()
    if 'test' not in sys.argv:
        delete_device_on_own_server(imei)
    return JsonResponse({'status': 'ok'})


@api_login_required
@csrf_exempt
@require_POST
def api_update_user(request, user_id):
    user = get_object_or_404(Account, pk=user_id)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    if 'username' in payload and str(payload['username']).strip():
        new_username = str(payload['username']).strip()
        if Account.objects.filter(username=new_username).exclude(pk=user.pk).exists():
            return JsonResponse({'error': 'Username already exists.'}, status=409)
        user.username = new_username
    if 'first_name' in payload:
        user.first_name = str(payload['first_name']).strip()
    if 'last_name' in payload:
        user.last_name = str(payload['last_name']).strip()
    if 'phone' in payload:
        user.phone = str(payload['phone']).strip()
    if 'email' in payload:
        user.email = str(payload['email']).strip()
    if payload.get('role') in ('admin', 'driver'):
        user.role = payload['role']
        user.is_staff = (user.role == 'admin')
        user.is_superuser = (user.role == 'admin')
    if payload.get('status') in ('pending', 'approved', 'suspended'):
        user.status = payload['status']

    new_pw = str(payload.get('password', '')).strip()
    confirm_pw = str(payload.get('confirm_password', '')).strip()
    if new_pw:
        if len(new_pw) < 6:
            return JsonResponse({'error': 'Password must be at least 6 characters.'}, status=400)
        if new_pw != confirm_pw:
            return JsonResponse({'error': 'Passwords do not match.'}, status=400)
        user.set_password(new_pw)

    user.save()

    if 'assigned_vehicle_id' in payload:
        vid = payload['assigned_vehicle_id']
        Vehicle.objects.filter(driver=user).update(driver=None)
        if vid:
            Vehicle.objects.filter(pk=vid).update(driver=user)

    return JsonResponse({'status': 'ok', 'id': user.id})


@api_login_required
@csrf_exempt
@require_POST
def api_delete_user(request, user_id):
    user = get_object_or_404(Account, pk=user_id)
    user.delete()
    return JsonResponse({'status': 'ok'})


@api_login_required
@csrf_exempt
@require_POST
def api_update_geofence(request, geofence_id):
    g = get_object_or_404(Geofence, pk=geofence_id)
    try:
        payload = json.loads(request.body.decode('utf-8'))
        if 'name' in payload and str(payload['name']).strip():
            g.name = str(payload['name']).strip()
        if 'latitude' in payload:
            g.latitude = float(payload['latitude'])
        if 'longitude' in payload:
            g.longitude = float(payload['longitude'])
        if 'radius_meters' in payload:
            g.radius_meters = max(50, int(payload['radius_meters']))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return JsonResponse({'error': 'Invalid geofence data'}, status=400)
    g.save()
    return JsonResponse({'status': 'ok', 'id': g.id})


@api_login_required
@csrf_exempt
@require_POST
def api_delete_geofence(request, geofence_id):
    g = get_object_or_404(Geofence, pk=geofence_id)
    g.delete()
    return JsonResponse({'status': 'ok'})


@api_login_required
@csrf_exempt
@require_POST
def api_update_maintenance(request, record_id):
    rec = get_object_or_404(MaintenanceRecord, pk=record_id)
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid JSON payload'}, status=400)

    if 'service_type' in payload and str(payload['service_type']).strip():
        rec.service_type = str(payload['service_type']).strip()
    if 'due_date' in payload:
        rec.due_date = payload['due_date'] or None
    if payload.get('status') in ('scheduled', 'overdue', 'completed'):
        rec.status = payload['status']
    rec.save()
    evaluate_fleet_alerts()
    return JsonResponse({'status': 'ok', 'id': rec.id})


@api_login_required
@csrf_exempt
@require_POST
def api_delete_maintenance(request, record_id):
    rec = get_object_or_404(MaintenanceRecord, pk=record_id)
    rec.delete()
    return JsonResponse({'status': 'ok'})


# Create your views here.
# #################################################################
# Admin Side Only Views
###################################################################

def login_view(request):
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if request.user.is_authenticated:
        return redirect(next_url or "dashboard")

    if request.method == "POST":
        identifier = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=identifier, password=password)
        if user is None and identifier:
            matched = Account.objects.filter(email__iexact=identifier).first()
            if matched is not None:
                user = authenticate(request, username=matched.username, password=password)
        if user is not None:
            login(request, user)
            return redirect(next_url or "dashboard")
        return render(
            request,
            "register/index.html",
            {"error": "Invalid username/email or password.", "next": next_url},
        )

    return render(request, "register/index.html", {"next": next_url})


@login_required(login_url='login')
def dashboard_view(request):
    return render(request, 'gpsAd/index.html')


@login_required(login_url='login')
def liverack_view(request):
    return render(request, 'gpsAd/livetracking.html')


@login_required(login_url='login')
def vehicles_view(request):
    return render(request, 'gpsAd/vehicles.html')


@login_required(login_url='login')
def drivers_view(request):
    return render(request, 'gpsAd/drivers.html')


@login_required(login_url='login')
def trips_view(request):
    return render(request, 'gpsAd/trips.html')


@login_required(login_url='login')
def geofences_view(request):
    return render(request, 'gpsAd/geofences.html')


@login_required(login_url='login')
def alerts_view(request):
    return render(request, 'gpsAd/alert.html')


@login_required(login_url='login')
def reports_view(request):
    return render(request, 'gpsAd/reports.html')


@login_required(login_url='login')
def maintenance_view(request):
    return render(request, 'gpsAd/maintenance.html')


@login_required(login_url='login')
def fuel_monitoring_view(request):
    return render(request, 'gpsAd/fuel_monitoring.html')


@login_required(login_url='login')
def device_management_view(request):
    return render(request, 'gpsAd/management.html')


@login_required(login_url='login')
def users_view(request):
    return render(request, 'gpsAd/users.html')


@login_required(login_url='login')
def settings_view(request):
    return render(request, 'gpsAd/settings.html')


def logout_view(request):
    auth_logout(request)
    return redirect('login')


# #################################################################
# Admin Side Only Views
###################################################################









# ################################################################
# Driver Side Views
# ################################################################







# ################################################################
# Driver Side Views
# ################################################################




