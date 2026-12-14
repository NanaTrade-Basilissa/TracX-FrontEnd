from django.urls import path
from gpsapp import views
from django.conf import settings
from django.conf.urls.static import static


urlpatterns = [
    path('', views.login_view, name='login'),
    path('dash/', views.dashboard_view, name='dashboard'),
    path('liveT/', views.liverack_view, name='liverack'),
    path('vehicles/', views.vehicles_view, name='vehicles'),
    path('drivers/', views.drivers_view, name='drivers'),
    path('trips/', views.trips_view, name='trips'),
    path('geofences/', views.geofences_view, name='geofences'),
    path('alerts/', views.alerts_view, name='alerts'),
    path('reports/', views.reports_view, name='reports'),
    path('maintenance/', views.maintenance_view, name='maintenance'),
    path('fuel_monitoring/', views.fuel_monitoring_view, name='fuel_monitoring'),
    path('devices/', views.device_management_view, name='device_management'),
    path('users/', views.users_view, name='users'),
    path('settings/', views.settings_view, name='settings'),
    path('logout/', views.logout_view, name='logout'),

    # Live Telemetry JSON APIs
    path('api/live-vehicles/', views.api_live_vehicles, name='api_live_vehicles'),
    path('api/vehicles/create/', views.api_create_vehicle, name='api_create_vehicle'),
    path('api/vehicles/<int:vehicle_id>/update/', views.api_update_vehicle, name='api_update_vehicle'),
    path('api/vehicles/<int:vehicle_id>/delete/', views.api_delete_vehicle, name='api_delete_vehicle'),
    path('api/vehicles/<int:vehicle_id>/history/', views.api_vehicle_history, name='api_vehicle_history'),
    path('api/vehicles/<int:vehicle_id>/test-ping/', views.api_test_vehicle_ping, name='api_test_vehicle_ping'),
    path('api/telemetry/ingest/', views.api_ingest_telemetry, name='api_ingest_telemetry'),
    path('api/drivers/', views.api_drivers, name='api_drivers'),
    path('api/trips/', views.api_trips, name='api_trips'),
    path('api/geofences/', views.api_geofences, name='api_geofences'),
    path('api/geofences/create/', views.api_create_geofence, name='api_create_geofence'),
    path('api/geofences/<int:geofence_id>/update/', views.api_update_geofence, name='api_update_geofence'),
    path('api/geofences/<int:geofence_id>/delete/', views.api_delete_geofence, name='api_delete_geofence'),
    path('api/alerts/', views.api_alerts, name='api_alerts'),
    path('api/alerts/<int:alert_id>/resolve/', views.api_resolve_alert, name='api_resolve_alert'),
    path('api/reports/', views.api_reports, name='api_reports'),
    path('api/reports/generate-alert/', views.api_generate_report_alert, name='api_generate_report_alert'),
    path('api/reports/export/', views.api_export_reports_csv, name='api_export_reports_csv'),
    path('api/vehicles/<int:vehicle_id>/fuel/', views.api_update_fuel, name='api_update_fuel'),
    path('api/maintenance/', views.api_maintenance, name='api_maintenance'),
    path('api/maintenance/create/', views.api_create_maintenance, name='api_create_maintenance'),
    path('api/maintenance/<int:record_id>/update/', views.api_update_maintenance, name='api_update_maintenance'),
    path('api/maintenance/<int:record_id>/delete/', views.api_delete_maintenance, name='api_delete_maintenance'),
    path('api/devices/', views.api_devices, name='api_devices'),
    path('api/users/', views.api_users, name='api_users'),
    path('api/users/create/', views.api_create_user, name='api_create_user'),
    path('api/users/<int:user_id>/update/', views.api_update_user, name='api_update_user'),
    path('api/users/<int:user_id>/delete/', views.api_delete_user, name='api_delete_user'),
    path('api/account/change-password/', views.api_change_password, name='api_change_password'),

]
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)