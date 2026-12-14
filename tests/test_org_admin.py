"""Organisation self-service: an org admin manages its own users and machines.

The provider creates the organisation, its machines and one admin. That admin
then creates viewers and operators, chooses which machines each may use, and
disables or enables the organisation's machines -- never another company's.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import PASSWORD, create_user
from server import customer_config as config
from server import db, security

COMMAND_HEADERS = {"X-Client-Id": "c1", "X-Operator-Name": "tester"}


class OrgAdminCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.saved = (db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR, config.CUSTOMER_DEVICE_ID)
        db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR = root / "params.db", root / "data", root / "rmc_files"
        config.CUSTOMER_DEVICE_ID = None
        db.init_db()
        security.clear_session_cache()
        from server import main

        self.main = main
        main._unlock_failures.clear()
        self.env = patch.dict(os.environ, {"UFAM_JWT_SECRET": "org-test-secret",
                                           "UFAM_CONTROL_PASS": "shared-control-pass"})
        self.env.start()
        create_user("boss", "super_admin")
        create_user("op", "operator")
        create_user("pgp_admin", "customer_admin", device="pgp_1", company="PGP Glass")
        create_user("acme_admin", "customer_admin", device="acme_1", company="Acme")
        self.pgp = next(c["company_id"] for c in db.list_companies() if c["name"] == "PGP Glass")
        db.assign_device("pgp_2", self.pgp, db.ensure_site(self.pgp, "Main Site"), "PGP Line 2")

    def tearDown(self):
        self.env.stop()
        security.clear_session_cache()
        db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        self.temp.cleanup()

    def client(self, username, password=PASSWORD):
        client = TestClient(self.main.app)
        response = client.post("/login", json={"username": username, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    def add_member(self, username, role="customer_viewer", **extra):
        response = self.client("pgp_admin").post("/api/org/users", json={
            "username": username, "password": "member-pass-123", "role": role, **extra})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    @staticmethod
    def device_ids(client):
        return [d["device_id"] for d in client.get("/devices").json()]


class OrgConsoleTests(OrgAdminCase):
    def test_only_an_organisation_admin_opens_the_console(self):
        self.assertEqual(self.client("pgp_admin").get("/org", follow_redirects=False).status_code, 200)
        self.assertEqual(self.client("boss").get("/org", follow_redirects=False).headers["location"], "/admin")
        self.add_member("pgp_view")
        viewer = self.client("pgp_view", "member-pass-123")
        self.assertEqual(viewer.get("/org", follow_redirects=False).headers["location"], "/")
        self.assertEqual(TestClient(self.main.app).get("/org", follow_redirects=False).headers["location"], "/login")
        # The API is closed to everyone but organisation admins, staff included.
        for username in ("boss", "op"):
            self.assertEqual(self.client(username).get("/api/org/users").status_code, 403, username)
        self.assertEqual(viewer.get("/api/org/users").status_code, 403)

    def test_admin_creates_viewers_and_operators_of_its_own_company_only(self):
        admin = self.client("pgp_admin")
        self.add_member("pgp_view")
        operator = self.add_member("pgp_op", role="customer_operator")
        self.assertEqual(operator["role"], "customer_operator")
        user = db.get_user(operator["user_id"])
        self.assertEqual(user["company_id"], self.pgp)
        # It cannot create another admin, staff, or anything else.
        for role in ("customer_admin", "super_admin", "operator", "nonsense"):
            response = admin.post("/api/org/users", json={
                "username": f"x_{role}", "password": "member-pass-123", "role": role})
            self.assertEqual(response.status_code, 422, role)
        self.assertEqual(admin.post("/api/org/users", json={
            "username": "pgp_view", "password": "member-pass-123", "role": "customer_viewer"}).status_code, 409)
        listed = {u["username"] for u in admin.get("/api/org/users").json()}
        self.assertEqual(listed, {"pgp_admin", "pgp_view", "pgp_op"})
        self.assertIn("org_user_created", [row["action"] for row in db.list_audit()])

    def test_admin_cannot_touch_another_company_or_an_admin_account(self):
        acme_admin = self.client("acme_admin")
        member = self.add_member("pgp_view")
        # Another company's user: 404, not 403, so it cannot be discovered.
        self.assertEqual(acme_admin.patch(f"/api/org/users/{member['user_id']}",
                                          json={"is_active": False}).status_code, 404)
        self.assertNotIn("pgp_view", {u["username"] for u in acme_admin.get("/api/org/users").json()})
        # Admin accounts, its own included, are the provider's to change.
        admin = self.client("pgp_admin")
        own_id = db.get_user_with_hash("pgp_admin")["user_id"]
        self.assertEqual(admin.patch(f"/api/org/users/{own_id}", json={"is_active": False}).status_code, 403)
        # Machines of another company cannot be granted.
        response = admin.post("/api/org/users", json={
            "username": "sneaky", "password": "member-pass-123", "role": "customer_viewer",
            "all_devices": False, "device_ids": ["acme_1"]})
        self.assertEqual(response.status_code, 422)

    def test_reset_password_role_change_and_disable_end_the_users_sessions(self):
        member = self.add_member("pgp_view")
        admin = self.client("pgp_admin")
        session = self.client("pgp_view", "member-pass-123")
        self.assertEqual(session.get("/api/me").status_code, 200)
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"password": "brand-new-pass-1"}).status_code, 200)
        security.clear_session_cache()
        self.assertEqual(session.get("/api/me").status_code, 401)
        session = self.client("pgp_view", "brand-new-pass-1")
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"role": "customer_operator"}).status_code, 200)
        security.clear_session_cache()
        self.assertEqual(session.get("/api/me").status_code, 401)
        session = self.client("pgp_view", "brand-new-pass-1")
        self.assertEqual(session.get("/api/me").json()["role"], "customer_operator")
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"is_active": False}).status_code, 200)
        security.clear_session_cache()
        self.assertEqual(session.get("/api/me").status_code, 401)
        self.assertEqual(TestClient(self.main.app).post(
            "/login", json={"username": "pgp_view", "password": "brand-new-pass-1"}).status_code, 401)


class MachineAccessTests(OrgAdminCase):
    def test_a_user_sees_only_the_machines_its_admin_allows(self):
        member = self.add_member("pgp_view", all_devices=False, device_ids=["pgp_2"])
        self.assertEqual(member["device_ids"], ["pgp_2"])
        viewer = self.client("pgp_view", "member-pass-123")
        self.assertEqual(self.device_ids(viewer), ["pgp_2"])
        # A machine of its own organisation that it was not given: 404 everywhere.
        self.assertEqual(viewer.get("/state?device_id=pgp_1").status_code, 404)
        self.assertEqual(viewer.get("/sessions?device_id=pgp_1").status_code, 404)
        self.assertEqual(viewer.get("/api/customer/overview?device_id=pgp_1").status_code, 404)
        self.assertEqual(viewer.get("/state?device_id=pgp_2").status_code, 200)
        # Widening it takes effect on the next request, without logging in again.
        admin = self.client("pgp_admin")
        admin.patch(f"/api/org/users/{member['user_id']}", json={"all_devices": True})
        self.assertEqual(self.device_ids(viewer), ["pgp_1", "pgp_2"])
        admin.patch(f"/api/org/users/{member['user_id']}", json={"all_devices": False, "device_ids": ["pgp_1"]})
        self.assertEqual(self.device_ids(viewer), ["pgp_1"])
        # The admin always sees every machine of the organisation.
        self.assertEqual(self.device_ids(admin), ["pgp_1", "pgp_2"])

    def test_all_machines_includes_ones_registered_later(self):
        self.add_member("pgp_view")
        viewer = self.client("pgp_view", "member-pass-123")
        db.assign_device("pgp_3", self.pgp, db.ensure_site(self.pgp, "Main Site"))
        self.assertEqual(self.device_ids(viewer), ["pgp_1", "pgp_2", "pgp_3"])

    def test_disabling_a_machine_hides_it_from_members_but_not_from_the_admin(self):
        self.add_member("pgp_view")
        viewer = self.client("pgp_view", "member-pass-123")
        admin = self.client("pgp_admin")
        self.assertEqual(admin.patch("/api/org/machines/pgp_2", json={"enabled": False}).status_code, 200)
        self.assertEqual(self.device_ids(viewer), ["pgp_1"])
        self.assertEqual(viewer.get("/state?device_id=pgp_2").status_code, 404)
        self.assertEqual(self.device_ids(admin), ["pgp_1", "pgp_2"])
        listed = {m["device_id"]: m for m in admin.get("/api/org/machines").json()}
        self.assertFalse(listed["pgp_2"]["enabled"])
        # Disabling is not suspending: the machine is still accepted and recording.
        self.assertNotEqual(db.device_status("pgp_2"), "suspended")
        admin.patch("/api/org/machines/pgp_2", json={"enabled": True})
        self.assertEqual(self.device_ids(viewer), ["pgp_1", "pgp_2"])

    def test_an_admin_cannot_disable_another_companys_or_a_shared_machine(self):
        admin = self.client("pgp_admin")
        self.assertEqual(admin.patch("/api/org/machines/acme_1", json={"enabled": False}).status_code, 404)
        acme = next(c["company_id"] for c in db.list_companies() if c["name"] == "Acme")
        db.share_device("acme_1", self.pgp)
        machines = {m["device_id"]: m for m in admin.get("/api/org/machines").json()}
        self.assertFalse(machines["acme_1"]["owned"])
        self.assertEqual(admin.patch("/api/org/machines/acme_1", json={"enabled": False}).status_code, 404)
        self.assertEqual(db.company_device_ids(acme), ["acme_1"])
        self.assertIn("acme_1", self.device_ids(self.client("acme_admin")))


class ControlTests(OrgAdminCase):
    def test_operators_control_their_allowed_machines_with_their_own_password(self):
        self.add_member("pgp_op", role="customer_operator", all_devices=False, device_ids=["pgp_2"])
        operator = self.client("pgp_op", "member-pass-123")
        self.assertIn("control_machine", operator.get("/api/me").json()["permissions"])
        # The shared control password is for internal staff only.
        self.assertEqual(operator.post("/unlock-control", json={"password": "shared-control-pass"}).status_code, 403)
        self.assertEqual(operator.post("/unlock-control", json={"password": "member-pass-123"}).status_code, 200)
        self.assertNotEqual(operator.post("/api/devices/pgp_2/commands", json={"action": "stop"},
                                          headers=COMMAND_HEADERS).status_code, 403)
        self.assertEqual(operator.post("/api/devices/pgp_1/commands", json={"action": "stop"},
                                       headers=COMMAND_HEADERS).status_code, 404)
        self.assertEqual(operator.post("/api/devices/acme_1/commands", json={"action": "stop"},
                                       headers=COMMAND_HEADERS).status_code, 404)

    def test_viewers_cannot_unlock_and_staff_keep_the_shared_password(self):
        self.add_member("pgp_view")
        viewer = self.client("pgp_view", "member-pass-123")
        self.assertEqual(viewer.post("/unlock-control", json={"password": "member-pass-123"}).status_code, 403)
        op = self.client("op")
        self.assertEqual(op.post("/unlock-control", json={"password": "shared-control-pass"}).status_code, 200)
        self.assertEqual(op.post("/unlock-control", json={"password": PASSWORD}).status_code, 200)
        self.assertEqual(op.post("/unlock-control", json={"password": "wrong-password-1"}).status_code, 403)


class OwnPasswordTests(OrgAdminCase):
    def test_a_user_changes_its_own_password_and_other_sessions_end(self):
        here = self.client("pgp_admin")
        elsewhere = self.client("pgp_admin")
        wrong = here.post("/api/me/password", json={"current_password": "nope-nope-nope",
                                                    "new_password": "brand-new-pass-1"})
        self.assertEqual(wrong.status_code, 403)
        same = here.post("/api/me/password", json={"current_password": PASSWORD, "new_password": PASSWORD})
        self.assertEqual(same.status_code, 422)
        short = here.post("/api/me/password", json={"current_password": PASSWORD, "new_password": "short"})
        self.assertEqual(short.status_code, 422)
        ok = here.post("/api/me/password", json={"current_password": PASSWORD,
                                                 "new_password": "brand-new-pass-1"})
        self.assertEqual(ok.status_code, 204)
        security.clear_session_cache()
        self.assertEqual(here.get("/api/me").status_code, 200)
        self.assertEqual(elsewhere.get("/api/me").status_code, 401)
        self.assertEqual(TestClient(self.main.app).post(
            "/login", json={"username": "pgp_admin", "password": PASSWORD}).status_code, 401)
        self.client("pgp_admin", "brand-new-pass-1")
        self.assertIn("password_changed", [row["action"] for row in db.list_audit()])

    def test_only_admins_have_the_account_page(self):
        self.assertEqual(self.client("pgp_admin").get("/account").status_code, 200)
        self.assertEqual(self.client("boss").get("/account").status_code, 200)
        self.assertEqual(TestClient(self.main.app).get("/account", follow_redirects=False).headers["location"],
                         "/login")
        self.add_member("pgp_view")
        viewer = self.client("pgp_view", "member-pass-123")
        self.assertEqual(viewer.get("/account", follow_redirects=False).headers["location"], "/")
        refused = viewer.post("/api/me/password", json={"current_password": "member-pass-123",
                                                        "new_password": "brand-new-pass-1"})
        self.assertEqual(refused.status_code, 403)
        self.client("pgp_view", "member-pass-123")   # unchanged
        self.assertEqual(self.client("op").post("/api/me/password", json={
            "current_password": PASSWORD, "new_password": "brand-new-pass-1"}).status_code, 403)
        self.assertEqual(TestClient(self.main.app).post("/api/me/password", json={
            "current_password": PASSWORD, "new_password": "brand-new-pass-1"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
