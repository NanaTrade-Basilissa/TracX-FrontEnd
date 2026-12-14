# GPS-T25-FMB920 — Fleet & Teltonika FMB920 Tracking System

A full-stack Django fleet tracking and telemetry dashboard built for **Teltonika FMB920** GPS trackers, featuring live 15-second tracking, interactive Street/Satellite maps, geofencing, maintenance & fuel alerts, and mobile-first navigation.

---

## Features

- **Live Telemetry & Maps (`/dash/`, `/liveT/`):**
  - Interactive **Leaflet** maps with **Esri World Street Map** and **Satellite Hybrid** layers, traffic overlay, route breadcrumbs, and pulsing vehicle car pinpoints.
  - Polls `/api/live-vehicles/` every **15 seconds** and syncs live telemetry from `own_server` (`https://nanatrade-tracx-production.up.railway.app/api/devices`).
  - Vehicle inspector with **Overview**, **History**, **Driver**, and **Alerts** tabs.
- **Teltonika FMB920 Protocol Support (`gpsapp/teltonika.py`):**
  - Binary IMEI handshake, **Codec 8 (`0x08`)**, and **Codec 8 Extended (`0x8E`)** parser with CRC-16/IBM verification.
  - Standalone TCP listener (`manage.py run_teltonika_server`) and 15-second device simulator (`manage.py simulate_fmb920`).
- **Fleet & Operations Dashboards:**
  - **Vehicles (`/vehicles/`) & Device Management (`/devices/`):** Register FMB920 trackers by IMEI, send test Codec 8 pings, edit/delete vehicles, and assign drivers.
  - **Drivers (`/drivers/`) & Users (`/users/`):** Create, edit (username, first name, second name, phone, email, role, status), and assign vehicles from either the Driver or Vehicle page.
  - **Trips (`/trips/`):** Route history, Haversine distance, average/max speed, and trip duration computed from `TelemetryRecord` points.
  - **Geofences (`/geofences/`):** Create, edit, and delete circular geofences on the map and monitor vehicles inside each zone.
  - **Alerts (`/alerts/`):** Automatic **Overspeed (> 80 km/h)**, **Low Fuel (≤ 20%)**, **Maintenance Due/Overdue**, and **Report Summary** alerts with one-click resolve.
  - **Fuel Monitoring (`/fuel_monitoring/`):** Track fuel levels, estimated fuel usage, and update fuel percentages.
  - **Reports (`/reports/`):** Fleet distance/telemetry summaries, alert generation, and **CSV export** (`/api/reports/export/`).
  - **Settings (`/settings/`):** Password change, timezone & 12h/24h clock format, and **Browser Push Notifications**.
- **UI & Mobile Experience:**
  - **Dark / Light Mode** toggle persisted across all screens.
  - Responsive mobile top bar, slide-out sidebar drawer, bottom tab bar, and scroll/hover animations.

---

## How the App Works

### Architecture Overview

```text
Teltonika FMB920 Tracker
   │  (TCP Codec 8 / 8E every 15s on port 5027)
   ▼
own_server (Node.js TCP + REST on :5999)
   │  (GET /api/devices, POST /api/devices)
   ▼
Django Backend (gpsapp/services.py & views.py on :8000)
   ├──► SQLite (Vehicle, TelemetryRecord, Alert, Geofence, MaintenanceRecord, Account)
   ├──► Automatic Alert Engine (Overspeed, Low Fuel, Maintenance Due)
   └──► JSON APIs (/api/live-vehicles/, /api/alerts/, /api/trips/, etc.)
          │  (Polled every 15s by the browser)
          ▼
Web & Mobile UI (Leaflet Maps, Live Tables, Edit Modals, Push Notifications)
```

### Step-by-Step Data Flow

1. **Tracker Communication (Every 15 Seconds):**
   - The Teltonika FMB920 opens a TCP connection to port `5027` (handled by `own_server`, or Django's built-in `run_teltonika_server` command), sends its 15-digit IMEI for handshake (`0x01` accept), and streams binary **Codec 8 / Codec 8 Extended** AVL packets containing GPS coordinates, speed, heading, satellites, ignition, battery/external voltage, GSM signal, and odometer.
2. **Telemetry Sync & Storage (`gpsapp/services.py`):**
   - When any dashboard polls `/api/live-vehicles/`, `/api/trips/`, `/api/geofences/`, `/api/reports/`, or `/api/devices/`, `sync_from_own_server()` fetches the latest device states from `http://127.0.0.1:5999/api/devices`.
   - Matching `Vehicle` records (matched by `imei`) are updated with their latest position, speed, voltage, and online status, and new `TelemetryRecord` entries are saved to build route breadcrumbs and compute **Haversine distance**.
3. **Automatic Alert & Push Notification Engine:**
   - `evaluate_fleet_alerts()` checks for **Overspeed (`> 80 km/h`)**, **Low Fuel (`≤ 20%`)**, and **Maintenance Due / Overdue** (due within 3 days or marked overdue) and creates `Alert` records without duplicates while unresolved.
   - `_sidebar.html` polls `/api/alerts/` every 15 seconds across all screens to update the header notification bell badge and trigger browser **Push Notifications** when enabled in `/settings/`.
4. **Live Maps & Fleet Management:**
   - The Dashboard (`/dash/`) and Live Tracking (`/liveT/`) render **Leaflet** maps with **Esri Street Map**, **Satellite Hybrid**, traffic overlay, geofence circles, and pulsing car pinpoints.
   - All management screens (**Vehicles**, **Devices**, **Drivers**, **Users**, **Geofences**, **Maintenance**) support creating, editing, and deleting records via shared modals (`_add_vehicle_modal.html` and `_edit_modal.html`), including two-way Driver ↔ Vehicle assignment.

### Adding a New Tracker, Adding a Driver & Device Communication

1. **How the Tracker Communicates with the Server:**
   - **Device Setup (Teltonika Configurator):** Set Server IP/Domain to your server, Port to **`5027` (TCP)**, Protocol to **Codec 8 / Codec 8 Extended**, and Send Period to **`15` seconds**.
   - **TCP Handshake & Packets:** The FMB920 connects to `own_server` on port `5027` and sends its 15-digit IMEI (`0x01` accepted). Every 15 seconds it sends binary AVL packets (GPS, speed, heading, satellites, ignition, voltage, odometer), which `own_server` stores and exposes at `http://127.0.0.1:5999/api/devices`.
   - **Server to Web App:** Every 15 seconds the browser polls Django (`/api/live-vehicles/`), which runs `sync_from_own_server()` to update SQLite and refresh the map, cards, and alerts.
2. **How to Add a New Tracker:**
   - Click **Add New Vehicle** on `/dash/` or `/vehicles/` (or **Add Tracker** on `/devices/` or the mobile top bar).
   - Enter the **Plate Number**, **Vehicle Name**, **15-digit IMEI**, and **Initial Fuel %**, then submit (`POST /api/vehicles/create/`).
   - Django saves the `Vehicle` and automatically registers the IMEI on `own_server` (`POST /api/devices`). You can also click **Send Test Ping** in the modal to verify the connection immediately.
3. **How to Add a Driver & Assign a Vehicle:**
   - Open **Users & Roles (`/users/`)**, enter **Username**, **Full Name**, **Phone**, **Email**, select **Driver**, and click **Add User** (`POST /api/users/create/`).
   - Assign the driver to a vehicle from either page:
     - **Drivers (`/drivers/`):** Click **Edit** on a driver → select **Assigned Vehicle** → **Save Changes**.
     - **Vehicles (`/vehicles/`):** Click **Edit** on a vehicle → select **Assigned Driver** → **Save Changes**.

---

## Project Structure

```text
GPS-T25-FMB920/
├── GPS/                          # Django project settings & root URLs
├── gpsapp/
│   ├── management/commands/
│   │   ├── run_teltonika_server.py   # Standalone Codec 8/8E TCP listener
│   │   └── simulate_fmb920.py        # 15s FMB920 packet simulator
│   ├── migrations/
│   ├── templates/gpsAd/          # All dashboard screens & shared partials
│   ├── models.py                 # Account, Vehicle, TelemetryRecord, Alert, Geofence, MaintenanceRecord
│   ├── services.py               # Telemetry persistence, alert checks, own_server sync
│   ├── teltonika.py              # Codec 8 / 8E binary encoder & decoder
│   ├── urls.py
│   ├── views.py
│   └── tests.py
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── manage.py
```

---

## Quick Start (Local Development)

1. **Apply database migrations:**
   ```powershell
   & "..\venv\Scripts\python.exe" manage.py migrate
   ```

2. **Start `own_server` (if using the Node.js Teltonika TCP + REST server on `:5027` / `:5999`):**
   ```powershell
   cd ..\own_server
   npm start
   ```

3. **Start the Django server:**
   ```powershell
   & "..\venv\Scripts\python.exe" manage.py runserver
   ```
   Open `http://127.0.0.1:8000/dash/` or `http://127.0.0.1:8000/liveT/`.

*(Optional)* To use Django's built-in TCP listener instead of `own_server`, run:
```powershell
& "..\venv\Scripts\python.exe" manage.py run_teltonika_server --port 5027 --auto-register
```

---

## Docker Setup

```powershell
docker compose up --build -d
```

- Exposes the Django app on port **`8000`** with `gunicorn`.
- Persists `db.sqlite3` and `media/` via bind mounts.
- Configured with `OWN_SERVER_URL=https://nanatrade-tracx-production.up.railway.app` to connect to the live Railway `own_server`.

---

## Key API Endpoints

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/live-vehicles/` | `GET` | Live fleet telemetry, summary stats, alerts, and distance ranking |
| `/api/vehicles/create/` | `POST` | Register a new vehicle & FMB920 IMEI |
| `/api/vehicles/<id>/update/` | `POST` | Update vehicle details or assigned driver |
| `/api/vehicles/<id>/history/` | `GET` | Recent GPS breadcrumb points for a vehicle |
| `/api/telemetry/ingest/` | `POST` | Direct JSON telemetry ingestion |
| `/api/drivers/` | `GET` | Driver list and assigned vehicles |
| `/api/trips/` | `GET` | Computed vehicle trips & routes |
| `/api/geofences/` | `GET` | Geofences and vehicles currently inside |
| `/api/alerts/` | `GET` | Fleet alerts (overspeed, low fuel, maintenance, reports) |
| `/api/reports/export/` | `GET` | Download fleet report as CSV |
| `/api/maintenance/` | `GET` | Scheduled/overdue/completed maintenance records |
| `/api/devices/` | `GET` | FMB920 hardware & SIM telemetry |
| `/api/users/` | `GET` | User & driver accounts |
| `/api/account/change-password/` | `POST` | Change signed-in user password |

---

## Running Tests

```powershell
& "..\venv\Scripts\python.exe" manage.py test gpsapp
```
