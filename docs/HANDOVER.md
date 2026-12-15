# UFAMeasy Machine Server — Deployment Handover

For: whoever deploys and runs the server (VPS, Docker, networking).
Code owner: Lavanya. Branch: `lavanya/production-ready`.
Start with [DEVOPS_HANDOVER.md](DEVOPS_HANDOVER.md): who does what and what changed recently.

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
 │   └ event upload              │── HTTP 8080 ───────►│ nginx          (only HTTP entry → server)   │
 │ tailscale                     │◄── HTTP 8080 ───────│ server         (FastAPI: API + dashboards)  │
 └───────────────────────────────┘    (all over        │ postgres       (database)                   │
                                       Tailscale)      │ cloudflared    (public https → nginx:80)    │
                                                       │ tailscale                                   │
 BROWSERS (staff, customers) ── https ─► Cloudflare ──►└─────────────────────────────────────────────┘
```

| Entity | Runs on | Ports | Reachable from | State to persist |
|---|---|---|---|---|
| **nginx** | VPS | 8080/tcp (container :80) | cloudflared; staff and machine PCs via Tailscale | none |
| **server** (`uvicorn server.main:app`) | VPS | 8000/tcp | nginx only | `UFAM_DATA_DIR` (job files, G-code archive) |
| **postgres** 17 | VPS | 5432/tcp | server only | database volume |
| **mosquitto** 2.x | VPS | 1883/tcp | server; machine PCs via Tailscale | none (optional persistence) |
| **mediamtx** 1.21 | VPS | 8554/tcp RTSP in, 8889/tcp + 8189/udp WebRTC, 8888/tcp HLS, 9997/tcp API | 8554: machine PCs via Tailscale. 8888/8889/9997: server. 8889+8189: staff browsers on Tailscale/LAN | recordings folder, if enabled |
| **cloudflared** | VPS | outbound only | — | tunnel credentials |
| **tailscale** | VPS + every machine PC | — | — | node key |
| UFAMeasy: live values, event upload, camera publisher | machine PC | — | — | `~/.ufameasy/` (machine login, upload queue, recordings) |

The two dashboards (main and customer) are **not** separate services. They are static
pages served by the server, and which one a user gets depends on their role.
nginx sits in front of the server: while the server restarts, nginx keeps answering
(page loads get a "reconnecting" page that retries every 5 s, API calls a JSON 503),
and the open dashboard reconnects its WebSocket by itself.

**Never expose to the internet:** postgres 5432, mosquitto 1883, mediamtx 9997, server 8000.
The only public entry point is Cloudflare → nginx. Everything else is reached over Tailscale.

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
| `TELEMETRY_RETENTION_DAYS` | `180` (6 months; `0` keeps telemetry forever) |
| `UFAM_INGEST_KEY` | empty. Old shared upload key; machines use their own password now |
| `UFAM_CONTROL_PASS` | machine-control unlock password (staff) |
| `UFAM_JWT_SECRET` | random secret, 32+ characters |
| `RMC_TRANSFER_SECRET` | random secret, 32+ characters |
| `RMC_SERVER_BASE_URL` | `http://<VPS Tailscale IP>:8080` (nginx), the address machine PCs use to download job files |
| `UFAM_COOKIE_SECURE` | `false`: cookies are marked Secure per request when the browser used https (Cloudflare), so staff can still log in over plain-http Tailscale. `true` forces Secure everywhere (then only the https domain works) |
| `TRUST_PROXY_HEADERS` | `1` (behind nginx) |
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
`python -m server.manage migrate`. Telemetry (`runtime_log`, `slice_data`,
`telemetry_events`) is kept for `TELEMETRY_RETENTION_DAYS` (default 180 = 6 months;
0 keeps everything) and older rows are deleted once a day. Jobs, users and settings
are never deleted. Plan disk for about 2.5 GB per machine at 6 months; raise the
setting (and the disk) if the data is needed longer, e.g. for AI training.

**Backups (required):** nightly `pg_dump -Fc ufameasy > ufameasy_$(date +%F).dump`,
copied off the VPS. Test a restore once. With Docker the `backup` service does the nightly
dump (§10); copying off the VPS is still your job.

### First-time data (run inside the server environment)
```bash
python -m server.manage create-user --username "Unnati 5d" --role super_admin   # asks for the password
python -m server.manage seed-tenant --company "PGP Glass" --site "Main Site" --device <pgp device id>
python -m server.manage create-user --username <name> --role customer_viewer --company "PGP Glass"
python -m server.manage list-users
python -m server.manage list-devices
python -m server.manage share-device --device <device id> --company "Unnati 5D"   # a second company sees it too
python -m server.manage set-device-name --device <device id> --name "DED Machine"   # name shown in the dashboard
```
Roles: `super_admin`, `operator` (main dashboard + machine control),
`customer_admin` (full machine and RMC access for its own company) and
`customer_viewer` (read-only customer dashboard for its own company).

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
acl_file /mosquitto/config/acl
```
The ACL ([`deploy/mosquitto/acl`](../deploy/mosquitto/acl)) limits each machine account to its own
`ufameasy/<device_id>/#` topics, so a machine cannot send another machine's commands or spoof
its data. **The machine account name must equal its device id.**
```bash
mosquitto_passwd -c /mosquitto/config/passwd server
mosquitto_passwd    /mosquitto/config/passwd <device_id>      # one account per machine
```
- Server: `MQTT_USERNAME`/`MQTT_PASSWORD`.
- Machine PC: UFAMeasy uses the device id and password entered in its Connect Machine window. The broker
  account must have the same password as the machine on `/admin`.
- The server ignores messages from machines that are not registered on `/admin` or are disabled, and a
  machine can change only its own jobs.
- The broker can read the accounts from PostgreSQL instead: view `machine_credentials`, see
  [DEVOPS_HANDOVER.md](DEVOPS_HANDOVER.md) section 4.

Topics: `ufameasy/<device_id>/...` (machine → server) and `ufameasy/<device_id>/rmc/cmd` (server → machine).
Session reset is `ufameasy/<device_id>/session/reset` (clears that machine only). The old
unscoped `ufameasy/session/reset` still works without the ACL but clears **every** machine;
the ACL blocks it for machine accounts, so UFAMeasy must publish the scoped topic.

---

## 5. MediaMTX

Start from the config in use today (`C:\UFAMeasy-Media\mediamtx.yml` on the test PC). On the VPS:
- `rtspAddress: :8554`: machines publish to `rtsp://<VPS Tailscale IP>:8554/machines/<device_id>/main`
- `webrtcAddress: :8889`, `webrtcLocalUDPAddress: :8189`, and
  `webrtcAdditionalHosts: [<VPS Tailscale IP>]` so browsers on Tailscale can connect
- `hlsAddress: :8888`. Customers, and anyone on https, get HLS through the server's proxy
  (`/api/media/devices/<id>/hls/...`). It checks the login and the company; MediaMTX's own ports do not.
  WebRTC/UDP does not pass through the Cloudflare tunnel either.
- `apiAddress: :9997`, reachable by the server only
- Require a publish password (`authInternalUsers`) so only machines can publish.

---

## 6. Cloudflare and Tailscale

- **cloudflared:** public hostname → `http://nginx:80`. WebSockets must be enabled
  (live dashboard uses `/ws`). Set `TRUST_PROXY_HEADERS=1` (see `UFAM_COOKIE_SECURE` in §2).
- **Upload limit:** Cloudflare Free/Pro accept at most 100 MB per request, while
  `MAX_JOB_FILE_MB` is 200. Job files over ~95 MB must be uploaded from a browser on
  Tailscale (`http://<VPS Tailscale IP>:8080`); over the public domain they fail with 413.
- **Tailscale:** VPS and every machine PC join the same tailnet. Machine PCs reach the VPS
  only through it (MQTT 1883, RTSP 8554, HTTP 8080). Use ACLs to allow only those ports
  (staff browsers additionally 8889/tcp + 8189/udp for WebRTC video).

---

## 7. Machine PC setup (per machine)

Step by step: [DEPLOY_VPS.md](DEPLOY_VPS.md), Step 6. In short:

1. Register the machine on `/admin` and add its broker account (§4).
2. Join the PC to Tailscale with the tag `tag:ufam-machine`.
3. Fill `<UFAMeasy>\.env` from `.env.example`: server URL, MQTT host, RTSP URL and camera name. Apart from
   the camera name it is the same file on every PC, and it holds no device id or machine password.
4. Start UFAMeasy and enter the device id and password in **Connect Machine**. The login is checked with
   the server and the broker, then stored encrypted (Windows DPAPI).

The PC must run the current UFAMeasy (`lavanya/production-ready` branch). If the server or the network
is down, UFAMeasy queues its events in `~/.ufameasy` and sends them later, the camera reconnects by itself,
and the local recording goes on. Events are sent only while cloud sync is on; older history is not replayed.

---

## 8. Checks after deployment

| Check | Expected |
|---|---|
| `curl https://<domain>/health` | `{"status":"ok"}` |
| Log in as super_admin | main dashboard; machine appears in the device list |
| Log in as a customer account | customer dashboard, only that company's machine |
| Start a job on the machine | live values move; `sessions` / `runtime_log` rows appear |
| Watch Live Stream | video plays (WebRTC on Tailscale, HLS over https) |
| Log in as a customer, Watch Live Stream | video plays (HLS), only for that company's machines |
| Customer "Logs" / report | events appear within ~10 s of happening on the machine |
| Restart each container on its own | the others keep running; the server reconnects to MQTT/DB by itself |

---

## 9. Known limits (planned work, not blockers)

- **Single server replica** (see §2). Horizontal scaling needs shared state (Redis) first.
- Customer reports read the whole telemetry history per request. Fine at today's
  volume; must move to SQL time filtering before the history grows into millions of events.
- The upload rate limit is per machine.
- All machines share one video publish password, so a machine that has it could publish under
  another machine's name.
- The FTP log code is still in `server/routes.py` but unused. It is removed after the exhibition.
- Organisations, machines and users are managed on `/admin` (super_admin). A new machine's
  MQTT account is still added to the broker's `passwd` by hand, with the command that page shows,
  unless the broker reads PostgreSQL ([DEVOPS_HANDOVER.md](DEVOPS_HANDOVER.md) section 4).

---

## 10. Docker deployment (VPS)

Files: [`docker-compose.yml`](../docker-compose.yml), [`Dockerfile`](../Dockerfile), [`deploy/`](../deploy).
Services: `nginx`, `server`, `postgres`, `backup`, `mosquitto`, `mediamtx`, and optionally
`cloudflared` (only with `COMPOSE_PROFILES=cloudflare` in `.env`). Each one restarts
on its own (`restart: unless-stopped`); nginx starts even when the server is down.

### Prerequisites on the VPS
- Docker Engine with the compose plugin.
- Tailscale installed **on the host** (`tailscale up`), so containers can reach machine PCs
  and the published ports can bind to the Tailscale IP. Start Docker after Tailscale
  (`systemctl edit docker` → `After=tailscaled.service`), or binding to that IP fails at boot.
- No inbound firewall rule needed for the public internet: Cloudflare connects outbound.

### First start
```bash
cp .env.example .env            # values from §2, plus POSTGRES_PASSWORD, TAILSCALE_IP (Cloudflare optional)
cp deploy/mediamtx/mediamtx.yml.example deploy/mediamtx/mediamtx.yml   # or the tested config, §5
docker run --rm -v "$PWD/deploy/mosquitto:/c" eclipse-mosquitto:2 mosquitto_passwd -c -b /c/passwd server '<pw>'
docker run --rm -v "$PWD/deploy/mosquitto:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd <device_id> '<pw>'
docker compose up -d --build
docker compose exec server python -m server.manage create-user --username "Unnati 5d" --role super_admin
```
Optional public access: set `COMPOSE_PROFILES=cloudflare` and `CLOUDFLARE_TUNNEL_TOKEN` in `.env`,
point the tunnel's public hostname to `http://nginx:80`, then `docker compose up -d`.

### Day to day
| Task | Command |
|---|---|
| Status / health | `docker compose ps` |
| Logs | `docker compose logs -f server` (or `nginx`, `mosquitto`, …) |
| Deploy new code | `git pull && docker compose up -d --build server` (nginx keeps serving the offline page meanwhile) |
| Restart one service | `docker compose restart <service>` |
| Backups | automatic: the `backup` service dumps nightly at `BACKUP_HOUR_UTC` (default 20 = 01:30 IST) to `./backups`, keeps `BACKUP_KEEP_DAYS` (7). Copy `./backups` off the VPS (e.g. rclone cron) |
| Backup now | `docker compose exec backup sh -c 'pg_dump -Fc -f /backups/ufameasy_manual_$(date -u +%F_%H%M).dump'` |
| Restore | `docker compose exec -T postgres pg_restore -U ufameasy -d ufameasy --clean --if-exists < backups/<file>.dump` |
| Management commands | `docker compose exec server python -m server.manage <command>` |

### Persistent data (Docker volumes)
`postgres-data` (database), `server-data` (`UFAM_DATA_DIR`: job files, G-code archive),
`mosquitto-data`. `docker compose down` keeps them; `down -v` deletes them.

