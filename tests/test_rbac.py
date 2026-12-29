"""Role-based access control: login, dashboards, permissions, tenant isolation."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import AUTH_COOKIE_NAME, PASSWORD, create_access_token, create_user
from server import customer_config as config
from server import db, security


class RbacTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.saved = (db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID)
        db.DB_PATH = Path(self.temp.name) / "params.db"
        db.DATA_DIR = Path(self.temp.name) / "data"
        config.CUSTOMER_DEVICE_ID = None
        db.init_db()
        security.clear_session_cache()
        from server import main

        self.main = main
        # Login lockout counters live in module state: clear them so one test's
        # failed attempts cannot lock an account for the next test.
        main._unlock_failures.clear()
        self.env = patch.dict(os.environ, {"UFAM_JWT_SECRET": "rbac-test-secret"})
        self.env.start()
        create_user("boss", "super_admin")
        create_user("op", "operator")
        create_user("pgp_admin", "customer_admin", device="pgp_machine", company="PGP Glass")
        create_user("pgp_view", "customer_viewer", device="pgp_machine", company="PGP Glass")
        create_user("acme_view", "customer_viewer", device="acme_machine", company="Acme")

    def tearDown(self):
        self.env.stop()
        db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        security.clear_session_cache()
        self.temp.cleanup()

    def client(self, username=None):
        client = TestClient(self.main.app)
        if username:
            response = client.post("/login", json={"username": username, "password": PASSWORD})
            self.assertEqual(response.status_code, 200, response.text)
        return client

    def test_login_is_case_insensitive_and_wrong_password_fails(self):
        client = TestClient(self.main.app)
        self.assertEqual(client.post("/login", json={"username": "BOSS", "password": PASSWORD}).json()["role"],
                         "super_admin")
        self.assertEqual(client.post("/login", json={"username": "boss", "password": "wrong-password"}).status_code,
                         401)
        self.assertEqual(client.post("/login", json={"username": "nobody", "password": PASSWORD}).status_code, 401)
        actions = [row["action"] for row in db.list_audit()]
        self.assertIn("login", actions)
        self.assertIn("login_failed", actions)

    def test_root_serves_dashboard_for_role(self):
        self.assertEqual(self.client().get("/", follow_redirects=False).headers["location"], "/login")
        self.assertIn("logoutBtn", self.client("op").get("/").text)                # machine dashboard
        # Viewers get the read-only customer dashboard. A customer admin gets
        # the full machine dashboard so the Remote Machine Control panel is
        # available.
        page = self.client("pgp_view").get("/").text
        self.assertIn("customer-assets/app.js", page)
        self.assertNotIn('id="adminLink"', page)
        admin_page = self.client("pgp_admin").get("/").text
        self.assertIn('id="rmcJobCard"', admin_page)
        self.assertIn('id="adminLink"', self.client("pgp_view").get("/?view=machine").text)
        # Other companies share the main dashboard and never get PGP's.
        for url in ("/", "/?view=customer"):
            self.assertIn('id="adminLink"', self.client("acme_view").get(url).text, url)
        # Staff can open the customer dashboard too.
        self.assertIn("customer-assets/app.js", self.client("pgp_view").get("/?view=customer").text)
        self.assertIn("customer-assets/app.js", self.client("op").get("/?view=customer").text)
        # Same URL, different page per user: must never come from the browser cache.
        page = self.client("pgp_view").get("/")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertNotIn("etag", page.headers)

    def test_customers_see_only_their_own_machines_on_the_dashboard_api(self):
        customer = self.client("pgp_view")
        devices = customer.get("/devices")
        self.assertEqual(devices.status_code, 200)
        self.assertEqual([d["device_id"] for d in devices.json()], ["pgp_machine"])
        # Own machine: allowed. Another company's: 404, never 403, so that
        # probing ids cannot reveal which machines exist.
        self.assertEqual(customer.get("/state?device_id=pgp_machine").status_code, 200)
        self.assertEqual(customer.get("/state?device_id=acme_machine").status_code, 404)
        self.assertEqual(customer.get("/api/devices/acme_machine/overview").status_code, 404)
        self.assertEqual(customer.get("/snapshots?device_id=acme_machine").status_code, 404)
        self.assertEqual(customer.get("/parameter/laser?device_id=acme_machine").status_code, 404)
        # Sessions are filtered to the company's machines.
        self.assertEqual(customer.get("/sessions").status_code, 200)
        self.assertEqual(customer.get("/sessions?device_id=acme_machine").status_code, 404)
        self.assertEqual(self.client("op").get("/devices").status_code, 200)
        self.assertEqual(self.client().get("/devices").status_code, 401)

    def test_customer_viewers_cannot_control_a_machine_or_read_server_logs(self):
        customer = self.client("pgp_view")
        # Control is a separate permission: denied even for their own machine.
        headers = {"X-Client-Id": "c1", "X-Operator-Name": "probe"}
        self.assertEqual(
            customer.post("/api/devices/pgp_machine/commands", json={}, headers=headers).status_code, 403)
        self.assertEqual(customer.post("/api/devices/pgp_machine/lock", json={}, headers=headers).status_code, 403)
        self.assertEqual(customer.delete("/api/devices/pgp_machine/lock", headers=headers).status_code, 403)
        # Server-wide views stay internal.
        for path in ("/logs/view?device_id=pgp_machine", "/logs/fetch?device_id=pgp_machine", "/api/rmc/files"):
            self.assertEqual(customer.get(path).status_code, 403, path)

    def test_customer_admin_can_read_and_download_logs(self):
        admin = self.client("pgp_admin")
        # A test install has no telemetry file, so the authorized result can
        # be 200 or a meaningful 404, but must never be a role denial.
        for path in ("/logs/view", "/logs/fetch"):
            self.assertNotEqual(admin.get(f"{path}?device_id=pgp_machine").status_code, 403, path)
            self.assertEqual(admin.get(f"{path}?device_id=acme_machine").status_code, 404, path)

    def test_customer_only_sees_own_company_machine(self):
        pgp = self.client("pgp_view")
        self.assertEqual(pgp.get("/api/customer/overview").json()["device_id"], "pgp_machine")
        self.assertEqual(pgp.get("/api/customer/overview?device_id=acme_machine").status_code, 404)
        # Acme has the main dashboard only: no PGP dashboard data for its users.
        self.assertEqual(self.client("acme_view").get("/api/customer/overview").status_code, 403)
        # Staff see every machine on the PGP dashboard.
        self.assertEqual(self.client("op").get("/api/customer/overview?device_id=acme_machine").status_code, 200)
        boss = self.client("boss")
        acme_id = {c["name"]: c["company_id"] for c in db.list_companies()}["Acme"]
        boss.put(f"/api/admin/companies/{acme_id}/dashboards", json={"dashboards": "both"})
        acme = self.client("acme_view")
        self.assertEqual(acme.get("/api/customer/overview").json()["device_id"], "acme_machine")
        self.assertEqual(acme.get("/api/customer/overview?device_id=pgp_machine").status_code, 404)

    def test_logout_and_deactivation_end_sessions(self):
        client = self.client("pgp_view")
        self.assertEqual(client.get("/api/me").json()["role"], "customer_viewer")
        client.post("/logout")
        client.cookies.clear()
        self.assertEqual(client.get("/api/me").status_code, 401)

        token = create_access_token("op")
        api = TestClient(self.main.app)
        api.cookies.set(AUTH_COOKIE_NAME, token)
        self.assertEqual(api.get("/api/me").status_code, 200)
        user = db.get_user_with_hash("op")
        db.update_user(user["user_id"], is_active=False)
        security.forget_user_sessions(user["user_id"])
        self.assertEqual(api.get("/api/me").status_code, 401)
        self.assertEqual(TestClient(self.main.app).post(
            "/login", json={"username": "op", "password": PASSWORD}).status_code, 401)

    def test_machine_control_is_available_to_customer_admins(self):
        # Customer admins control only their own company's machines, unlocked
        # with their own login password. Viewers stay read-only.
        self.assertEqual(
            self.client("pgp_admin").post("/unlock-control", json={"password": PASSWORD}).status_code, 200)
        headers = {"X-Client-Id": "c1", "X-Operator-Name": "pgp_admin"}
        admin = self.client("pgp_admin")
        self.assertNotEqual(
            admin.post("/api/devices/pgp_machine/commands", json={"action": "stop"}, headers=headers).status_code,
            403)
        self.assertEqual(
            admin.post("/api/devices/acme_machine/commands", json={"action": "stop"}, headers=headers).status_code,
            404)
        with patch.dict(os.environ, {"UFAM_CONTROL_PASS": "control-pass-1"}):
            self.assertEqual(self.client("op").post("/unlock-control", json={"password": "control-pass-1"}).status_code,
                             200)

    def test_admin_api_scopes(self):
        boss = self.client("boss")
        self.assertEqual(boss.get("/api/admin/users").status_code, 200)
        self.assertEqual(len(boss.get("/api/admin/users").json()), 5)
        pgp_company = next(c["company_id"] for c in boss.get("/api/admin/companies").json() if c["name"] == "PGP Glass")

        pgp_admin = self.client("pgp_admin")
        listed = {u["username"] for u in pgp_admin.get("/api/admin/users").json()}
        self.assertEqual(listed, {"pgp_admin", "pgp_view"})
        created = pgp_admin.post("/api/admin/users", json={
            "username": "pgp_view2", "password": "another-pass-1", "role": "customer_viewer"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["company_id"], pgp_company)
        self.assertEqual(pgp_admin.post("/api/admin/users", json={
            "username": "sneaky", "password": "another-pass-1", "role": "operator"}).status_code, 422)
        self.assertEqual(pgp_admin.post("/api/admin/users", json={
            "username": "sneaky", "password": "another-pass-1", "role": "customer_admin"}).status_code, 403)
        acme_user = db.get_user_with_hash("acme_view")["user_id"]
        self.assertEqual(pgp_admin.patch(f"/api/admin/users/{acme_user}", json={"is_active": False}).status_code, 404)
        self.assertEqual(pgp_admin.get("/api/admin/audit").status_code, 403)
        self.assertEqual(self.client("pgp_view").get("/api/admin/users").status_code, 403)
        self.assertEqual(self.client("op").get("/api/admin/users").status_code, 403)

        boss_id = db.get_user_with_hash("boss")["user_id"]
        self.assertEqual(boss.patch(f"/api/admin/users/{boss_id}", json={"is_active": False}).status_code, 400)
        self.assertIn("user_created", [row["action"] for row in boss.get("/api/admin/audit").json()])

    def test_password_rules(self):
        with self.assertRaises(ValueError):
            security.hash_password("short")
        hashed = security.hash_password("long-enough-pass")
        self.assertTrue(security.verify_password(hashed, "long-enough-pass"))
        self.assertFalse(security.verify_password(hashed, "wrong"))
        self.assertFalse(security.verify_password(None, "anything"))
        with self.assertRaises(ValueError):
            security.validate_role("customer_viewer", None)
        with self.assertRaises(ValueError):
            security.validate_role("operator", 1)


if __name__ == "__main__":
    unittest.main()


class MachineRegistrationTests(RbacTests):
    """Super admin registers a machine; customers see their company's machines."""

    def test_super_admin_registers_machine_and_it_starts_empty(self):
        client = self.client("boss")
        company_id = next(c["company_id"] for c in db.list_companies() if c["name"] == "Acme")
        created = client.post("/api/admin/devices", json={
            "device_id": "acme_line2", "company_id": company_id,
            "site": "Main Site", "name": "Acme Line 2",
        })
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["status"], "provisioned")
        # Listed straight away, with no telemetry: "registered but never connected".
        row = next(d for d in client.get("/api/admin/devices").json() if d["device_id"] == "acme_line2")
        self.assertEqual(row["company_id"], company_id)
        self.assertIsNone(row["last_seen"])

    def test_duplicate_and_malformed_device_ids_are_rejected(self):
        client = self.client("boss")
        company_id = next(c["company_id"] for c in db.list_companies() if c["name"] == "Acme")
        base = {"company_id": company_id, "site": "Main Site"}
        self.assertEqual(client.post("/api/admin/devices", json={"device_id": "dupe_m1", **base}).status_code, 201)
        self.assertEqual(client.post("/api/admin/devices", json={"device_id": "dupe_m1", **base}).status_code, 409)
        # A device id is an MQTT username and topic segment: no spaces or wildcards.
        for bad in ("bad id", "bad/id", "bad#id", "x"):
            self.assertEqual(
                client.post("/api/admin/devices", json={"device_id": bad, **base}).status_code, 422, bad)
        self.assertEqual(
            client.post("/api/admin/devices", json={"device_id": "ghost_m1", "company_id": 9999}).status_code, 404)

    def test_only_super_admins_may_register_machines(self):
        company_id = next(c["company_id"] for c in db.list_companies() if c["name"] == "Acme")
        body = {"device_id": "sneaky_m1", "company_id": company_id}
        for username in ("pgp_admin", "pgp_view"):
            self.assertEqual(self.client(username).post("/api/admin/devices", json=body).status_code, 403, username)
        self.assertFalse(db.device_exists("sneaky_m1"))

    def test_admin_page_is_staff_only(self):
        self.assertEqual(self.client("boss").get("/admin", follow_redirects=False).status_code, 200)
        # A customer who guesses the URL is sent to their own dashboard, not an error.
        customer = self.client("pgp_view").get("/admin", follow_redirects=False)
        self.assertEqual(customer.status_code, 303)
        self.assertEqual(customer.headers["location"], "/")
        self.assertEqual(TestClient(self.main.app).get("/admin", follow_redirects=False).status_code, 303)

    def test_customer_machine_picker_lists_own_company_only(self):
        client = self.client("pgp_view")
        body = client.get("/api/customer/machines").json()
        self.assertEqual([m["device_id"] for m in body["machines"]], ["pgp_machine"])
        self.assertEqual(body["selected"], "pgp_machine")
        # Another company's machine is never offered, nor reachable by guessing.
        self.assertNotIn("acme_machine", [m["device_id"] for m in body["machines"]])
        self.assertEqual(client.get("/api/customer/overview?device_id=acme_machine").status_code, 404)

    def test_customer_with_two_machines_can_switch_between_them(self):
        company_id = next(c["company_id"] for c in db.list_companies() if c["name"] == "PGP Glass")
        site_id = db.ensure_site(company_id, "Main Site")
        db.assign_device("pgp_machine_2", company_id, site_id, "PGP Line 2")
        client = self.client("pgp_view")
        body = client.get("/api/customer/machines").json()
        self.assertEqual(
            sorted(m["device_id"] for m in body["machines"]), ["pgp_machine", "pgp_machine_2"])
        # The newly registered one has never reported.
        second = next(m for m in body["machines"] if m["device_id"] == "pgp_machine_2")
        self.assertEqual(second["status"], "provisioned")
        self.assertEqual(second["name"], "PGP Line 2")
        self.assertEqual(client.get("/api/customer/overview?device_id=pgp_machine_2").status_code, 200)

    def test_staff_picker_lists_every_machine_but_disabled_ones(self):
        def ids(user):
            return {m["device_id"] for m in self.client(user).get("/api/customer/machines").json()["machines"]}
        everything = ids("op")
        self.assertIn("pgp_machine", everything)
        self.assertGreater(len(everything), 1)
        # A machine suspended by the provider or disabled by its organisation is not offered.
        with db.transaction() as conn:
            conn.execute("UPDATE devices SET status = 'suspended' WHERE device_id = 'pgp_machine'")
        self.assertNotIn("pgp_machine", ids("op"))
        self.assertNotIn("pgp_machine", ids("pgp_view"))


class AdminLandingTests(RbacTests):
    """Administrators land in the console; everyone else on the dashboard."""

    def test_an_admin_reaches_every_view(self):
        boss = self.client("boss")
        # The console, the machine dashboard and the usage report are all open,
        # and each page links to the others.
        self.assertIn("logoutBtn", boss.get("/").text)
        self.assertIn("logoutBtn", boss.get("/?view=machine").text)
        self.assertIn("customer-assets/app.js", boss.get("/?view=customer").text)
        console = boss.get("/admin")
        self.assertEqual(console.status_code, 200)
        self.assertIn("/?view=machine", console.text)
        # An administrator keeps machine control and the server-wide logs.
        # (No telemetry in a test install: 404 means "nothing yet", not "not allowed".)
        self.assertIn(boss.get("/logs/view?device_id=pgp_machine").status_code, (200, 404))
        self.assertEqual(boss.get("/api/rmc/files").status_code, 200)
        self.assertIn("manage_users", boss.get("/api/me").json()["permissions"])
        # A viewer gets none of it. (The page is the same HTML for everyone;
        # the Administration link is revealed from /api/me permissions.)
        viewer = self.client("pgp_view")
        self.assertEqual(viewer.get("/logs/view?device_id=pgp_machine").status_code, 403)
        self.assertEqual(viewer.get("/api/rmc/files").status_code, 403)
        permissions = viewer.get("/api/me").json()["permissions"]
        self.assertNotIn("manage_users", permissions)
        self.assertNotIn("control_machine", permissions)

        # A customer admin keeps the full RMC panel and API access, while
        # remaining tenant-scoped for individual machines.
        customer_admin = self.client("pgp_admin")
        self.assertEqual(customer_admin.get("/api/rmc/files").status_code, 200)
        self.assertIn("control_machine", customer_admin.get("/api/me").json()["permissions"])

    def test_login_sends_administrators_to_the_console(self):
        client = TestClient(self.main.app)
        boss = client.post("/login", json={"username": "boss", "password": PASSWORD})
        self.assertEqual(boss.json()["redirect"], "/admin")
        for username in ("op", "pgp_view"):
            client = TestClient(self.main.app)
            response = client.post("/login", json={"username": username, "password": PASSWORD})
            self.assertEqual(response.json()["redirect"], "/", username)
        # An organisation's admin lands in their own console.
        client = TestClient(self.main.app)
        response = client.post("/login", json={"username": "pgp_admin", "password": PASSWORD})
        self.assertEqual(response.json()["redirect"], "/org")


class LoginFeedbackTests(RbacTests):
    """Sign-in must say what actually went wrong."""

    def test_surrounding_whitespace_in_the_username_is_ignored(self):
        client = TestClient(self.main.app)
        response = client.post("/login", json={"username": "  boss  ", "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)

    def test_lockout_is_reported_separately_from_a_wrong_password(self):
        client = TestClient(self.main.app)
        bad = {"username": "boss", "password": "definitely-not-the-password"}
        for _ in range(5):
            client.post("/login", json=bad)
        # The sixth attempt is refused by the lockout, and even the correct
        # password now fails: the message must not claim the password is wrong.
        locked = client.post("/login", json={"username": "boss", "password": PASSWORD})
        self.assertEqual(locked.status_code, 429)
        self.assertNotIn("Invalid username or password", locked.json()["detail"])
        self.assertIn("Retry-After", locked.headers)


class DeviceCredentialTests(RbacTests):
    """A machine proves who it is; the server never takes its word for it."""

    def _register(self, device_id="cred_m1", company="Acme"):
        client = self.client("boss")
        company_id = next(c["company_id"] for c in db.list_companies() if c["name"] == company)
        created = client.post("/api/admin/devices", json={
            "device_id": device_id, "company_id": company_id, "site": "Main Site"})
        self.assertEqual(created.status_code, 201, created.text)
        return client, created.json()

    def test_registering_a_machine_returns_a_password_once_and_stores_only_a_hash(self):
        client, created = self._register()
        password = created["password"]
        self.assertGreaterEqual(len(password), 32)
        stored = db.live_device_credentials("cred_m1")
        self.assertEqual(len(stored), 1)
        self.assertNotIn(password, stored[0]["password_hash"])
        # The API never hands the hash back.
        listed = client.get("/api/admin/devices/cred_m1/credentials").json()
        self.assertNotIn("password_hash", listed[0])

    def test_ingest_takes_the_device_id_from_the_credential_not_the_request(self):
        _, created = self._register("cred_m1")
        self._register("cred_m2")
        client = TestClient(self.main.app)
        event = {"event_id": "e-1", "timestamp": "2026-12-12T10:00:00Z", "event_type": "test"}
        # The telemetry store is UFAMeasy's own file and is not present here, so
        # capture what the endpoint decided to write instead.
        with patch.object(db, "insert_telemetry_events", return_value=(1, 1)) as insert:
            response = client.post(
                "/api/ingest/events",
                json={"events": [event]},
                headers={
                    "Authorization": f"Bearer cred_m1:{created['password']}",
                    # cred_m1 claiming to be cred_m2: must be ignored entirely.
                    "X-Device-Id": "cred_m2",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        insert.assert_called_once()
        self.assertEqual(insert.call_args.args[1], "cred_m1")

    def test_wrong_revoked_and_suspended_credentials_are_refused(self):
        client, created = self._register()
        password = created["password"]
        events = {"events": []}
        api = TestClient(self.main.app)

        def post(token):
            return api.post("/api/ingest/events", json=events,
                            headers={"Authorization": f"Bearer {token}"})

        self.assertEqual(post(f"cred_m1:{password}").status_code, 200)
        self.assertEqual(post(f"cred_m1:not-the-password").status_code, 401)
        self.assertEqual(post(f"ghost_machine:{password}").status_code, 401)
        self.assertEqual(post("cred_m1:").status_code, 401)
        # Suspending the machine stops a valid password working.
        client.patch("/api/admin/devices/cred_m1/status", json={"status": "suspended"})
        self.assertEqual(post(f"cred_m1:{password}").status_code, 401)
        client.patch("/api/admin/devices/cred_m1/status", json={"status": "active"})
        self.assertEqual(post(f"cred_m1:{password}").status_code, 200)
        # Revoking the credential stops it for good.
        credential_id = db.live_device_credentials("cred_m1")[0]["credential_id"]
        self.assertEqual(
            client.delete(f"/api/admin/devices/cred_m1/credentials/{credential_id}").status_code, 200)
        self.assertEqual(post(f"cred_m1:{password}").status_code, 401)

    def test_rotation_keeps_the_old_password_working_until_it_is_revoked(self):
        client, created = self._register()
        first = created["password"]
        second = client.post("/api/admin/devices/cred_m1/credentials").json()["password"]
        self.assertNotEqual(first, second)
        api = TestClient(self.main.app)

        def post(password):
            return api.post("/api/ingest/events", json={"events": []},
                            headers={"Authorization": f"Bearer cred_m1:{password}"})

        # Overlap window: both work, so a machine can be moved over with no gap.
        self.assertEqual(post(first).status_code, 200)
        self.assertEqual(post(second).status_code, 200)
        old_id = min(c["credential_id"] for c in db.live_device_credentials("cred_m1"))
        client.delete(f"/api/admin/devices/cred_m1/credentials/{old_id}")
        self.assertEqual(post(first).status_code, 401)
        self.assertEqual(post(second).status_code, 200)

    def test_first_report_turns_a_provisioned_machine_active(self):
        _, created = self._register()
        self.assertEqual(db.device_status("cred_m1"), "provisioned")
        TestClient(self.main.app).post(
            "/api/ingest/events", json={"events": []},
            headers={"Authorization": f"Bearer cred_m1:{created['password']}"})
        self.assertEqual(db.device_status("cred_m1"), "active")

    def test_the_shared_key_is_refused_unless_it_is_explicitly_enabled(self):
        api = TestClient(self.main.app)
        with patch.dict(os.environ, {"UFAM_INGEST_KEY": "fleet-wide-key"}, clear=False):
            os.environ.pop("UFAM_ALLOW_LEGACY_INGEST_KEY", None)
            refused = api.post("/api/ingest/events", json={"events": []},
                               headers={"X-API-Key": "fleet-wide-key"})
            self.assertEqual(refused.status_code, 401)
            self.assertIn("Bearer", refused.json()["detail"])
            with patch.dict(os.environ, {"UFAM_ALLOW_LEGACY_INGEST_KEY": "1"}, clear=False):
                allowed = api.post("/api/ingest/events", json={"events": []},
                                   headers={"X-API-Key": "fleet-wide-key"})
                self.assertEqual(allowed.status_code, 200)

    def test_only_super_admins_mint_or_revoke_machine_passwords(self):
        self._register()
        for username in ("pgp_admin", "pgp_view"):
            client = self.client(username)
            self.assertEqual(client.post("/api/admin/devices/cred_m1/credentials").status_code, 403)
            self.assertEqual(client.get("/api/admin/devices/cred_m1/credentials").status_code, 403)
            self.assertEqual(
                client.patch("/api/admin/devices/cred_m1/status", json={"status": "suspended"}).status_code, 403)


class MachineAdminTests(RbacTests):
    """Rotate, disable, rename and move a machine from the admin page."""

    def _register(self, device_id="adm_m1"):
        client = self.client("boss")
        ids = {c["name"]: c["company_id"] for c in db.list_companies()}
        response = client.post("/api/admin/devices", json={"device_id": device_id, "company_id": ids["Acme"]})
        self.assertEqual(response.status_code, 201, response.text)
        return client, ids, response.json()

    def test_capitals_and_dots_are_refused_in_a_new_device_id(self):
        client = self.client("boss")
        for bad in ("Machine1", "m.one", "_m1", "ab"):
            response = client.post("/api/admin/devices", json={"device_id": bad, "company_id": 1})
            self.assertEqual(response.status_code, 422, bad)

    def test_rotate_stops_the_old_password(self):
        client, _, created = self._register()
        fresh = client.post("/api/admin/devices/adm_m1/credentials/rotate").json()["password"]
        self.assertIsNone(security.authenticate_device("adm_m1", created["password"]))
        self.assertEqual(security.authenticate_device("adm_m1", fresh), "adm_m1")
        self.assertNotIn(fresh, str(db.list_audit()))

    def test_repeat_uploads_skip_the_slow_check_but_stay_revocable(self):
        from unittest.mock import patch
        client, _, created = self._register()
        password = created["password"]
        self.assertEqual(security.authenticate_device("adm_m1", password), "adm_m1")
        with patch("server.security.verify_password", side_effect=AssertionError("slow check")):
            self.assertEqual(security.authenticate_device("adm_m1", password), "adm_m1")
        with patch("server.security.verify_password", return_value=False):
            self.assertIsNone(security.authenticate_device("adm_m1", password + "x"))
            self.assertIsNone(security.authenticate_device("other_m1", password))
        # Disabling and rotating still stop a remembered password at once.
        client.patch("/api/admin/devices/adm_m1", json={"enabled": False})
        self.assertIsNone(security.authenticate_device("adm_m1", password))
        client.patch("/api/admin/devices/adm_m1", json={"enabled": True})
        self.assertEqual(security.authenticate_device("adm_m1", password), "adm_m1")
        client.post("/api/admin/devices/adm_m1/credentials/rotate")
        self.assertIsNone(security.authenticate_device("adm_m1", password))

    def test_disable_enable_and_rename(self):
        client, _, created = self._register()
        off = client.patch("/api/admin/devices/adm_m1", json={"enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertIsNone(security.authenticate_device("adm_m1", created["password"]))
        client.patch("/api/admin/devices/adm_m1", json={"enabled": True, "name": "Line 9"})
        self.assertEqual(db.device_status("adm_m1"), "provisioned")  # never connected
        row = next(d for d in client.get("/api/admin/devices").json() if d["device_id"] == "adm_m1")
        self.assertEqual((row["name"], row["site_name"]), ("Line 9", "Main Site"))

    def test_moving_a_machine_changes_who_sees_it(self):
        client, ids, _ = self._register()
        moved = client.put("/api/admin/devices/adm_m1/assignment", json={"company_id": ids["PGP Glass"]})
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertIn("adm_m1", db.company_device_ids(ids["PGP Glass"]))
        self.assertNotIn("adm_m1", db.company_device_ids(ids["Acme"]))
        ghost = client.put("/api/admin/devices/ghost_m1/assignment", json={"company_id": ids["Acme"]})
        self.assertEqual(ghost.status_code, 404)

    def test_the_provider_chooses_each_organisations_dashboards(self):
        boss = self.client("boss")
        ids = {c["name"]: c["company_id"] for c in db.list_companies()}
        customer_page = "customer-assets/app.js"
        machine_page = 'id="rmcJobCard"'

        def choose(company, dashboards):
            return boss.put(f"/api/admin/companies/{ids[company]}/dashboards", json={"dashboards": dashboards})

        # Until chosen: the organisation named in UFAM_DASHBOARD_COMPANY has both.
        listed = {c["name"]: c["dashboards"] for c in boss.get("/api/admin/companies").json()}
        self.assertEqual(listed, {"PGP Glass": "both", "Acme": "main"})
        self.assertTrue(self.client("pgp_view").get("/api/me").json()["company_dashboard"])
        self.assertFalse(self.client("acme_view").get("/api/me").json()["company_dashboard"])

        # PGP dashboard only: no machine dashboard, by link or by API.
        self.assertEqual(choose("Acme", "customer").status_code, 200)
        acme = self.client("acme_view")
        self.assertIn(customer_page, acme.get("/").text)
        self.assertIn(customer_page, acme.get("/?view=machine").text)
        me = acme.get("/api/me").json()
        self.assertTrue(me["company_dashboard"])
        self.assertFalse(me["machine_dashboard"])
        self.assertEqual(acme.get("/sessions", params={"device_id": "acme_machine"}).status_code, 403)
        self.assertEqual(acme.get("/api/customer/machines").status_code, 200)

        # Main dashboard only: no PGP dashboard, by link or by API.
        self.assertEqual(choose("PGP Glass", "main").status_code, 200)
        pgp = self.client("pgp_view")
        self.assertNotIn(customer_page, pgp.get("/").text)
        self.assertNotIn(customer_page, pgp.get("/?view=customer").text)
        self.assertFalse(pgp.get("/api/me").json()["company_dashboard"])
        self.assertEqual(pgp.get("/api/customer/machines").status_code, 403)

        # Both: viewers start on the PGP dashboard, admins on the machine one.
        self.assertEqual(choose("PGP Glass", "both").status_code, 200)
        self.assertIn(customer_page, self.client("pgp_view").get("/").text)
        self.assertIn(machine_page, self.client("pgp_admin").get("/").text)
        self.assertIn(customer_page, self.client("pgp_admin").get("/?view=customer").text)
        self.assertIn("company_dashboards_set", [row["action"] for row in db.list_audit()])

        # Only the provider chooses, from the three choices, for a real organisation.
        self.assertEqual(self.client("pgp_admin").put(f"/api/admin/companies/{ids['PGP Glass']}/dashboards",
                                                      json={"dashboards": "both"}).status_code, 403)
        self.assertEqual(choose("Acme", "everything").status_code, 422)
        self.assertEqual(boss.put("/api/admin/companies/9999/dashboards", json={"dashboards": "main"}).status_code, 404)

    def test_customers_cannot_use_the_new_endpoints(self):
        self._register()
        client = self.client("pgp_admin")
        self.assertEqual(client.post("/api/admin/devices/adm_m1/credentials/rotate").status_code, 403)
        self.assertEqual(client.patch("/api/admin/devices/adm_m1", json={"enabled": False}).status_code, 403)


class UserDeletionTests(RbacTests):
    """Super admins delete accounts for good; the history stays."""

    def _id(self, username):
        return db.get_user_with_hash(username)["user_id"]

    def test_deleting_a_user_ends_its_access_and_keeps_the_history(self):
        boss, viewer = self.client("boss"), self.client("pgp_view")
        user_id = self._id("pgp_view")
        company = db.get_user(user_id)["company_id"]
        db.set_user_devices(user_id, False, ["pgp_machine"])
        self.assertEqual(viewer.get("/api/me").status_code, 200)  # cached session
        seats = db.get_company(company)["active_users"]

        response = boss.delete(f"/api/admin/users/{user_id}")
        self.assertEqual((response.status_code, response.json()), (200, {"deleted": user_id}))
        self.assertEqual(viewer.get("/api/me").status_code, 401)
        login = {"username": "pgp_view", "password": PASSWORD}
        self.assertEqual(TestClient(self.main.app).post("/login", json=login).status_code, 401)
        self.assertNotIn("pgp_view", [u["username"] for u in boss.get("/api/admin/users").json()])
        self.assertEqual(db.get_company(company)["active_users"], seats - 1)
        self.assertEqual(boss.delete(f"/api/admin/users/{user_id}").status_code, 404)

        audit = db.list_audit()
        entries = [row for row in audit if row["action"] == "user_deleted"]
        self.assertEqual([(e["username"], e["target"]) for e in entries], [("boss", "pgp_view")])
        self.assertTrue([row for row in audit if row["action"] == "login" and row["username"] == "pgp_view"])
        self.assertTrue(db.device_exists("pgp_machine"))

    def test_a_new_account_inherits_nothing_from_a_deleted_one(self):
        # SQLite may give the new account the deleted one's id.
        boss, old = self.client("boss"), self.client("acme_view")
        user_id = self._id("acme_view")
        db.set_user_devices(user_id, False, ["acme_machine"])
        self.assertEqual(boss.delete(f"/api/admin/users/{user_id}").status_code, 200)
        with db.connection() as conn:
            for table in ("user_sessions", "user_devices"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?",
                                              (user_id,)).fetchone()[0], 0, table)
        created = boss.post("/api/admin/users", json={
            "username": "acme_view", "password": "another-pass-123", "role": "customer_viewer",
            "company_id": db.ensure_company("Acme")})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(db.user_device_ids(created.json()["user_id"]), [])
        self.assertEqual(old.get("/api/me").status_code, 401)

    def test_only_super_admins_delete_and_never_themselves(self):
        victim = self._id("pgp_view")
        self.assertEqual(self.client().delete(f"/api/admin/users/{victim}").status_code, 401)
        for username in ("op", "pgp_admin", "acme_view"):
            self.assertEqual(self.client(username).delete(f"/api/admin/users/{victim}").status_code, 403, username)
        self.assertIsNotNone(db.get_user(victim))
        boss = self.client("boss")
        self.assertEqual(boss.delete(f"/api/admin/users/{self._id('boss')}").status_code, 400)
        self.assertEqual(boss.get("/api/me").status_code, 200)
        self.assertEqual(boss.delete("/api/admin/users/999999").status_code, 404)
        self.assertEqual(boss.delete("/api/admin/users/abc").status_code, 422)

    def test_machine_passwords_outlive_the_admin_who_issued_them(self):
        create_user("boss2", "super_admin")
        db.set_device_status("pgp_machine", "active")
        issued = self.client("boss2").post("/api/admin/devices/pgp_machine/credentials").json()
        self.assertEqual(self.client("boss").delete(f"/api/admin/users/{self._id('boss2')}").status_code, 200)
        live = db.live_device_credentials("pgp_machine")
        self.assertEqual(len(live), 1)
        self.assertTrue(security.verify_password(live[0]["password_hash"], issued["password"]))
        with db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT created_by FROM device_credentials").fetchone()[0])

    def test_a_deactivated_and_locked_account_can_be_deleted(self):
        boss, user_id = self.client("boss"), self._id("pgp_view")
        boss.patch(f"/api/admin/users/{user_id}", json={"is_active": False})
        self.assertEqual(boss.delete(f"/api/admin/users/{user_id}").status_code, 200)
