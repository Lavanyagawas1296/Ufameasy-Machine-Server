# UFAMeasy Machine Server — Deployment Handover

For: whoever deploys and runs the server (VPS, Docker, networking).
Code owner: Lavanya. Branch: `lavanya/production-ready`.

---

## 1. What runs where

Every box below is a **separate process with its own port, config, logs and restart policy**.
They talk to each other only over the network, using the host/port settings listed.
No component reads another component's files.

```
 MACHINE PC (factory, one per machine)                 VPS
 ┌───────────────────────────────┐                     ┌─────────────────────────────────────────────┐
 │ UFAMeasy (FreeCAD workbench)  │── MQTT 1883 ───────►│ mosquitto      (MQTT broker)                │
 │   ├ ffmpeg camera publisher   │── RTSP 8554 ───────►│ mediamtx       (video: RTSP in, WebRTC/HLS) │
 │ forwarder (telemetry upload)  │── HTTP 8000 ───────►│ server         (FastAPI: API + dashboards)  │
 │ tailscale                     │◄── HTTP 8000 ───────│   (machine downloads job files from server) │
 └───────────────────────────────┘    (all over        │ postgres       (database)                   │
                                       Tailscale)      │ cloudflared    (public https → server:8000) │
                                                       │ tailscale                                   │
 BROWSERS (staff, customers) ── https ─► Cloudflare ──►└─────────────────────────────────────────────┘
```

| Entity | Runs on | Ports | Reachable from | State to persist |
|---|---|---|---|---|
| **server** (`uvicorn server.main:app`) | VPS | 8000/tcp | cloudflared; machine PCs via Tailscale | `UFAM_DATA_DIR` (job files, G-code archive) |
| **postgres** 17 | VPS | 5432/tcp | server only | database volume |
| **mosquitto** 2.x | VPS | 1883/tcp | server; machine PCs via Tailscale | none (optional persistence) |
| **mediamtx** 1.21 | VPS | 8554/tcp RTSP in, 8889/tcp + 8189/udp WebRTC, 8888/tcp HLS, 9997/tcp API | 8554: machine PCs via Tailscale. 8888/8889/9997: server. 8889+8189: staff browsers on Tailscale/LAN | recordings folder, if enabled |
| **cloudflared** | VPS | outbound only | — | tunnel credentials |
| **tailscale** | VPS + every machine PC | — | — | node key |
| UFAMeasy + camera publisher | machine PC | — | — | — |
| **forwarder** (`tools/forwarder.py`) | machine PC | — | — | `forwarder_state.json` |

The two dashboards (main and customer) are **not** separate services. They are static
pages served by the server, and which one a user gets depends on their role.

**Never expose to the internet:** postgres 5432, mosquitto 1883, mediamtx 9997.
The only public entry point is Cloudflare → server:8000.

---

## 2. Server

### Requirements
- Python 3.12 or 3.13
- `pip install -r requirements.txt`
- The process must run from the repository root: it serves `ui/` and `customer_ui/` by relative path.

### Start command
```bash
uvicorn server.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*"
```
- **Run exactly one worker/replica.** Live machine state, WebSocket clients and
  the MQTT subscription live in process memory. Two copies would each consume
  MQTT and write duplicates.
- On start, the server applies database migrations automatically (Alembic, safe to
  run repeatedly), connects to MQTT and retries in the background if the broker is
  down, and logs a warning if no user accounts exist.
- Health check: `GET /health` → `{"status":"ok"}` (no login needed).
- Logs go to stdout/stderr.
- Expired logins are cleaned up hourly inside the server. Nothing to schedule.

### Environment
Full annotated list: [`.env.example`](../.env.example). Set these on the VPS:

| Variable | VPS value |
|---|---|
| `DATABASE_URL` | `postgresql+psycopg://ufameasy:<pw>@postgres:5432/ufameasy` |
| `MQTT_HOST` / `MQTT_PORT` | `mosquitto` / `1883` |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | the server's broker account (see §4) |
| `MEDIAMTX_HOST` | `mediamtx` (ports default to 8889/8888/9997) |
| `UFAM_DATA_DIR` | mounted volume, e.g. `/data` |
| `UFAM_INGEST_KEY` | random secret, shared with every forwarder |
| `UFAM_CONTROL_PASS` | machine-control unlock password (staff) |
| `UFAM_JWT_SECRET` | random secret, 32+ characters |
| `RMC_TRANSFER_SECRET` | random secret, 32+ characters |
| `RMC_SERVER_BASE_URL` | `http://<VPS Tailscale IP>:8000`, the address machine PCs use to download job files |
| `UFAM_COOKIE_SECURE` | `true` (the site is served over https) |
| `TRUST_PROXY_HEADERS` | `1` (behind cloudflared) |
| `UFAM_CUSTOMER_DEVICE_ID` | default machine when staff open the customer view |
| `TELEMETRY_TZ` | `Asia/Kolkata` |

Generate secrets with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

**Not used any more:** `CUSTOMER_MODE`, `UFAM_USER`, `UFAM_PASS`. Logins are database users now.

---

## 3. PostgreSQL

```sql
CREATE ROLE ufameasy LOGIN PASSWORD '<strong password>';
CREATE DATABASE ufameasy OWNER ufameasy;
```
The schema is created and upgraded by the server at start, or manually with
`python -m server.manage migrate`. Telemetry is kept forever (customer AI
training), so plan disk for about 5 GB per machine per year.

**Backups (required):** nightly `pg_dump -Fc ufameasy > ufameasy_$(date +%F).dump`,
copied off the VPS. Test a restore once.

### First-time data (run inside the server environment)
```bash
python -m server.manage create-user --username "Unnati 5d" --role super_admin   # asks for the password
python -m server.manage seed-tenant --company "PGP Glass" --site "Main Site" --device <pgp device id>
python -m server.manage create-user --username <name> --role customer_viewer --company "PGP Glass"
python -m server.manage list-users
python -m server.manage list-devices
python -m server.manage set-device-name --device <device id> --name "DED Machine"   # name shown in the dashboard
```
Roles: `super_admin`, `operator` (main dashboard + machine control),
`customer_admin`, `customer_viewer` (customer dashboard, own company's machines only).

### Moving existing data from a PC install
```bash
python -m tools.migrate_sqlite_to_pg --params-db <params.db> --telemetry-db <ufameasy_sys.u5d> --device-id <device id>
```
Safe to re-run: rows that already exist are skipped.

---

## 4. Mosquitto

The broker must require a login, because machine commands travel over MQTT.

```conf
# mosquitto.conf
listener 1883
allow_anonymous false
password_file /mosquitto/config/passwd
```
```bash
mosquitto_passwd -c /mosquitto/config/passwd server
mosquitto_passwd    /mosquitto/config/passwd <device_id>      # one account per machine
```
- Server: `MQTT_USERNAME`/`MQTT_PASSWORD`.
- Machine PC (UFAMeasy): `UFAMEASY_MQTT_USERNAME`/`UFAMEASY_MQTT_PASSWORD`.

Topics: `ufameasy/<device_id>/...` (machine → server) and `ufameasy/<device_id>/rmc/cmd` (server → machine).

---

## 5. MediaMTX

Start from the config in use today (`C:\UFAMeasy-Media\mediamtx.yml` on the test PC). On the VPS:
- `rtspAddress: :8554`: machines publish to `rtsp://<VPS Tailscale IP>:8554/machines/<device_id>/main`
- `webrtcAddress: :8889`, `webrtcLocalUDPAddress: :8189`, and
  `webrtcAdditionalHosts: [<VPS Tailscale IP>]` so browsers on Tailscale can connect
- `hlsAddress: :8888`. Public https viewers get HLS through the server's proxy
  (`/api/media/devices/<id>/hls/...`), because WebRTC/UDP does not pass through the Cloudflare tunnel.
- `apiAddress: :9997`, reachable by the server only
- Require a publish password (`authInternalUsers`) so only machines can publish.

---

## 6. Cloudflare and Tailscale

- **cloudflared:** public hostname → `http://server:8000`. WebSockets must be enabled
  (live dashboard uses `/ws`). Then set `UFAM_COOKIE_SECURE=true` and `TRUST_PROXY_HEADERS=1`.
- **Tailscale:** VPS and every machine PC join the same tailnet. Machine PCs reach the VPS
  only through it (MQTT 1883, RTSP 8554, HTTP 8000). Use ACLs to allow only those ports.

---

## 7. Machine PC setup (per machine)

| Setting (Windows user environment) | Value |
|---|---|
| `UFAMEASY_DEVICE_ID` | the machine's id, identical everywhere below |
| `UFAMEASY_MQTT_HOST` / `UFAMEASY_MQTT_PORT` | VPS Tailscale IP / 1883 |
| `UFAMEASY_MQTT_USERNAME` / `UFAMEASY_MQTT_PASSWORD` | this machine's broker account |
| `UFAMEASY_MEDIAMTX_RTSP_URL` | `rtsp://<VPS Tailscale IP>:8554` |
| `UFAMEASY_CAMERA_DSHOW_DEVICE` | camera name, e.g. `USB2.0 HD UVC WebCam` |
| `UFAMEASY_AUTO_START_STREAM` | `1` to start video with UFAMeasy |

The machine PC must run the current UFAMeasy (`production-ready` branch). It sends the
G-code settings header with each job (History → "View job settings") and the machine's
run hours (dashboard "Total run hours"). Older UFAMeasy builds work, but those two stay empty.

**Forwarder** (sends UFAMeasy's logs to the server; starts automatically at logon):
```powershell
copy tools\forwarder.env.example tools\forwarder.env    # then fill CLOUD_URL, API_KEY, DEVICE_ID
powershell -ExecutionPolicy Bypass -File tools\install_forwarder_task.ps1
```
- Log: `%USERPROFILE%\.ufameasy\logs\forwarder.log`. Remove with `... install_forwarder_task.ps1 -Uninstall`.
- If the server is unreachable, the forwarder retries. Nothing is lost, because UFAMeasy's
  local file is the buffer.
- The machine id must also be assigned to its company on the server (`seed-tenant`, §3).

---

## 8. Checks after deployment

| Check | Expected |
|---|---|
| `curl https://<domain>/health` | `{"status":"ok"}` |
| Log in as super_admin | main dashboard; machine appears in the device list |
| Log in as a customer account | customer dashboard, only that company's machine |
| Start a job on the machine | live values move; `sessions` / `runtime_log` rows appear |
| Watch Live Stream | video plays (WebRTC on Tailscale, HLS over https) |
| Customer "Logs" / report | events appear within ~10 s of happening on the machine |
| Restart each container on its own | the others keep running; the server reconnects to MQTT/DB by itself |

---

## 9. Known limits (planned work, not blockers)

- **Single server replica** (see §2). Horizontal scaling needs shared state (Redis) first.
- Customer reports read the whole telemetry history per request. Fine at today's
  volume; must move to SQL time filtering before the history grows into millions of events.
- The ingest rate limit is per client IP (60 requests/min). Behind a proxy, all forwarders
  may share one IP.
- The FTP log code is still in `server/routes.py` but unused. It is removed after the exhibition.
- Users, companies and machine assignment are managed with `python -m server.manage`
  (there is no admin web page yet).
