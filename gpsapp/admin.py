from django.contrib import admin
from .models import Account, Alert, Geofence, MaintenanceRecord, TelemetryRecord, Vehicle

admin.site.register(Account)
admin.site.register(Vehicle)
admin.site.register(TelemetryRecord)
admin.site.register(Alert)
admin.site.register(Geofence)
admin.site.register(MaintenanceRecord)
