# UFAMeasy server: VPS deployment runbook

This runbook takes the `lavanya/production-ready` branch to a running server. The commands assume a Debian 12 VPS. Do a full rehearsal on a local Linux VM first (Step 0). Who does what, and what changed recently, is in `docs/DEVOPS_HANDOVER.md`. The background and design are in `docs/HANDOVER.md`, sections 1 to 10.

## Before you start

Collect these before you log in to the VPS. Anything secret goes only into the VPS `.env` file. Never put it in git or in chat.

| Item | Where it comes from | Used in |
| --- | --- | --- |
| Debian 12 VPS with root or sudo SSH access | your VPS provider | Step 2 onward |
| The provider's web console (VNC or serial) login | your VPS provider | fallback if SSH locks you out (Step 2.5) |
| Tailscale account with admin rights on the tailnet | login.tailscale.com | Step 1, Step 2, Step 6 |
| Device id of every machine, and the company each one belongs to | Lavanya | Step 7 |
| 6 secrets: JWT, control password, RMC transfer, Postgres, the server's MQTT password, video publish password | you generate them in Step 4 | Step 4 |

You do **not** need a domain or a Cloudflare account. Phase 1 runs on Tailscale only. Public access through Cloudflare is an optional Phase 2 at the end.

When you finish, everything (machine PCs, staff and customers) reaches the VPS over Tailscale. Nothing listens on the public internet, not even SSH.

```
                                       VPS (Docker, Debian 12)
Staff + customers ── Tailscale ── HTTP 8080 ─► nginx ─► server ─┬─► postgres ◄── backup (nightly)
(Tailscale app)                                  ▲              ├─► mosquitto :1883
                                                 │              └─► mediamtx  :8554
Machine PCs ──────── Tailscale ── HTTP 8080 ─────┘
(tag:ufam-machine)       ├─ MQTT 1883 ─► mosquitto
                         └─ RTSP 8554 ─► mediamtx

Phase 2 (optional): Browsers ── https ── Cloudflare ─► cloudflared ─► nginx
```

The server's port 8000 and Postgres are never published. Every web request goes through nginx, which keeps answering while the server restarts. The Tailscale policy (Step 1) decides who can reach which port. The dashboard's login then decides which machines each person sees, and customers see only their own company's machines.

## Step 0: Rehearse on a local VM

The advice from the review meeting was to deploy once on a throwaway Linux VM before touching the VPS. Mistakes there cost nothing, and you can rebuild the VM in minutes.

1. Create a Debian 12 VM on your PC with VirtualBox, Hyper-V or VMware: 2 CPUs, 4 GB RAM and a 30 GB disk are enough.
2. Follow Steps 1 to 8 on it exactly as written, but give it the tag `tag:ufam-server` under a name like `ufam-test`.
3. Point one machine PC at the VM's Tailscale IP, run a job, and check the Step 8 list.
4. When everything passes, remove the VM from the tailnet (admin console → Machines → ⋯ → Remove) and repeat on the VPS. Then point the machine PC at the VPS's Tailscale IP.

## Step 1: Set up the tailnet policy

Tags give each kind of device a role in your tailnet. The policy then allows only the ports each role needs. Without a policy, every device on the tailnet can reach every other device, including other clients' machine PCs.

In the Tailscale admin console, open **Access controls** and replace the policy with the one below. Put your staff's Tailscale logins in `group:staff`. Add a customer's logins to `group:customers` when you onboard that customer (Step 7).

```json
{
  "tagOwners": {
    "tag:ufam-server":  ["autogroup:admin"],
    "tag:ufam-machine": ["autogroup:admin"]
  },
  "groups": {
    "group:staff":     ["staff-login@example.com"],
    "group:customers": []
  },
  "acls": [
    // Staff: everything on the server (SSH, dashboard, video), and remote access to machine PCs.
    {"action": "accept", "src": ["group:staff"], "dst": ["tag:ufam-server:*", "tag:ufam-machine:*"]},
    // Machine PCs: telemetry upload (8080), MQTT (1883), camera publish (8554). Nothing else.
    {"action": "accept", "src": ["tag:ufam-machine"], "dst": ["tag:ufam-server:8080,1883,8554"]},
    // Customers: the dashboard only. Their own machines are chosen by their login, not by the network.
    {"action": "accept", "src": ["group:customers"], "dst": ["tag:ufam-server:8080"]}
  ],
  "tests": [
    {"src": "tag:ufam-machine", "accept": ["tag:ufam-server:1883"], "deny": ["tag:ufam-server:22", "tag:ufam-machine:3389"]}
  ]
}
```

What this gives you:

- Machine PCs cannot reach each other, so one client's PC can never see another client's.
- Customers reach only port 8080 on the server. Live video ports (8889, 8189) are staff-only for now, because MediaMTX has no login of its own. Customers get video through the server on port 8080, which checks their login.
- Tagged devices do not expire, so the VPS and the machine PCs do not drop off the tailnet every 180 days.

## Step 2: Prepare the VPS

Install the basics, Docker and Tailscale. Then close every public port, SSH included.

1. Log in as root, or as a user with sudo, and install the basics. A minimal Debian image may not have `curl`, `sudo` or `ufw`:

```bash
apt update && apt upgrade -y
apt install -y curl ca-certificates sudo ufw git
```

2. Install Docker with the compose plugin:

```bash
curl -fsSL https://get.docker.com | sh
usermod -aG docker <your-user>   # then log out and back in as that user
docker compose version           # must print v2.x
```

3. Install Tailscale and join the tailnet with the server tag:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --advertise-tags=tag:ufam-server --hostname=ufam-vps
tailscale ip -4                  # write this down: it is TAILSCALE_IP
```

4. Make Docker wait for Tailscale, so that at boot its ports can bind to the Tailscale IP. Run `sudo systemctl edit docker`, paste the lines below, save, then run `sudo systemctl daemon-reload`:

```ini
[Unit]
After=tailscaled.service
Wants=tailscaled.service
```

5. Firewall: allow SSH **only over Tailscale**, and nothing from the internet:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow in on tailscale0 to any port 22 proto tcp
sudo ufw allow 41641/udp         # Tailscale direct connections (optional; it falls back to relays)
sudo ufw enable
```

Before you close your current SSH session, open a **second** terminal on a staff PC that is on Tailscale and run `ssh <user>@<TAILSCALE_IP>`. Close the first session only when that works. If you lock yourself out, log in through the provider's web console and run `sudo ufw disable`.

If the provider has its own firewall panel, block everything inbound there as well.

Docker's published ports bypass ufw. That is why the compose file binds every port to `127.0.0.1` or to the Tailscale IP, and never to the public address.

## Step 3: Get the code onto the VPS

Lavanya must push the branch and give the VPS read access first: add a deploy key, or clone over HTTPS with a token.

```bash
git clone -b lavanya/production-ready git@github.com:Lavanyagawas1296/Ufameasy-Machine-Server.git ~/ufameasy
cd ~/ufameasy
git log --oneline -1             # compare with the commit Lavanya names
```

All later commands run from `~/ufameasy`.

## Step 4: Configure secrets, MQTT accounts and video

Three files must exist before the first start: `.env`, `deploy/mosquitto/passwd` and `deploy/mediamtx/mediamtx.yml`. git ignores all three.

### 4.1 The `.env` file

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # run once per secret
nano .env
```

Set the values in the table below. Compose fills `MQTT_HOST`, `MEDIAMTX_HOST` and `UFAM_DATA_DIR` itself, so leave those as they are. It does **not** fill `DATABASE_URL`.

| Variable | Value |
| --- | --- |
| `UFAM_JWT_SECRET` | new secret |
| `UFAM_CONTROL_PASS` | the password staff use to unlock machine control |
| `RMC_TRANSFER_SECRET` | new secret |
| `UFAM_INGEST_KEY`, `UFAM_ALLOW_LEGACY_INGEST_KEY` | leave empty and `0`; every machine has its own password now |
| `POSTGRES_PASSWORD` | new secret. It must be URL-safe, and the generator above gives URL-safe characters |
| `DATABASE_URL` | `postgresql+psycopg://ufameasy:<POSTGRES_PASSWORD>@postgres:5432/ufameasy`, with the same password as the line above |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | `server` / the password you give it in 4.2 |
| `TAILSCALE_IP` | from Step 2.3 |
| `RMC_SERVER_BASE_URL` | `http://<TAILSCALE_IP>:8080` |
| `PUBLIC_MACHINE_HOST` | `<TAILSCALE_IP>` (used by the admin page) |
| `UFAM_COOKIE_SECURE` | `false` (visitors on https still get Secure cookies) |
| `TRUST_PROXY_HEADERS` | `1` |
| `TELEMETRY_RETENTION_DAYS` | `180` (6 months; see "Data retention and disk") |
| `BACKUP_KEEP_DAYS` | `7` |
| `COMPOSE_PROFILES`, `CLOUDFLARE_TUNNEL_TOKEN` | leave empty (Phase 2 only) |
| `TEST_DATABASE_URL` | leave empty |
| `UFAM_CUSTOMER_DEVICE_ID`, `CUSTOMER_MACHINE_LABEL`, `TELEMETRY_TZ` | as for your setup |

Then lock the file down with `chmod 600 .env`.

### 4.2 MQTT accounts

Create the server's account here. Machine accounts are added later, with the command the admin page shows (Step 7). To let the broker read the accounts from Postgres instead, see `docs/DEVOPS_HANDOVER.md`, section 4. A machine's **username must be exactly its device id**. The broker's ACL lets a machine use only its own `ufameasy/<device_id>/...` topics, so if the username differs from the device id, that machine's data is blocked.

```bash
docker run --rm -v "$PWD/deploy/mosquitto:/c" eclipse-mosquitto:2 mosquitto_passwd -c -b /c/passwd server '<server-password>'
sudo chown 1883:1883 deploy/mosquitto/passwd && sudo chmod 600 deploy/mosquitto/passwd
```

`-c` creates the file. Never use it again afterwards, because it wipes any accounts already in the file.

### 4.3 Video (MediaMTX)

Create this file **before** the first `docker compose up`. If it is missing, Docker creates a folder with that name instead, and MediaMTX will not start.

```bash
cp deploy/mediamtx/mediamtx.yml.example deploy/mediamtx/mediamtx.yml
nano deploy/mediamtx/mediamtx.yml
```

Replace `REPLACE_WITH_VPS_TAILSCALE_IP` and `REPLACE_WITH_PUBLISH_PASSWORD`. If the test PC's config (`C:\UFAMeasy-Media\mediamtx.yml`) has other settings you rely on, merge them in.

## Step 5: Start the stack and create the first admin

The first build takes a few minutes. After that, each service starts in seconds. The server creates the database tables itself when it starts.

```bash
docker compose config --quiet     # checks .env; prints nothing when all is set
docker compose up -d --build
docker compose ps                 # 6 services "running"; server and postgres "healthy"
docker compose logs -f server     # Ctrl+C to leave; look for the MQTT connection and no tracebacks
```

The 6 services are `nginx`, `server`, `postgres`, `backup`, `mosquitto` and `mediamtx`. `cloudflared` runs only when you enable Phase 2.

Create the first admin. The command asks for the password twice.

```bash
docker compose exec server python -m server.manage create-user --username "Unnati 5d" --role super_admin
docker compose exec server python -m server.manage create-user --username <staff-name> --role operator
docker compose exec server python -m server.manage list-users
```

Roles:

- `super_admin`: full access.
- `operator`: the main dashboard and machine control.
- `customer_admin`: full machine and Remote Machine Control access for its own company; can manage that company's viewers.
- `customer_viewer`: read-only customer dashboard for its own company.

Customers and their machines are added in Step 7.

To move data from an existing PC install, copy `params.db` and `ufameasy_sys.u5d` to the VPS and follow HANDOVER section 3 (`tools.migrate_sqlite_to_pg`). Run it with `docker compose exec server`.

## Step 6: Set up each machine PC

Do Step 7 first for a new client: the machine must exist on `/admin`, and its broker account on the VPS, before UFAMeasy can connect. The web port is **8080** (nginx), not 8000 as in older notes.

1. In the Tailscale admin console, open **Settings → Keys → Generate auth key**:
   - turn **Reusable** off;
   - set **Tags** to `tag:ufam-machine`;
   - set the expiry to 1 day.

   Use one key per PC.
2. On the PC, install Tailscale. Then, in an administrator PowerShell, run:

```powershell
tailscale up --auth-key=<tskey-auth-...> --hostname=<device_id> --unattended
ping <TAILSCALE_IP>
```

   `--unattended` keeps Tailscale connected when nobody is logged in to Windows. The hostname makes the PC easy to find in the admin console.

3. In the UFAMeasy folder, copy `.env.example` to `.env` and fill in the addresses. Apart from the camera name, the file is the same on every machine PC, and it holds no device id and no machine password:

| Variable | Value |
| --- | --- |
| `UFAMEASY_CLOUD_URL` | `http://<TAILSCALE_IP>:8080` |
| `UFAMEASY_MQTT_HOST` / `UFAMEASY_MQTT_PORT` | `<TAILSCALE_IP>` / `1883` |
| `UFAMEASY_MEDIAMTX_RTSP_URL` | `rtsp://publisher:<publish-password>@<TAILSCALE_IP>:8554` |
| `UFAMEASY_CAMERA_DSHOW_DEVICE` | the camera name, e.g. `USB2.0 HD UVC WebCam` |
| `UFAMEASY_AUTO_START_STREAM` | `1` |

   Windows environment variables with the same names win over this file. Remove old ones from earlier installs.

4. Start UFAMeasy. On a new PC the **Connect Machine** window opens after login; later it is in the menu bar. Enter the device id and password from `/admin`, or use **Paste from admin page**, and press **Connect**. UFAMeasy checks the login with the server and with the MQTT broker, and saves it only if both accept it. The password is stored encrypted with Windows DPAPI.

UFAMeasy then sends live values, events and video by itself. No separate forwarder is installed. If an older install left one, remove it: `Unregister-ScheduledTask -TaskName "UFAMeasy Forwarder"`.

## Step 7: Onboard a new client

Each client organisation is a company on the server. Its users see only the machines assigned to that company. Repeat this checklist for every new client, and for every new machine an existing client gets.

Open `http://<TAILSCALE_IP>:8080/admin` and log in as a `super_admin`.

- [ ] **Organisation.** **Organisations → Add organisation**, with the name exactly as it should appear.
- [ ] **Machines.** **Machines → Add machine** for each one: device id (small letters, digits, `_ -`), friendly name, organisation and site.
- [ ] **Copy the two blocks** in the box that opens. They are shown once.
  - The first holds the device id and password for UFAMeasy's Connect Machine window (Step 6.4). Do not put the password into `.env`, whatever the box says.
  - The second is run on the VPS, in `~/ufameasy`. It adds the machine's MQTT account and makes the broker reload its accounts; nobody is disconnected.
- [ ] **Machine PCs.** Do Step 6 on each one, with a new single-use key.
- [ ] **Customer logins.** **Users → Add user**: one `customer_admin` for the client, plus a `customer_viewer` for anyone else.

- [ ] **Network access for the customer's people.** Invite each person to the tailnet (admin console → **Users → Invite**). Add their login to `group:customers` in the Step 1 policy, and send them `http://<TAILSCALE_IP>:8080`. If you have done Phase 2, send them the public URL instead and skip the invite.
- [ ] **Check.** Log in as the new customer and confirm that you see this client's machines and no others. Then run a job on one machine and watch the values move.

## Step 8: Verify the deployment

Tick each check in order. A failure points to the step to revisit, and the Troubleshooting table covers the usual causes.

- [ ] On the VPS, `curl http://127.0.0.1:8080/nginx-health` prints `ok` (nginx is up).
- [ ] From a staff laptop on the tailnet, `http://<TAILSCALE_IP>:8080/health` shows `{"status":"ok"}`, and `http://<TAILSCALE_IP>:8080` opens the login page.
- [ ] From outside the tailnet (e.g. a phone on mobile data), the VPS's public IP answers nothing on ports 22, 8080 and 1883.
- [ ] Logging in as the super_admin shows the main dashboard.
- [ ] Logging in as a customer shows only that company's machines.
- [ ] Restart test:
  - run `docker compose stop server` and reload the page: the "Machine server is restarting" page appears;
  - run `docker compose start server`: within about 10 s the dashboard comes back by itself.
- [ ] MQTT reaches the server: while a machine is on, `docker compose exec mosquitto mosquitto_sub -u server -P '<server-password>' -t 'ufameasy/#' -v` shows its messages.
- [ ] The ACL holds: when one machine publishes to another machine's topic, nothing appears in that `mosquitto_sub`. For example: `docker compose exec mosquitto mosquitto_pub -u <device_a> -P '<pw>' -t 'ufameasy/<device_b>/test' -m hi`.
- [ ] A job on the machine moves the live values on the dashboard.
- [ ] Live Stream plays for staff (WebRTC over Tailscale) and for a customer login (HLS through the server).
- [ ] With the camera stopped, the dashboard shows "Camera offline"; when it starts again, the picture returns by itself.
- [ ] Customer Logs show new events within about 10 s, which means UFAMeasy's upload works.
- [ ] `docker compose logs server` shows `[DB] Telemetry retention: 180 days` at startup.
- [ ] `docker compose logs backup` shows `next backup in ... s`, and the next morning a `.dump` file is in `./backups`.

## Phase 2 (optional): public access through Cloudflare

Do this only when customers should reach the dashboard without installing Tailscale. It needs a domain whose DNS is on Cloudflare. A free Cloudflare account is enough. The tunnel connects outbound from the VPS, so no port opens.

1. In Cloudflare, open **Zero Trust → Networks → Tunnels → Create a tunnel**. Choose **Cloudflared** and give it a name, e.g. `ufameasy-vps`.
2. On the install screen, choose **Docker**. Copy only the long token that follows `--token`. Do not run the command it shows: the compose file runs `cloudflared` for you.
3. In `.env`, set:

```bash
COMPOSE_PROFILES=cloudflare
CLOUDFLARE_TUNNEL_TOKEN=<the token>
```

   Then run `docker compose up -d`. `docker compose ps` now lists `cloudflared` as well.

4. Add a **public hostname**: subdomain `ufam`, your domain, service type **HTTP**, URL **`nginx:80`**.
5. In the domain's dashboard (not Zero Trust), check that **Network → WebSockets** is on. The live dashboard needs it.
6. Add a cache rule: **Caching → Cache Rules → Create rule**, hostname equals `ufam.<your-domain>`, action **Bypass cache**. Without this rule, Cloudflare caches the dashboard's `.js` and `.css` files, which the server serves only to logged-in users.
7. Check that `curl https://ufam.<your-domain>/health` prints `{"status":"ok"}`.

Optionally, put **Zero Trust → Access** in front of the hostname. This adds a second login (an email code or company SSO) before anyone reaches the dashboard.

Limits to know:

- Cloudflare's Free and Pro plans reject uploads over 100 MB. Upload job files larger than about 95 MB from a browser on Tailscale (`http://<TAILSCALE_IP>:8080`).
- Before you send live video through the tunnel, check Cloudflare's current terms on video.

## Troubleshooting

Start with `docker compose ps` and `docker compose logs --tail 100 <service>`. Most of the problems below show up there first.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `docker compose` stops with "set TAILSCALE_IP" (or another variable) | a required value is empty in `.env` | fill it in, then run `docker compose config --quiet` again |
| "cannot assign requested address" when a port binds | Docker started before Tailscale, or the IP in `.env` is wrong | check `tailscale ip -4`, then `sudo systemctl restart docker` (Step 2.4 prevents this at boot) |
| `tailscale up` says the tag is not permitted | the Step 1 policy is missing or not saved | save the policy with `tagOwners`, then run `tailscale up` again |
| SSH over Tailscale times out | your laptop is not in `group:staff`, or ufw has no `tailscale0` rule | fix the policy (Step 1) or ufw (Step 2.5) through the provider's web console |
| `mediamtx` keeps restarting, and its log says the config is a directory | the first `up` ran before `mediamtx.yml` existed | `docker compose stop mediamtx`, delete the empty `deploy/mediamtx/mediamtx.yml` folder, do Step 4.3, then `docker compose up -d mediamtx` |
| `server` keeps restarting | `UFAM_JWT_SECRET` is missing, or Postgres is not ready | `docker compose logs server`; Postgres must show `healthy` |
| Login loops back to the login page over Tailscale | `UFAM_COOKIE_SECURE=true` | set it to `false`, then `docker compose up -d server` |
| A customer cannot open the dashboard | they are not on the tailnet, or not in `group:customers` | Step 7, network access |
| A customer sees no machines | their company has no machines assigned, or the company name differs | `docker compose exec server python -m server.manage list-devices`, then assign the machine on `/admin` |
| A machine's data never arrives, and the server log says "Ignoring messages from unregistered machine" (or "disabled") | it is not on `/admin`, or is disabled there | add or enable it on `/admin` |
| UFAMeasy's Connect Machine window: "The server refused this device ID and password" | wrong password, or the machine is disabled | **New password** on `/admin`, then connect again |
| Connect Machine window: "The MQTT broker refused this machine" | its broker account is missing or has an older password | run the command from `/admin` (Step 7) |
| Dashboard shows "The video service is not running" | the server cannot reach MediaMTX's API on port 9997 | `docker compose logs mediamtx`; check `api: yes` in `mediamtx.yml` |
| A machine's data never arrives | its MQTT username is not its device id, the password is wrong, or the PC is not tagged `tag:ufam-machine` | `docker compose logs mosquitto` shows the refused login or denied topic; the admin console shows the PC's tags |
| Page shows "Machine server is restarting" for minutes | the server container is down | `docker compose logs server`, then `docker compose up -d server` |
| Phase 2: dashboard loads but live values never move | WebSockets are off in Cloudflare | Phase 2, item 5 |
| Phase 2: job upload fails with 413 | it is over Cloudflare's 100 MB limit | upload over Tailscale instead |

## Day-to-day operations

Every service restarts on its own. These are the commands you run by hand, all from `~/ufameasy`.

| Task | Command |
| --- | --- |
| Status | `docker compose ps` |
| Logs | `docker compose logs -f server` (or `nginx`, `mosquitto`, `mediamtx`, `backup`, `cloudflared`) |
| Deploy new code | `git pull` (or a new bundle, Step 3), then `docker compose up -d --build server`; nginx shows the restarting page meanwhile |
| Restart one service | `docker compose restart <service>` |
| Update the other images | `docker compose pull && docker compose up -d` |
| Back up now | `docker compose exec backup sh -c 'pg_dump -Fc -f /backups/ufameasy_manual_$(date -u +%F_%H%M).dump'` |
| Restore a backup | `docker compose exec -T postgres pg_restore -U ufameasy -d ufameasy --clean --if-exists < backups/<file>.dump` |
| Add a client or machine | Step 7 |
| Add a user | `docker compose exec server python -m server.manage create-user ...` |
| Disk use | `df -h /`, `docker system df` and `du -sh backups` |
| Stop everything | `docker compose down` (keeps the data; `down -v` deletes the volumes and all data) |

## Data retention and disk

- **Telemetry.** This covers the live values, slice data and events. The server keeps them for `TELEMETRY_RETENTION_DAYS` days (180, i.e. 6 months) and deletes older rows once a day. Jobs, users, companies and settings are never deleted.
  - To keep data longer, raise the number in `.env` and run `docker compose up -d server`. Set it to `0` to keep everything.
  - Budget roughly 2.5 GB of database per machine at 6 months, plus backups.
- **Backups.** A backup lands in `~/ufameasy/backups` every night at 01:30 IST. Each one is kept for `BACKUP_KEEP_DAYS` days (7).
  - Backups sit on the same disk as the database, so also copy them off the VPS, for example with an `rclone` cron job to cloud storage.
  - Test a restore once on the Step 0 VM.
- **Disk alert.** Add a cron line that warns you before the disk fills up, for example a daily `df` check that writes to the system log when usage passes 80%:

```bash
( crontab -l 2>/dev/null; echo '0 6 * * * [ $(df --output=pcent / | tail -1 | tr -dc 0-9) -gt 80 ] && logger -t ufameasy "disk over 80%"' ) | crontab -
```
