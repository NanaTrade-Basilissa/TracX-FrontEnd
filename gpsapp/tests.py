import json
import os
import struct
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from gpsapp.models import Account, Alert, Geofence, MaintenanceRecord, TelemetryRecord, Vehicle
from gpsapp.services import _parse_iso_dt, save_avl_records, sync_from_own_server
from gpsapp.teltonika import AVLRecord, build_codec8_packet, parse_avl_packet, parse_imei_packet


class TeltonikaProtocolTests(TestCase):
    def test_imei_and_codec8_roundtrip(self):
        imei = "352093081234561"
        raw_imei = struct.pack('>H', len(imei)) + imei.encode('ascii')
        self.assertEqual(parse_imei_packet(raw_imei), imei)

        rec = AVLRecord(
            timestamp=datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt_timezone.utc),
            priority=1,
            longitude=-0.1168,
            latitude=5.6295,
            altitude=25,
            angle=45,
            satellites=11,
            speed=62,
            event_io_id=0,
            io_data={'239': 1, '66': 13200, '67': 4100},
        )
        packet = build_codec8_packet([rec])
        decoded = parse_avl_packet(packet)
        self.assertEqual(len(decoded), 1)
        d = decoded[0]
        self.assertAlmostEqual(d.latitude, 5.6295, places=5)
        self.assertAlmostEqual(d.longitude, -0.1168, places=5)
        self.assertEqual(d.speed, 62)
        self.assertEqual(d.angle, 45)
        self.assertTrue(d.ignition)
        self.assertEqual(d.external_voltage, 13.2)
        self.assertEqual(d.battery_voltage, 4.1)


class LiveTrackingAPITests(TestCase):
    def test_record_ingestion_and_live_api(self):
        vehicle = Vehicle.objects.create(
            plate_number="GT-1234-20",
            name="Toyota Hilux",
            imei="352093081234561",
            fuel_level=68,
        )

        rec = AVLRecord(
            timestamp=datetime.now(tz=dt_timezone.utc),
            priority=1,
            longitude=-0.1168,
            latitude=5.6295,
            altitude=30,
            angle=90,
            satellites=10,
            speed=85,  # Should also trigger an overspeed alert (> 80 km/h)
            event_io_id=0,
            io_data={'239': 1, '66': 13400, '67': 4100},
        )
        decoded = parse_avl_packet(build_codec8_packet([rec]))
        saved = save_avl_records(vehicle, decoded)
        self.assertEqual(saved, 1)

        vehicle.refresh_from_db()
        self.assertTrue(vehicle.is_online)
        self.assertEqual(vehicle.last_speed, 85.0)
        self.assertEqual(TelemetryRecord.objects.filter(vehicle=vehicle).count(), 1)
        self.assertEqual(Alert.objects.filter(vehicle=vehicle, alert_type='overspeed').count(), 1)

        # Check live vehicles JSON API
        res = self.client.get(reverse('api_live_vehicles'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['summary']['total'], 1)
        self.assertEqual(data['summary']['online'], 1)
        self.assertEqual(data['summary']['active_trips'], 1)
        self.assertIn('total_drivers', data['summary'])
        self.assertEqual(len(data['top_vehicles']), 1)
        self.assertEqual(data['vehicles'][0]['plate_number'], 'GT-1234-20')
        self.assertEqual(data['vehicles'][0]['speed'], 85.0)

        # Check history JSON API
        hist_res = self.client.get(reverse('api_vehicle_history', args=[vehicle.id]))
        self.assertEqual(hist_res.status_code, 200)
        self.assertEqual(len(hist_res.json()['points']), 1)

        # Check live tracking page and dashboard render
        page_res = self.client.get(reverse('liverack'))
        self.assertEqual(page_res.status_code, 200)
        dash_res = self.client.get(reverse('dashboard'))
        self.assertEqual(dash_res.status_code, 200)

    def test_http_telemetry_ingest(self):
        res = self.client.post(
            reverse('api_ingest_telemetry'),
            data=json.dumps({
                'imei': '352093089999999',
                'plate_number': 'GT-7777-26',
                'latitude': 5.61,
                'longitude': -0.19,
                'speed': 55,
                'angle': 120,
                'ignition': True,
                'external_voltage': 13.5,
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        body = res.json()
        self.assertEqual(body['plate_number'], 'GT-7777-26')
        self.assertTrue(Vehicle.objects.filter(imei='352093089999999').exists())

    def test_create_vehicle_and_test_ping(self):
        res = self.client.post(
            reverse('api_create_vehicle'),
            data=json.dumps({
                'plate_number': 'GT-2026-26',
                'name': 'Toyota Land Cruiser',
                'imei': '352093081234569',
                'fuel_level': 80,
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        vehicle_id = data['vehicle']['id']
        self.assertEqual(data['connection_info']['tcp_port'], 5027)

        ping_res = self.client.post(reverse('api_test_vehicle_ping', args=[vehicle_id]))
        self.assertEqual(ping_res.status_code, 200)
        v = Vehicle.objects.get(pk=vehicle_id)
        self.assertTrue(v.is_online)
        self.assertEqual(v.last_speed, 48.0)

        vehicles_page = self.client.get(reverse('vehicles'))
        self.assertEqual(vehicles_page.status_code, 200)

    def test_all_sidebar_routes_work(self):
        ok_routes = [
            'login', 'dashboard', 'liverack', 'vehicles', 'drivers',
            'trips', 'geofences', 'alerts', 'reports', 'maintenance',
            'fuel_monitoring', 'device_management', 'users', 'settings',
        ]
        for name in ok_routes:
            res = self.client.get(reverse(name))
            self.assertEqual(res.status_code, 200, f"Route '{name}' returned {res.status_code}")

        logout_res = self.client.get(reverse('logout'))
        self.assertEqual(logout_res.status_code, 302)
        self.assertEqual(logout_res['Location'], reverse('login'))

    def test_all_real_data_apis(self):
        v = Vehicle.objects.create(
            plate_number='FMB-4600898',
            name='Teltonika FMB920',
            imei='353742374600898',
        )
        for endpoint in ['api_drivers', 'api_trips', 'api_geofences', 'api_alerts', 'api_reports', 'api_maintenance', 'api_devices', 'api_users']:
            res = self.client.get(reverse(endpoint))
            self.assertEqual(res.status_code, 200, f"API '{endpoint}' failed with {res.status_code}")

        geo_res = self.client.post(
            reverse('api_create_geofence'),
            data=json.dumps({'name': 'Main Yard', 'latitude': 5.7414, 'longitude': 0.0382, 'radius_meters': 500}),
            content_type='application/json',
        )
        self.assertEqual(geo_res.status_code, 201)

        maint_res = self.client.post(
            reverse('api_create_maintenance'),
            data=json.dumps({'vehicle_id': v.id, 'service_type': 'Oil Change'}),
            content_type='application/json',
        )
        self.assertEqual(maint_res.status_code, 201)

        user_res = self.client.post(
            reverse('api_create_user'),
            data=json.dumps({'username': 'driver_kwame', 'first_name': 'Kwame', 'role': 'driver'}),
            content_type='application/json',
        )
        self.assertEqual(user_res.status_code, 201)

    def test_change_password_api(self):
        user = Account.objects.create_user(username='admin_test', password='OldPass123', role='admin', status='approved')
        self.client.force_login(user)
        res = self.client.post(
            reverse('api_change_password'),
            data=json.dumps({
                'current_password': 'OldPass123',
                'new_password': 'NewPass456',
                'confirm_password': 'NewPass456',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password('NewPass456'))

    def test_maintenance_fuel_and_report_alerts(self):
        v = Vehicle.objects.create(
            plate_number='FMB-4600898',
            name='Teltonika FMB920',
            imei='353742374600898',
            fuel_level=50,
        )
        # 1. Low fuel alert
        fuel_res = self.client.post(
            reverse('api_update_fuel', args=[v.id]),
            data=json.dumps({'fuel_level': 15}),
            content_type='application/json',
        )
        self.assertEqual(fuel_res.status_code, 200)
        self.assertTrue(Alert.objects.filter(vehicle=v, alert_type='low_fuel').exists())

        # 2. Maintenance due/overdue alert
        maint_res = self.client.post(
            reverse('api_create_maintenance'),
            data=json.dumps({'vehicle_id': v.id, 'service_type': 'Brake Inspection', 'status': 'overdue'}),
            content_type='application/json',
        )
        self.assertEqual(maint_res.status_code, 201)
        self.assertTrue(Alert.objects.filter(vehicle=v, alert_type='maintenance_due').exists())

        # 3. Report summary alert + CSV export
        rep_alert_res = self.client.post(reverse('api_generate_report_alert'))
        self.assertEqual(rep_alert_res.status_code, 201)
        self.assertTrue(Alert.objects.filter(alert_type='report_summary').exists())

        csv_res = self.client.get(reverse('api_export_reports_csv'))
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('FMB-4600898', csv_res.content.decode('utf-8'))

    def test_edit_and_delete_endpoints(self):
        v = Vehicle.objects.create(plate_number='GT-1000-26', name='Hilux', imei='353742374600111')
        u = Account.objects.create_user(username='dee_driver', password='Pass1234', role='driver', status='pending')
        g = Geofence.objects.create(name='Yard A', latitude=5.74, longitude=0.03, radius_meters=300)
        m = MaintenanceRecord.objects.create(vehicle=v, service_type='Oil Change', status='scheduled')

        self.assertEqual(self.client.post(reverse('api_update_vehicle', args=[v.id]), data=json.dumps({'plate_number': 'GT-2000-26', 'fuel_level': 90}), content_type='application/json').status_code, 200)
        v.refresh_from_db()
        self.assertEqual(v.plate_number, 'GT-2000-26')

        self.assertEqual(self.client.post(reverse('api_update_user', args=[u.id]), data=json.dumps({'status': 'approved', 'phone': '0540000000', 'assigned_vehicle_id': v.id}), content_type='application/json').status_code, 200)
        u.refresh_from_db()
        v.refresh_from_db()
        self.assertEqual(u.status, 'approved')
        self.assertEqual(v.driver_id, u.id)

        self.assertEqual(self.client.post(reverse('api_update_geofence', args=[g.id]), data=json.dumps({'radius_meters': 750}), content_type='application/json').status_code, 200)
        g.refresh_from_db()
        self.assertEqual(g.radius_meters, 750)

        self.assertEqual(self.client.post(reverse('api_update_maintenance', args=[m.id]), data=json.dumps({'status': 'completed'}), content_type='application/json').status_code, 200)
        m.refresh_from_db()
        self.assertEqual(m.status, 'completed')

        self.assertEqual(self.client.post(reverse('api_delete_maintenance', args=[m.id])).status_code, 200)
        self.assertEqual(self.client.post(reverse('api_delete_geofence', args=[g.id])).status_code, 200)
        self.assertEqual(self.client.post(reverse('api_delete_user', args=[u.id])).status_code, 200)
        self.assertEqual(self.client.post(reverse('api_delete_vehicle', args=[v.id])).status_code, 200)


class OwnServerSyncTests(TestCase):
    def test_parse_iso_dt_none_and_sync_status_behavior(self):
        self.assertIsNone(_parse_iso_dt(None))
        self.assertIsNone(_parse_iso_dt(''))
        self.assertIsNone(_parse_iso_dt('not-a-timestamp'))

        never_seen_vehicle = Vehicle.objects.create(
            plate_number='GT-0001-26',
            name='Never Seen',
            imei='353742374600001',
        )
        active_vehicle = Vehicle.objects.create(
            plate_number='GT-0002-26',
            name='Active Truck',
            imei='353742374600002',
        )

        now = timezone.now()
        ten_mins_ago = (now - timedelta(minutes=10)).isoformat()
        twenty_mins_ago = (now - timedelta(minutes=20)).isoformat()

        mock_payload = {
            'count': 2,
            'devices': [
                {
                    'id': never_seen_vehicle.imei,
                    'status': 'offline',
                    'lastSeenAt': None,
                    'lastLocation': None,
                    'telemetry': None,
                    'updatedAt': now.isoformat(),
                },
                {
                    'id': active_vehicle.imei,
                    'status': 'online',
                    'lastSeenAt': ten_mins_ago,
                    'lastLocation': {
                        'lat': 5.7387133,
                        'lng': 0.0319383,
                        'speed': 0,
                        'heading': 0,
                        'seenAt': twenty_mins_ago,
                    },
                    'telemetry': {
                        'satellites': 8,
                        'ignition': False,
                        'batteryVoltageMv': 3621,
                        'externalVoltageMv': 23494,
                        'io': {'16': 7396866, '21': 3},
                    },
                    'updatedAt': ten_mins_ago,
                },
            ],
        }

        class FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode('utf-8')

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        with patch('gpsapp.services.urllib.request.urlopen', return_value=FakeResp(mock_payload)):
            synced = sync_from_own_server()

        self.assertEqual(synced, 2)
        never_seen_vehicle.refresh_from_db()
        active_vehicle.refresh_from_db()

        self.assertIsNone(never_seen_vehicle.last_seen)
        self.assertFalse(never_seen_vehicle.is_online)

        self.assertTrue(active_vehicle.is_online)
        self.assertEqual(active_vehicle.last_satellites, 8)
        self.assertEqual(active_vehicle.telemetry_records.first().io_data, {'16': 7396866, '21': 3})

        # Now update IO telemetry without a newer GPS timestamp and ensure TelemetryRecord updates
        mock_payload['devices'][1]['telemetry']['satellites'] = 0
        mock_payload['devices'][1]['telemetry']['io'] = {'16': 7396900, '21': 4}
        with patch('gpsapp.services.urllib.request.urlopen', return_value=FakeResp(mock_payload)):
            sync_from_own_server()

        active_vehicle.refresh_from_db()
        self.assertEqual(active_vehicle.last_satellites, 0)
        self.assertEqual(active_vehicle.telemetry_records.first().io_data, {'16': 7396900, '21': 4})

        # Verify ONLINE_TIMEOUT_SECONDS controls is_online
        with patch.dict(os.environ, {'ONLINE_TIMEOUT_SECONDS': '300'}):
            self.assertFalse(active_vehicle.is_online)

    def test_sinotrack_vehicle_creation_and_sync(self):
        user = Account.objects.create_user(
            username='sino_admin',
            password='Pass1234',
            role='admin',
            status='approved',
        )
        self.client.force_login(user)

        res = self.client.post(
            reverse('api_create_vehicle'),
            data=json.dumps({
                'plate_number': 'GT-SINO-26',
                'name': 'Delivery Van',
                'imei': '9170921840',
                'tracker_type': 'sinotrack',
                'fuel_level': 65,
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual(data['connection_info']['tcp_port'], 5013)
        self.assertEqual(data['connection_info']['protocol'], 'H02 (SinoTrack TCP)')
        self.assertEqual(data['connection_info']['tracker_type'], 'sinotrack')

        now = timezone.now()
        mock_payload = {
            'count': 1,
            'devices': [
                {
                    'id': '9170921840',
                    'type': 'sinotrack',
                    'status': 'online',
                    'lastSeenAt': now.isoformat(),
                    'lastLocation': {
                        'lat': 5.6037,
                        'lng': -0.187,
                        'speed': 40.0,
                        'heading': 87,
                        'seenAt': now.isoformat(),
                    },
                    'telemetry': {
                        'protocol': 'h02-ascii',
                        'command': 'V1',
                        'fix': 'A',
                        'statusHex': 'FFFFFBFF',
                        'ignition': True,
                    },
                    'updatedAt': now.isoformat(),
                },
            ],
        }

        class FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode('utf-8')

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        with patch('gpsapp.services.urllib.request.urlopen', return_value=FakeResp(mock_payload)):
            synced = sync_from_own_server()

        self.assertEqual(synced, 1)
        vehicle = Vehicle.objects.get(imei='9170921840')
        self.assertTrue(vehicle.is_online)
        self.assertAlmostEqual(vehicle.last_latitude, 5.6037, places=4)
        self.assertAlmostEqual(vehicle.last_longitude, -0.187, places=4)
        self.assertEqual(vehicle.last_speed, 40.0)
        self.assertEqual(vehicle.last_angle, 87)
        self.assertTrue(vehicle.ignition)

    def test_live_connection_check_does_not_fake_online(self):
        user = Account.objects.create_user(
            username='check_admin',
            password='Pass1234',
            role='admin',
            status='approved',
        )
        self.client.force_login(user)

        unconnected = Vehicle.objects.create(
            plate_number='GT-FAKE-26',
            name='Wrong IMEI',
            imei='861937085842699',
        )
        with patch('gpsapp.views.fetch_device_from_own_server', return_value=None):
            res = self.client.post(reverse('api_test_vehicle_ping', args=[unconnected.id]))
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.json()['connected'])
        unconnected.refresh_from_db()
        self.assertIsNone(unconnected.last_seen)
        self.assertFalse(unconnected.is_online)

        now = timezone.now()
        real_vehicle = Vehicle.objects.create(
            plate_number='GT-REAL-26',
            name='SinoTrack Real',
            imei='9210259954',
            last_latitude=5.7413433,
            last_longitude=0.0383117,
            last_speed=2.5,
            last_seen=now,
        )
        with patch(
            'gpsapp.views.fetch_device_from_own_server',
            return_value={
                'id': '9210259954',
                'status': 'online',
                'lastSeenAt': now.isoformat(),
                'lastLocation': {'lat': 5.7413433, 'lng': 0.0383117, 'speed': 2.5, 'seenAt': now.isoformat()},
            },
        ):
            res2 = self.client.post(reverse('api_test_vehicle_ping', args=[real_vehicle.id]))
        self.assertEqual(res2.status_code, 200)
        body = res2.json()
        self.assertTrue(body['connected'])
        self.assertTrue(body['is_online'])
        self.assertAlmostEqual(body['latitude'], 5.7413433, places=5)
        self.assertAlmostEqual(body['longitude'], 0.0383117, places=5)

    def test_live_vehicles_driver_contact_and_map_pages(self):
        admin = Account.objects.create_user(
            username='map_admin',
            password='Pass1234',
            role='admin',
            status='approved',
        )
        driver = Account.objects.create_user(
            username='kwame_d',
            password='Pass1234',
            first_name='Kwame',
            last_name='Mensah',
            phone='0244123456',
            email='kwame@example.com',
            role='driver',
            status='approved',
        )
        Vehicle.objects.create(
            plate_number='GT-MAP-26',
            name='Toyota Corolla',
            imei='9210259954',
            driver=driver,
            last_latitude=5.7381267,
            last_longitude=0.032215,
            last_seen=timezone.now(),
        )
        self.client.force_login(admin)

        with patch('gpsapp.views.sync_from_own_server', return_value=0):
            res = self.client.get(reverse('api_live_vehicles'))
        self.assertEqual(res.status_code, 200)
        vehicles = res.json()['vehicles']
        self.assertEqual(len(vehicles), 1)
        self.assertEqual(vehicles[0]['driver'], 'Kwame Mensah')
        self.assertEqual(vehicles[0]['driver_phone'], '0244123456')
        self.assertEqual(vehicles[0]['driver_email'], 'kwame@example.com')

        live_page = self.client.get(reverse('liverack'))
        self.assertEqual(live_page.status_code, 200)
        live_html = live_page.content.decode('utf-8')
        self.assertIn('VEHICLE_COLORS', live_html)
        self.assertIn('btnSnapToRoad', live_html)
        self.assertIn('Assigned Driver', live_html)

        dash_page = self.client.get(reverse('dashboard'))
        self.assertEqual(dash_page.status_code, 200)
        dash_html = dash_page.content.decode('utf-8')
        self.assertIn('VEHICLE_COLORS', dash_html)
        self.assertIn('Assigned Driver', dash_html)

        v = Vehicle.objects.get(plate_number='GT-MAP-26')
        TelemetryRecord.objects.create(
            vehicle=v,
            timestamp=timezone.now(),
            latitude=5.7381267,
            longitude=0.032215,
            speed=32.0,
        )
        with patch('gpsapp.views.sync_from_own_server', return_value=0):
            trips_api = self.client.get(reverse('api_trips'))
        self.assertEqual(trips_api.status_code, 200)
        trip_items = trips_api.json()['trips']
        self.assertEqual(len(trip_items), 1)
        self.assertEqual(trip_items[0]['name'], 'Toyota Corolla')
        self.assertEqual(trip_items[0]['driver_phone'], '0244123456')

        trips_page = self.client.get(reverse('trips'))
        self.assertEqual(trips_page.status_code, 200)
        trips_html = trips_page.content.decode('utf-8')
        self.assertIn('VEHICLE_COLORS', trips_html)
        self.assertIn('tripSnapRoadBtn', trips_html)
        self.assertIn('resolvePlaceName', trips_html)
