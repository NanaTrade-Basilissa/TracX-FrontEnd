import os

from django.apps import AppConfig


class GpsappConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'gpsapp'

    def ready(self):
        # Optional: only start Django's built-in TCP listener if explicitly enabled
        # (by default, own_server on port 5027/5999 handles Teltonika TCP).
        if os.environ.get('ENABLE_DJANGO_TCP_LISTENER') == '1':
            from gpsapp.services import start_teltonika_listener_background
            port = int(os.environ.get('TELTONIKA_PORT', '5027'))
            start_teltonika_listener_background(host='0.0.0.0', port=port, auto_register=True)
