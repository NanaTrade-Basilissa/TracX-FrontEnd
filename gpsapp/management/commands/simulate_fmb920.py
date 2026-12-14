"""
Simulate Teltonika FMB920 devices sending Codec 8 GPS packets every 15 seconds.

Usage:
    python manage.py simulate_fmb920 --host 127.0.0.1 --port 5027 --interval 15
"""

from __future__ import annotations

import math
import random
import socket
import struct
import threading
import time
from datetime import datetime, timezone as dt_timezone

from django.core.management.base import BaseCommand

from gpsapp.models import Vehicle
from gpsapp.teltonika import AVLRecord, build_codec8_packet


DEMO_FLEET = [
    {
        'plate_number': 'GT-1234-20',
        'name': 'Toyota Hilux',
        'imei': '352093081234561',
        'lat': 5.6295,
        'lon': -0.1168,
        'location': 'Spintex Road, Accra',
        'speed': 58,
        'fuel': 68,
    },
    {
        'plate_number': 'GT-5678-21',
        'name': 'Ford Ranger',
        'imei': '352093081234562',
        'lat': 5.6502,
        'lon': -0.0680,
        'location': 'Tema Motorway, Tema',
        'speed': 46,
        'fuel': 82,
    },
    {
        'plate_number': 'GT-9012-22',
        'name': 'Nissan Navara',
        'imei': '352093081234563',
        'lat': 5.6145,
        'lon': -0.2055,
        'location': 'Independence Ave, Accra',
        'speed': 35,
        'fuel': 54,
    },
]


def _run_device(cfg: dict, host: str, port: int, interval: int, cycles: int, stdout) -> None:
    imei = cfg['imei']
    lat = cfg['lat']
    lon = cfg['lon']
    angle = random.randint(0, 359)
    speed = cfg['speed']

    while True:
        try:
            with socket.create_connection((host, port), timeout=10) as sock:
                imei_bytes = imei.encode('ascii')
                sock.sendall(struct.pack('>H', len(imei_bytes)) + imei_bytes)
                ack = sock.recv(1)
                if ack != b'\x01':
                    stdout.write(f"[SIM {imei}] Handshake rejected ({ack!r})")
                    return

                stdout.write(f"[SIM {cfg['plate_number']}] Connected to {host}:{port}")
                sent = 0
                while cycles == 0 or sent < cycles:
                    # Move slightly along heading
                    angle = (angle + random.randint(-15, 15)) % 360
                    speed = max(0, min(95, speed + random.randint(-8, 8)))
                    step_deg = (speed / 3600.0) * (interval / 111.32)
                    lat += step_deg * math.cos(math.radians(angle))
                    lon += step_deg * math.sin(math.radians(angle))

                    rec = AVLRecord(
                        timestamp=datetime.now(tz=dt_timezone.utc),
                        priority=1,
                        longitude=lon,
                        latitude=lat,
                        altitude=25,
                        angle=angle,
                        satellites=random.randint(8, 14),
                        speed=speed,
                        event_io_id=0,
                        io_data={
                            '239': 1 if speed > 0 else 0,  # Ignition
                            '240': 1 if speed > 0 else 0,  # Movement
                            '66': 13200,                   # 13.2V external
                            '67': 4100,                    # 4.1V internal battery
                        },
                    )
                    packet = build_codec8_packet([rec])
                    sock.sendall(packet)
                    resp = sock.recv(4)
                    count = struct.unpack('>I', resp)[0] if len(resp) == 4 else 0
                    stdout.write(
                        f"[SIM {cfg['plate_number']}] Sent AVL (speed={speed} km/h, ack={count})"
                    )
                    sent += 1
                    if cycles != 0 and sent >= cycles:
                        return
                    time.sleep(interval)
        except Exception as exc:
            stdout.write(f"[SIM {cfg['plate_number']}] Connection error: {exc}. Retrying in 5s...")
            time.sleep(5)


class Command(BaseCommand):
    help = "Simulate FMB920 devices pushing Codec 8 GPS packets every 15 seconds."

    def add_arguments(self, parser):
        parser.add_argument('--host', default='127.0.0.1', help='Server host')
        parser.add_argument('--port', type=int, default=5027, help='Server TCP port')
        parser.add_argument('--interval', type=int, default=15, help='Send interval in seconds')
        parser.add_argument('--cycles', type=int, default=0, help='Number of packets per device (0 = infinite)')

    def handle(self, *args, **options):
        for cfg in DEMO_FLEET:
            Vehicle.objects.get_or_create(
                imei=cfg['imei'],
                defaults={
                    'plate_number': cfg['plate_number'],
                    'name': cfg['name'],
                    'last_location_name': cfg['location'],
                    'fuel_level': cfg['fuel'],
                },
            )

        threads = []
        for cfg in DEMO_FLEET:
            t = threading.Thread(
                target=_run_device,
                args=(cfg, options['host'], options['port'], options['interval'], options['cycles'], self.stdout),
                daemon=True,
            )
            t.start()
            threads.append(t)

        self.stdout.write(
            self.style.SUCCESS(
                f"Simulating {len(DEMO_FLEET)} FMB920 devices every {options['interval']}s -> {options['host']}:{options['port']}"
            )
        )
        try:
            for t in threads:
                t.join()
        except KeyboardInterrupt:
            self.stdout.write("\nSimulator stopped.")
