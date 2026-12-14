# DevOps handover: start here

For the engineer who runs the VPS. Updated 14 December 2026.

This page covers what changed since your `ADMIN_MACHINES_SPEC.md`, what you receive, and what is left for you. The full VPS steps are in [DEPLOY_VPS.md](DEPLOY_VPS.md); the design and every setting are in [HANDOVER.md](HANDOVER.md).

**Deploy from branch `lavanya/production-ready`.** It already contains everything from `sanjay/docker-deploy`.

## 1. Who does what

| Task | Who |
| --- | --- |
| Server code, database migrations, dashboards, `/admin` page | Lavanya |
| UFAMeasy on the machine PCs, camera, "Connect Machine" window | Lavanya |
| Register companies, machines and users on `/admin` | Lavanya (super admin) |
| VPS, Docker, firewall, Tailscale, Cloudflare, backups copied off the VPS | DevOps |
| MQTT broker and its machine accounts | DevOps (section 4) |
| MediaMTX on the VPS and its publish password | DevOps |

## 2. What each side gives the other

Send passwords through a password manager or in person. Never put them in git, email or chat.

**Lavanya gives DevOps**

- [ ] Read access to the repository, with the branch pushed
- [ ] The list of machines: device ID, company, site
- [ ] For each new machine: device ID and password, if you add broker accounts by hand (section 4, option A)
- [ ] Tailscale logins of the staff who need access

**DevOps gives Lavanya**

- [ ] The VPS Tailscale IP
- [ ] The MediaMTX publish password
- [ ] One single-use Tailscale key per machine PC, tagged `tag:ufam-machine`
- [ ] Dashboard address, and the public address if Cloudflare is enabled

The IP and the publish password go into UFAMeasy's `.env`, which is the same file on every machine PC.

## 3. Your spec: what is done

| Item in your spec | Status |
| --- | --- |
| `/admin` page for companies, machines and users, super admin only | Done |
| Add, rename, enable/disable and move a machine; new password; audit log | Done |
| Password shown once, only its argon2id hash stored | Done |
| `machine_credentials` readable by the broker | Done, as a read-only **view** with the columns you listed (migration `0008`) |
| `mosquitto-go-auth` in Docker, config, database role | **Yours**, section 4 |
| Remove machine accounts from `deploy/mosquitto/passwd` | **Yours**, after section 4, option B |

Differences from your spec:

- `machine_credentials` is a view because a machine may have more than one password on record. The real table is `device_credentials`. The view shows the newest valid password of each machine.
- A machine uses the same password for MQTT and for telemetry upload. The shared `UFAM_INGEST_KEY` is no longer needed. Leave it empty, with `UFAM_ALLOW_LEGACY_INGEST_KEY=0`.
- The operator types the device ID and password into UFAMeasy's **Connect Machine** window. Neither goes into `.env`.
- There is no separate forwarder program any more. UFAMeasy uploads its own events.

## 4. MQTT machine logins: choose one

### Option A: password file (works today)

Nothing to build. When a machine is added, `/admin` shows a command that creates its broker account. Run it on the VPS in the project folder; it also makes the broker reload its accounts. Run it again after every password change.

Until that command has run, UFAMeasy's Connect Machine window shows "The MQTT broker refused this machine".

### Option B: the broker reads Postgres (your spec)

No command per machine. Two things to know first:

- The `mosquitto-go-auth` README says the project was **archived on 08/06/2025**. Decide whether you accept a plugin that gets no more fixes.
- Our hashes look like `$argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>`. The plugin's source reads exactly this format. We have **not** run the plugin itself, so test one login before switching.

**Database role.** Open `docker compose exec postgres psql -U ufameasy` and run:

```sql
CREATE ROLE mosquitto_auth LOGIN PASSWORD '<new password>';
GRANT CONNECT ON DATABASE ufameasy TO mosquitto_auth;
GRANT USAGE ON SCHEMA public TO mosquitto_auth;
GRANT SELECT ON machine_credentials TO mosquitto_auth;
```

**Plugin settings** (starting point; check the keys against the README of the image version you use):

```conf
auth_opt_backends files, postgres
auth_opt_hasher argon2id

auth_opt_pg_host postgres
auth_opt_pg_port 5432
auth_opt_pg_dbname ufameasy
auth_opt_pg_user mosquitto_auth
auth_opt_pg_password <password from above>
auth_opt_pg_sslmode disable
auth_opt_pg_userquery SELECT password_hash FROM machine_credentials WHERE device_id = $1 AND enabled LIMIT 1
auth_opt_pg_aclquery SELECT 'ufameasy/' || device_id || '/#' FROM machine_credentials WHERE device_id = $1 AND enabled AND $2 = $2

auth_opt_cache true
auth_opt_auth_cache_seconds 30
auth_opt_acl_cache_seconds 30
```

Both queries were checked against the view on PostgreSQL 17.

Watch for these:

- **`files` backend.** Keep only the `server` account in it. Remove the line `pattern readwrite ufameasy/%u/#` from its ACL file, or a disabled machine may still pass the topic check.
- **The `server` password line.** The plugin has its own hash format and a tool to create it. Do not assume a line made by `mosquitto_passwd` will work.

## 5. Behaviour you will notice on the server

- **Register first.** MQTT messages from a machine that is not on `/admin`, or is disabled, are ignored. The server logs this once per machine every 10 minutes. This includes `test_machine`: add it on `/admin`.
- **Disabling** a machine stops its data within about 5 seconds, even while its broker account still exists.
- **Companies see only their own machines**, in lists, history, files, live values and video. A machine can be shown to a second company:

  ```bash
  docker compose exec server python -m server.manage share-device --device device_001 --company "Unnati 5D"
  ```

- **Migrations** `0007` and `0008` run by themselves when the server starts. Take a backup first (`DEPLOY_VPS.md`, Day-to-day operations).
- Run **one** server container only. Live state is kept in memory.

## 6. Live video

```
camera → UFAMeasy (ffmpeg) → RTSP 8554 → MediaMTX ─┬→ staff: WebRTC 8889/tcp + 8189/udp, over Tailscale
                                                   └→ customers: HLS through the server, port 8080
```

- Each machine publishes to `machines/<device_id>/main`.
- Customers always get video through the server, which checks their login and company. They never need 8888, 8889 or 8189.
- **Ports 8888 and 8889 have no login of their own.** Keep 8888 and 9997 inside Docker, and allow 8889 and 8189 for staff only in the Tailscale policy.
- The server must reach MediaMTX's API on 9997. Otherwise the dashboard cannot tell whether a camera is live.
- If the VPS or the connection drops, UFAMeasy reconnects by itself. The recording on the machine PC continues meanwhile.
- **Known limit:** all machines share one publish password, so a machine that has it could publish under another machine's name.
- CPU use with many customers watching at once has not been measured on a VPS.

## 7. Accept the deployment

Do the full list in `DEPLOY_VPS.md`, Step 8, plus these:

- [ ] Add a company and a machine on `/admin`. In UFAMeasy, **Connect Machine** shows three green ticks.
- [ ] A wrong password is refused, and nothing is saved on the PC.
- [ ] Log in as two companies. Each sees only its own machines, data and video.
- [ ] Stop the camera. The dashboard shows "Camera offline" within about 5 seconds, and the picture returns by itself.
- [ ] Disable the machine on `/admin`. Its live values stop.
- [ ] Run `docker compose restart server`. The machine stays connected to the broker.

## 8. What was tested, and what was not

| Tested on a Windows PC, December 2026 | Not tested yet |
| --- | --- |
| Server test suite on SQLite and PostgreSQL 17 | Anything on the VPS |
| Login, MQTT with the password file and ACL, two companies, live video in Chrome (WebRTC and HLS), camera loss and recovery | `mosquitto-go-auth` |
| Real webcam through UFAMeasy's camera code, including a 15 s server outage | Video over Tailscale and through Cloudflare |
| Upgrading an existing database to `0008` | Many viewers at the same time |
