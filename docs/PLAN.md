# Multi-tenant plan: machine registration, customer access, forwarder

Status: mostly done, updated 2026-12-14. Owner: Lavanya. Written 2026-12-12.
This is the working plan and its history. To deploy, read `docs/DEVOPS_HANDOVER.md`.

Done since it was written (2026-12-14):

- **Connect Machine window** in UFAMeasy: device id + password, checked with the server and the broker, then stored encrypted.
- **B4 finished:** MQTT from unregistered or suspended machines is ignored, and a machine can change only its own jobs.
- **B6, server side:** PostgreSQL view `machine_credentials` for the broker (migration `0008`). Switching the broker to it is the DevOps engineer's decision.
- **Company scoping** (migration `0007`): job files, G-code lookup and live updates are limited to the company's machines. `share-device` shows one machine to a second company.
- **Live video:** customers always get HLS through the server; the dashboard shows the real camera state; UFAMeasy's camera reconnects by itself.

Still open: B3 (printable sheet), B8 (consent record), section 6 (retention decision), section 10 (terms), one video publish password for all machines, and the PGP admin view (waiting for a decision).

Follows the architecture review of 11 Dec 2026 and the deployment work in
`d599727` / `48cacf1` (Docker behind nginx, telemetry retention, `docs/DEPLOY_VPS.md`).

## 1. Goal

One machine server serves every customer. Login decides which machines a person
sees. A machine is registered by a super admin **before** it sends any data.

```
super admin  -> company
             -> machine under that company (device id + password)
             -> machine appears in the dashboard immediately, EMPTY
             -> customer login (its own id, never the device id)
customer     -> logs in -> dropdown of that company's machines -> own data only
```

## 2. What already works

| Piece | Where |
|---|---|
| companies -> sites -> devices | `server/schema.py` |
| admin API: companies, device assign, users, audit | `server/admin_routes.py` |
| RBAC, per-company isolation | `server/security.py` |
| login, lockout, audit on success and failure | `server/main.py:370` |
| per-device MQTT accounts (`username = device_id`, ACL `%u`) | `deploy/mosquitto/acl` |
| device-scoped session reset | `server/mqtt_client.py:197` |

Login is **not** broken. Past failures in the audit table were a mistyped
username and the retired `Ufam_admin` account, which stopped existing when RBAC
landed in `ac28fb3`.

## 3. Gaps

1. **No super admin page.** The admin API exists but onboarding is five
   `python -m server.manage ...` commands (`docs/DEPLOY_VPS.md` step 5).
2. **No machine dropdown.** `resolve_customer_device()`
   (`server/customer_routes.py:56`) returns `allowed[0]` and ignores the rest, so
   a customer with several machines sees one. `customer_ui/app.js:5` only reads
   `?device_id=` from the URL. There is no `GET /api/customer/machines`.
3. **Machines register themselves.** `register_device()`
   (`server/mqtt_client.py:229`, `:371`, `:518`) and `db._ensure_device_row()`
   (`server/db.py:470`) insert a device row on first publish, with no company.
   The required order is the reverse.
4. **No empty state.** A registered machine that has never connected is
   indistinguishable from one that is merely offline.
5. **Device identity is asserted by the client.** `server/ingest_routes.py:52`
   trusts the `X-Device-Id` header, and `UFAM_INGEST_KEY` is one secret shared by
   every machine, so any machine holding it can write into another company's
   tenant. MQTT is already per-device; HTTP ingest is not.
6. **Forwarder credential is a copied file.** The machine's settings file
   carried the shared key and the device id by hand; a typo wrote into the wrong
   tenant. Fixed: the server derives the device id from the password it matched.

## 4. Track A - machine registration and customer access

Status: **implemented 2026-12-12** (A1-A5, A7). No change to ingest, no
migration risk to running machines. Covered by `MachineRegistrationTests` in
`tests/test_rbac.py`; full suite 171 passed.

| Done | What shipped |
|---|---|
| A1 | `GET /api/customer/machines` -> `{machines: [{device_id, name, last_seen, status}], selected}`, scoped by `_require_access` |
| A2 | No change needed: `resolve_customer_device()` already honours `?device_id=` and 404s another company's machine |
| A3 | Machine dropdown in the customer top bar; hidden when the account has one machine; choice kept in `localStorage`; a machine that never reported reads "(waiting)" |
| A4 | `POST /api/admin/devices` - register under a company and site, 409 on a duplicate, 422 on a device id that is not MQTT/URL safe, 404 on an unknown company, audited as `device_created` |
| A5 | `GET /api/admin/sites?company_id=` |
| A7 | `ui/admin.html` + `admin.css` + `admin.js`, served at `/admin`, assets at `/admin-assets/`. Tabs: Machines, Companies, Users. Customers who open `/admin` are redirected to their own dashboard. |

**A6 deferred on purpose.** The empty state is derived from `last_seen IS NULL`
rather than a new `devices.status` column, so Track A needed no migration. The
cost: `suspended` cannot be expressed yet, so `machine_rohan`, `nidhi` and
`sanjay` are left unassigned (no customer can see them) instead of suspended.
Add the column with B1, which brings a migration anyway.

A8 (username trimming, loud failure if the retired `UFAM_USER` is still set) is
still open; the admin page warns while a username with a space is being typed.

Original scope:

| # | Work | Files |
|---|---|---|
| A1 | `GET /api/customer/machines`: the caller's company's machines, scoped by the existing `_require_access` | `server/customer_routes.py` |
| A2 | `resolve_customer_device()` honours the selected machine instead of always `allowed[0]` | `server/customer_routes.py:56` |
| A3 | Machine dropdown in the customer header; choice kept in `localStorage`; `?device_id=` still overrides | `customer_ui/` |
| A4 | `POST /api/admin/devices`: create a machine under a company and site, with a friendly name; rejects an existing device id; audited | `server/admin_routes.py` |
| A5 | `GET /api/admin/sites?company_id=` for the site dropdown | `server/admin_routes.py` |
| A6 | `devices.status` (`provisioned`/`active`/`suspended`), `created_at`, `created_by`, `first_seen`; `status` flips to `active` and `first_seen` is stamped on the first message | `server/schema.py`, migration `0006` |
| A7 | **Super admin page** `ui/admin.html`: Companies / Machines / Users | new |
| A8 | Trim whitespace from the username on login; warn in the admin page when a username contains a space; fail loudly at boot if the retired `UFAM_USER` is still set | `server/main.py` |

Empty state (A6 + A7): a machine is listed from the moment it is created.

```
Acme Line 2 / device_014      PROVISIONED
  Waiting for first connection - no data yet
```

`provisioned` (never connected) must read differently from `active` but offline.
Support depends on that distinction.

`server/manage.py` keeps working: the first `super_admin` has to be created
before anyone can log in.

## 5. Track B - device identity and provisioning

Status: **B1, B2, B4 (partly) and B5 implemented 2026-12-12.** Migration `0006`
is applied. Covered by `DeviceCredentialTests` in `tests/test_rbac.py`.

What shipped:

- `device_credentials(credential_id, device_id, password_hash, created_at,
  created_by, expires_at, revoked_at, last_used_at)`; argon2, plaintext never
  stored. Several live rows per device give rotation with an overlap window.
- `devices.status` (`provisioned` | `active` | `suspended`), `created_at`,
  `first_seen`. The first authenticated report flips a machine to `active`.
  A suspended machine's passwords stop working.
- Ingest accepts `Authorization: Bearer <device_id>:<password>` and **takes the
  device id from the stored credential**. The `X-Device-Id` header is no longer
  trusted. Rate limits are keyed per machine, not per source address.
- The fleet-wide `UFAM_INGEST_KEY` now works only while
  `UFAM_ALLOW_LEGACY_INGEST_KEY=1`, for machines not yet enrolled. Remove the
  flag once every machine is enrolled, then drop the key.
- Admin API: `POST /api/admin/devices` returns the password once;
  `POST|GET /api/admin/devices/{id}/credentials` rotate and list (hashes never
  returned); `DELETE .../credentials/{cid}` revoke;
  `PATCH /api/admin/devices/{id}/status` suspend or resume.
- Console: the password is shown once in a dialog with Copy, plus "New
  password" and "Suspend"/"Resume" per machine.
- UFAMeasy keeps the machine's login encrypted with Windows DPAPI at
  `~/.ufameasy/forwarder_credential.bin` (`core/credential_store.py`). The file
  name is historical. It is written only after the server and the broker have
  both accepted the login.

See the status list at the top for what has been finished since.

Original scope, for the parts not yet done:

| # | Work |
|---|---|
| B1 | `device_credentials(credential_id, device_id, password_hash, created_at, created_by, expires_at, revoked_at, last_used_at)`; argon2, plaintext never stored. Several rows per device give rotation with an overlap window. |
| B2 | Ingest takes `Authorization: Bearer <device_id>:<password>` and **derives `device_id` from the credential row**. Delete the `X-Device-Id` read. Rate-limit per device, not per IP. Keep `UFAM_INGEST_KEY` for one release behind `UFAM_ALLOW_LEGACY_INGEST_KEY=1`, warning on every use. Mint credentials for every live device **before** turning it off. |
| B3 | Admin page mints the machine password, shows it **once**, and prints a provisioning sheet: Tailscale auth key, MQTT username and password, ingest credential. A machine is staged before it ships, so one sheet per machine is what the person staging it needs. |
| B4 | Enforce pre-registration: stop `register_device()` auto-creating; an unknown device id is dropped and logged once per device per hour, not once per message. `_ensure_device_row()` raises instead of inserting. |
| B5 | Forwarder: per-machine credential, either in the machine's `.env` or encrypted with Windows DPAPI, device id derived server-side from the password. Both senders moved to the UFAMeasy repo's settings file and the Bearer header; UFAMeasy's in-app sender is **kept**, not retired, because it carries live events off a running event bus. Detail in section 8. |
| B6 | The server writes the mosquitto `passwd` entry when a machine is created, so one password serves both MQTT and ingest. Needs the config volume mounted writable and a broker reload. Alternative for later: mosquitto's HTTP auth plugin asking the server directly. |
| B7 | Live video routed through the machine server rather than a direct browser-to-MediaMTX connection (section 7). |
| B8 | Consent dialog in UFAMeasy on first enable of cloud sync, recorded server-side via `db.add_audit` (who, when, terms version, device id). |

Order: B1 -> B2 + B4 together -> B3 -> B5 -> B6 -> B7 -> B8.

## 6. Retention - decision pending, no code change yet

`48cacf1` set `TELEMETRY_RETENTION_DAYS=180` and changed the note in
`server/schema.py` from "Kept forever: the customer uses it for AI training."

The agreed commercial position is that the logs are kept and the process
parameters stay available, with the customer's consent. A 180-day default
deletes exactly that data.

Proposal, **not yet applied** - `db.purge_old_telemetry()` already handles the
three tables separately, so this is configuration, not a rewrite:

| Table | Retention | Why |
|---|---|---|
| `telemetry_events` | keep forever | process parameters, the data we undertake to keep |
| `runtime_log` | bounded (180 days) | per-second samples; dominates a 480 GB disk |
| `slice_data` | bounded (180 days) | per-layer samples |

This needs sign-off from the data owner before anything changes. Flagged here so
the decision is recorded, and left out of the deployment work on purpose.

## 7. MediaMTX over Tailscale - partly verified, one untested leg

Analysis of `deploy/mediamtx/mediamtx.yml.example` and `docker-compose.yml`.
Not yet tested end to end.

| Leg | Verdict |
|---|---|
| Machine publishes RTSP to `<VPS Tailscale IP>:8554` | Should work. Plain TCP to a tailnet address; no NAT traversal involved. |
| Staff browser on the tailnet, WebRTC on `:8889` + `:8189/udp` | Should work. `webrtcAdditionalHosts` is already set to the VPS Tailscale IP, which is the setting that makes ICE offer a reachable candidate; compose publishes `8189/udp`. |
| Customer off the tailnet, through the Cloudflare tunnel | **Will not work.** A Cloudflare tunnel carries no UDP, so WebRTC cannot complete. Customers need the HLS path the server already relays (`/api/media/devices/<id>/hls/...`), which reaches MediaMTX over the Docker network; `:8888` is deliberately unpublished. |

To verify, in this order:

1. The Tailscale policy must allow **UDP** 8189 to `tag:ufam-server`, not TCP
   only. `docs/DEPLOY_VPS.md` step 1 restricts 8889/8189 to staff; confirm no
   `proto` entry limits it to TCP.
2. Publish one stream from a machine PC and read it with
   `ffprobe rtsp://<tailscale-ip>:8554/machines/<device_id>/main`.
3. Open the WebRTC page from a staff laptop on the tailnet. If video stalls
   after the page loads, it is ICE: check the candidate host matches
   `webrtcAdditionalHosts` and that UDP 8189 is open.
4. Confirm HLS plays for a customer who is **not** on the tailnet. This is the
   path customers will actually use.

Load, not correctness, is the open question for putting MediaMTX on the VPS:
several simultaneous viewers transcode and relay on the VPS rather than on the
machine PC. Measure before promising live video to many customers at once.

## 8. Telemetry upload from UFAMeasy

**The separate forwarder was removed.** UFAMeasy has one sender,
`core/cloud_event_consumer.py`: it takes live events from the event bus, queues
them in `cloud_outbox.db`, and retries while the server is unreachable. Events
from before the upgrade, or from while cloud sync is off, are not sent. See
`CLOUD_SYNC_README.md` in the UFAMeasy repo.

`<UFAMeasy>/.env` holds shared addresses and camera settings only. The machine's
device id and password are entered in the Connect Machine window.

## 9. Tenancy as it stands

| Company | Machines |
|---|---|
| PGP Glass | `device_001`, `pgp_machine`, `qa_ui_20261212` |
| Unnati 5D | `ded_machine`, `LAM_DED_sinnar`, and `device_001` as a share |
| unassigned | `machine_rohan`, `nidhi`, `sanjay` - suspended |

The three unassigned rows are what gap 3 produces: they created themselves by
publishing and belong to no company, so no customer can see them.

## 10. Terms and conditions

Needed before UFAMeasy ships to another company. A lawyer must draft these; the
engineering obligations are listed because they become code.

1. **Licence / EULA.** Per-machine scope, no redistribution, warranty
   disclaimer, liability cap. UFAMeasy drives machinery and the server can send
   it commands (RMC), so state that it is not a safety system, that the customer
   remains responsible for machine safety and supervision, and exclude
   consequential and workpiece damage. Disclose the manufacturer's standing
   remote-service access to every machine.
2. **Data processing agreement.** What is collected, purpose, retention, named
   sub-processors (VPS provider, Cloudflare, Tailscale), breach notification,
   export and deletion on termination. Plus the licence grant: the customer owns
   its process data and grants a perpetual licence to retain it and use it for
   product improvement and model training. If training ever uses data from more
   than one customer, that belongs in its own clause.
3. **Privacy notice.** For the people in the data. Operator identifiers in
   `session_id`, actions and job files are personal data under the DPDP Act 2023.
   Structure the DPA so it can also satisfy GDPR if machines are sold abroad.

Engineering follow-on: the consent record in B8, and a plain-language inventory
in `docs/DATA_COLLECTED.md` of every table and field collected - needed for the
DPA and for customer security reviews.

## 11. Out of scope for now

A front end that authenticates and routes to one of several machine-server
instances, once storage forces a split. Nothing in Track A or B blocks it; keep
authentication separable from the data layer so it can move in front later.
