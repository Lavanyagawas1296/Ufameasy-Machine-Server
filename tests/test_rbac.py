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
        self.net = patch.object(main, "_record_net_event")
        self.net.start()
        self.env = patch.dict(os.environ, {"UFAM_JWT_SECRET": "rbac-test-secret"})
        self.env.start()
        create_user("boss", "super_admin")
        create_user("op", "operator")
        create_user("pgp_admin", "customer_admin", device="pgp_machine", company="PGP Glass")
        create_user("pgp_view", "customer_viewer", device="pgp_machine", company="PGP Glass")
        create_user("acme_view", "customer_viewer", device="acme_machine", company="Acme")

    def tearDown(self):
        self.net.stop()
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
        self.assertIn("logoutBtn", self.client("op").get("/").text)                # main dashboard
        self.assertIn("customer-assets/app.js", self.client("pgp_view").get("/").text)  # customer dashboard
        self.assertIn("customer-assets/app.js", self.client("op").get("/?view=customer").text)
        # Same URL, different page per user: must never come from the browser cache.
        page = self.client("pgp_view").get("/")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertNotIn("etag", page.headers)

    def test_customers_cannot_use_main_dashboard_api(self):
        customer = self.client("pgp_view")
        for path in ("/devices", "/sessions", "/logs/view", "/state"):
            self.assertEqual(customer.get(path).status_code, 403, path)
        self.assertEqual(self.client("op").get("/devices").status_code, 200)
        self.assertEqual(self.client().get("/devices").status_code, 401)

    def test_customer_only_sees_own_company_machine(self):
        pgp = self.client("pgp_view")
        self.assertEqual(pgp.get("/api/customer/overview").json()["device_id"], "pgp_machine")
        self.assertEqual(pgp.get("/api/customer/overview?device_id=acme_machine").status_code, 404)
        acme = self.client("acme_view")
        self.assertEqual(acme.get("/api/customer/overview").json()["device_id"], "acme_machine")
        # Staff may look at any machine through the customer view.
        self.assertEqual(self.client("op").get("/api/customer/overview?device_id=acme_machine").json()["device_id"],
                         "acme_machine")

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

    def test_machine_control_requires_internal_role(self):
        self.assertEqual(self.client("pgp_admin").post("/unlock-control", json={"password": "x"}).status_code, 403)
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
