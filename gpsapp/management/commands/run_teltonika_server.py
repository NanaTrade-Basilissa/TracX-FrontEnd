"""
Django management command to run the standalone Teltonika FMB920 TCP listener.

Usage:
    python manage.py run_teltonika_server --host 0.0.0.0 --port 5027 --auto-register
"""

from __future__ import annotations

import socket
import threading

from django.core.management.base import BaseCommand

from gpsapp.services import handle_teltonika_client


class Command(BaseCommand):
    help = "Run the Teltonika FMB920 Codec 8 / Codec 8E TCP listener."

    def add_arguments(self, parser):
        parser.add_argument('--host', default='0.0.0.0', help='Bind host (default: 0.0.0.0)')
        parser.add_argument('--port', type=int, default=5027, help='Bind TCP port (default: 5027)')
        parser.add_argument(
            '--auto-register',
            action='store_true',
            help='Automatically create Vehicle records for unknown IMEIs',
        )

    def handle(self, *args, **options):
        host = options['host']
        port = options['port']
        auto_register = options['auto_register']

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(64)

        self.stdout.write(
            self.style.SUCCESS(
                f"Teltonika FMB920 TCP server listening on {host}:{port} (auto_register={auto_register})"
            )
        )

        try:
            while True:
                conn, addr = srv.accept()
                t = threading.Thread(
                    target=handle_teltonika_client,
                    args=(conn, addr, auto_register, self.stdout),
                    daemon=True,
                )
                t.start()
        except KeyboardInterrupt:
            self.stdout.write("\nStopping Teltonika TCP server...")
        finally:
            srv.close()
