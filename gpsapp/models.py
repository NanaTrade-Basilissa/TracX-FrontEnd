import os
from datetime import timedelta

from django.contrib.auth.models import AbstractUser, Group
from django.db import models
from django.utils import timezone


class Account(AbstractUser):
    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('driver', 'Driver'),
    )
    STATUS_CHOICES = (
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('suspended', 'Suspended'),
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='driver')
    phone = models.CharField(max_length=20, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    avatar = models.ImageField(upload_to='avatars/', blank=True, null=True)
    assigned_branch = models.ForeignKey(
        Group,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"{self.username} ({self.role})"


class Vehicle(models.Model):
    """Represents a tracked vehicle equipped with a Teltonika FMB920 device."""

    plate_number = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=100, blank=True)
    imei = models.CharField(max_length=20, unique=True, db_index=True)
    driver = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='vehicles',
    )
    is_active = models.BooleanField(default=True)

    # Cached latest telemetry for fast live-tracking queries
    last_latitude = models.FloatField(null=True, blank=True)
    last_longitude = models.FloatField(null=True, blank=True)
    last_speed = models.FloatField(default=0.0)
    last_angle = models.IntegerField(default=0)
    last_satellites = models.IntegerField(default=0)
    ignition = models.BooleanField(default=False)
    battery_voltage = models.FloatField(null=True, blank=True)
    external_voltage = models.FloatField(null=True, blank=True)
    fuel_level = models.IntegerField(null=True, blank=True)
    last_location_name = models.CharField(max_length=255, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['plate_number']

    @property
    def is_online(self):
        if not self.last_seen:
            return False
        timeout_secs = int(os.environ.get('ONLINE_TIMEOUT_SECONDS', '900'))
        return (timezone.now() - self.last_seen) <= timedelta(seconds=timeout_secs)

    def __str__(self):
        return f"{self.plate_number} ({self.imei})"


class TelemetryRecord(models.Model):
    """Stores decoded Teltonika FMB920 AVL records."""

    vehicle = models.ForeignKey(
        Vehicle,
        on_delete=models.CASCADE,
        related_name='telemetry_records',
    )
    timestamp = models.DateTimeField(db_index=True)
    received_at = models.DateTimeField(auto_now_add=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    altitude = models.IntegerField(default=0)
    angle = models.IntegerField(default=0)
    satellites = models.IntegerField(default=0)
    speed = models.FloatField(default=0.0)
    ignition = models.BooleanField(default=False)
    battery_voltage = models.FloatField(null=True, blank=True)
    external_voltage = models.FloatField(null=True, blank=True)
    priority = models.IntegerField(default=0)
    io_data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['vehicle', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.vehicle.plate_number} @ {self.timestamp.isoformat()}"


class Alert(models.Model):
    """Stores tracking alerts generated from incoming telemetry."""

    ALERT_TYPES = (
        ('overspeed', 'Overspeed'),
        ('geofence_exit', 'Geofence Exit'),
        ('geofence_enter', 'Geofence Enter'),
        ('ignition_on', 'Ignition On'),
        ('ignition_off', 'Ignition Off'),
        ('low_battery', 'Low Battery'),
        ('low_fuel', 'Low Fuel'),
        ('maintenance_due', 'Maintenance Due'),
        ('report_summary', 'Report Summary'),
        ('parking_alert', 'Parking / Stop Alert'),
    )

    vehicle = models.ForeignKey(
        Vehicle,
        on_delete=models.CASCADE,
        related_name='alerts',
    )
    alert_type = models.CharField(max_length=32, choices=ALERT_TYPES)
    message = models.CharField(max_length=255)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_resolved = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.vehicle.plate_number} - {self.get_alert_type_display()}"


class Geofence(models.Model):
    """Circular geofence zone for tracking vehicle entry/exit."""

    name = models.CharField(max_length=100)
    latitude = models.FloatField()
    longitude = models.FloatField()
    radius_meters = models.IntegerField(default=500)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} ({self.radius_meters}m)"


class MaintenanceRecord(models.Model):
    """Vehicle maintenance schedule and service history."""

    STATUS_CHOICES = (
        ('scheduled', 'Scheduled'),
        ('overdue', 'Overdue'),
        ('completed', 'Completed'),
    )

    vehicle = models.ForeignKey(
        Vehicle,
        on_delete=models.CASCADE,
        related_name='maintenance_records',
    )
    service_type = models.CharField(max_length=100)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.vehicle.plate_number} - {self.service_type}"








