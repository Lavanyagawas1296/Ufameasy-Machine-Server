"""UFAM_CUSTOMER_RMC=0: no Remote Machine Control for customer accounts.

Off: customers lose the Control Panel and every command, control lock and RMC
file call; they keep the live dashboard, logs, job deletion and the page they
land on. Staff keep everything. On (the default): nothing changes.
"""

import os
from pathlib import Path
from unittest.mock import patch

from auth_helpers import PASSWORD
from test_org_admin import COMMAND_HEADERS, OrgAdminCase

from server import db, security

ROOT = Path(__file__).resolve().parent.parent

# (method, path, json) for every Remote Machine Control call a browser makes.
RMC_CALLS = [
    ("post", "/unlock-control", {"password": "member-pass-123"}),
    ("post", "/api/devices/pgp_1/commands", {"action": "stop"}),
    ("post", "/api/devices/pgp_1/lock", {}),
    ("delete", "/api/devices/pgp_1/lock", None),
    ("post", "/api/devices/pgp_1/lock/request-release", {}),
    ("post", "/api/devices/pgp_1/lock/heartbeat", {}),
    ("get", "/api/rmc/files", None),
    ("post", "/api/rmc/files", None),
    ("delete", "/api/rmc/files/abc", None),
]


def call(client, method, path, body):
    kwargs = {"headers": COMMAND_HEADERS}
    if body is not None:
        kwargs["json"] = body
    return getattr(client, method)(path, **kwargs)


class CustomerRmcSwitchTests(OrgAdminCase):
    def setUp(self):
        super().setUp()
        self.add_member("pgp_op", role="customer_operator")
        self.add_member("pgp_view")

    def switch_off(self):
        env = patch.dict(os.environ, {"UFAM_CUSTOMER_RMC": "0"})
        env.start()
        self.addCleanup(env.stop)

    def perms(self, client):
        return set(client.get("/api/me").json()["permissions"])

    def test_on_by_default_nothing_changes(self):
        self.assertTrue(security.customer_rmc_enabled())
        for client in (self.client("pgp_admin"), self.client("pgp_op", "member-pass-123")):
            self.assertTrue({"control_machine", "use_rmc"} <= self.perms(client))
        self.assertNotIn("use_rmc", self.perms(self.client("pgp_view", "member-pass-123")))
        # Customer admins may still unlock and send commands.
        admin = self.client("pgp_admin")
        self.assertEqual(admin.post("/unlock-control", json={"password": PASSWORD}).status_code, 200)
        self.assertNotEqual(admin.post("/api/devices/pgp_1/commands", json={"action": "stop"},
                                       headers=COMMAND_HEADERS).status_code, 403)

    def test_off_refuses_every_rmc_call_for_customers(self):
        self.switch_off()
        clients = {"pgp_admin": self.client("pgp_admin"),
                   "pgp_op": self.client("pgp_op", "member-pass-123")}
        for username, client in clients.items():
            perms = self.perms(client)
            self.assertNotIn("use_rmc", perms, username)
            self.assertIn("control_machine", perms, username)  # logs etc. stay
            for method, path, body in RMC_CALLS:
                response = call(client, method, path, body)
                self.assertEqual(response.status_code, 403, f"{username} {method} {path}: {response.text}")

    def test_off_keeps_rmc_for_staff(self):
        self.switch_off()
        for username in ("boss", "op"):
            client = self.client(username)
            self.assertIn("use_rmc", self.perms(client), username)
            self.assertEqual(client.post("/unlock-control", json={"password": "shared-control-pass"}).status_code,
                             200, username)
            self.assertEqual(client.get("/api/rmc/files").status_code, 200, username)

    def test_off_keeps_the_rest_of_the_dashboard(self):
        admin = self.client("pgp_admin")
        landing_on = admin.get("/", follow_redirects=False)
        self.switch_off()
        landing_off = admin.get("/", follow_redirects=False)
        # Same page as before (PGP users must not be moved to another dashboard).
        self.assertEqual((landing_off.status_code, landing_off.text), (landing_on.status_code, landing_on.text))
        self.assertEqual(admin.get("/devices").status_code, 200)
        self.assertEqual(admin.get("/api/rmc/config").status_code, 200)
        self.assertNotEqual(admin.get("/logs/fetch", params={"device_id": "pgp_1"}).status_code, 403)
        self.assertNotEqual(admin.get("/logs/view", params={"device_id": "pgp_1"}).status_code, 403)

    def test_off_gives_customers_the_viewer_rmc_role(self):
        self.switch_off()
        user = security.CurrentUser(user_id=1, username="x", role=security.CUSTOMER_ADMIN, company_id=self.pgp)
        self.assertEqual(user.rmc_role, "viewer")
        staff = security.CurrentUser(user_id=2, username="y", role=security.OPERATOR, company_id=None)
        self.assertEqual(staff.rmc_role, "operator")

    def test_only_zero_turns_it_off(self):
        for value, expected in (("0", False), (" 0 ", False), ("1", True), ("", True), ("off", True)):
            with patch.dict(os.environ, {"UFAM_CUSTOMER_RMC": value}):
                self.assertEqual(security.customer_rmc_enabled(), expected, repr(value))

    def test_the_dashboard_hides_the_control_panel_on_use_rmc(self):
        page = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("if (!perms.includes('use_rmc')) hiddenViews.push('controlPanel');", page)
        self.assertIn("hiddenViews.push('machineAccess');", page)
