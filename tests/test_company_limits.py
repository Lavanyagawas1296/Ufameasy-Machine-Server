"""Company seats, company suspension and the super admin's lock.

- Each company may have max_users active accounts (default 10, its admin
  included). Every path that adds one is refused at the limit: create, move
  into the company, reactivate. The limit cannot go below the active accounts.
- A suspended company's users cannot sign in; signed-in ones are cut off.
- An account the super admin deactivated cannot be changed by the org admin.
"""

from test_org_admin import OrgAdminCase

from server import db, security


class CompanyLimitTests(OrgAdminCase):
    def set_limit(self, limit):
        response = self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": limit})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_default_limit_is_ten_and_the_admin_counts(self):
        company = db.get_company(self.pgp)
        self.assertEqual(company["max_users"], 10)
        self.assertEqual(company["active_users"], 1)  # pgp_admin
        for n in range(9):
            self.add_member(f"member{n}")
        response = self.client("pgp_admin").post("/api/org/users", json={
            "username": "one_too_many", "password": "member-pass-123", "role": "customer_viewer"})
        self.assertEqual(response.status_code, 409)
        # Worded for the company admin, naming the provider, not the software.
        self.assertEqual(response.json()["detail"],
                         "Your organisation has reached its limit of 10 users. "
                         "Contact Unnati 5D to raise it, or deactivate a user first.")
        self.assertIsNone(db.get_user_with_hash("one_too_many"))
        org = self.client("pgp_admin").get("/api/org").json()
        self.assertEqual((org["active_users"], org["max_users"]), (10, 10))

    def test_super_admin_create_and_move_are_limited_too(self):
        self.set_limit(1)
        boss = self.client("boss")
        response = boss.post("/api/admin/users", json={
            "username": "extra", "password": "member-pass-123", "role": "customer_viewer",
            "company_id": self.pgp})
        self.assertEqual(response.status_code, 409)
        acme_view = boss.post("/api/admin/users", json={
            "username": "acme_view", "password": "member-pass-123", "role": "customer_viewer",
            "company_id": db.get_user_with_hash("acme_admin")["company_id"]}).json()
        moved = boss.patch(f"/api/admin/users/{acme_view['user_id']}", json={"company_id": self.pgp})
        self.assertEqual(moved.status_code, 409)
        self.assertNotEqual(db.get_user(acme_view["user_id"])["company_id"], self.pgp)

    def test_reactivating_takes_a_seat(self):
        self.set_limit(2)
        member = self.add_member("pgp_view")
        admin = self.client("pgp_admin")
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"is_active": False}).status_code, 200)
        self.add_member("pgp_view2")  # the freed seat
        response = admin.patch(f"/api/org/users/{member['user_id']}", json={"is_active": True})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(db.get_user(member["user_id"])["is_active"])

    def try_limit(self, limit, **extra):
        return self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": limit, **extra})

    def over_limit(self, members, limit):
        """A company already over its limit, as left by the version that allowed it."""
        for n in range(members):
            self.add_member(f"member{n}")
        with db.transaction() as conn:
            conn.execute("UPDATE companies SET max_users = ? WHERE company_id = ?", (limit, self.pgp))

    def test_the_limit_cannot_go_below_the_active_users(self):
        self.set_limit(5)
        for n in range(4):
            self.add_member(f"member{n}")
        response = self.try_limit(3)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"],
                         "Cannot set the limit to 3: PGP Glass already has 5 active users. "
                         "Deactivate 2 users in the Users tab first, then set the limit to 3.")
        company = db.get_company(self.pgp)
        self.assertEqual((company["active_users"], company["max_users"]), (5, 5))
        self.assertIn("Deactivate 1 user in", self.try_limit(4).json()["detail"])
        self.set_limit(5)   # exactly the count
        self.set_limit(10)  # raising
        self.set_limit(6)   # lowering, still above the count

    def test_the_limit_can_be_lowered_once_users_are_deactivated(self):
        members = [self.add_member(f"member{n}") for n in range(4)]
        boss = self.client("boss")
        boss.patch(f"/api/admin/users/{members[0]['user_id']}", json={"is_active": False})
        self.assertEqual(self.try_limit(3).status_code, 409)
        # One moved to another company frees a seat as well.
        acme = db.get_user_with_hash("acme_admin")["company_id"]
        self.assertEqual(boss.patch(f"/api/admin/users/{members[1]['user_id']}",
                                    json={"company_id": acme}).status_code, 200)
        self.assertEqual(self.set_limit(3)["active_users"], 3)

    def test_a_refused_limit_does_not_apply_the_rest_of_the_request(self):
        self.add_member("pgp_view")
        self.assertEqual(self.try_limit(1, is_active=False).status_code, 409)
        self.assertEqual(db.get_company(self.pgp)["is_active"], 1)

    def test_a_suspended_companys_users_still_count(self):
        self.add_member("pgp_view")
        self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"is_active": False})
        self.assertEqual(self.try_limit(1).status_code, 409)
        self.set_limit(2)

    def test_out_of_range_limits_are_refused(self):
        for value in (0, -1, 2.5, 10001, "abc", ""):
            self.assertEqual(self.try_limit(value).status_code, 422, value)
        self.assertEqual(db.get_company(self.pgp)["max_users"], 10)

    def test_a_company_already_over_its_limit(self):
        self.over_limit(members=4, limit=2)
        # Nobody is cut off, and unrelated changes still work.
        self.assertEqual(self.client("member0", "member-pass-123").get("/api/me").status_code, 200)
        self.assertEqual(self.client("boss").patch(f"/api/admin/companies/{self.pgp}",
                                                   json={"is_active": True}).status_code, 200)
        # One deactivation would not make room: the message says how many would.
        new = {"username": "extra", "password": "member-pass-123", "role": "customer_viewer"}
        response = self.client("pgp_admin").post("/api/org/users", json=new)
        self.assertEqual((response.status_code, response.json()["detail"]), (
            409, "Your organisation has 5 active users, over its limit of 2. "
                 "Contact Unnati 5D to raise it, or deactivate 4 users first."))
        response = self.client("boss").post("/api/admin/users", json={**new, "company_id": self.pgp})
        self.assertEqual((response.status_code, response.json()["detail"]), (
            409, "PGP Glass has 5 active users, over its limit of 2. "
                 "Raise it under Organisations → Users / limit, or deactivate 4 users first."))
        self.assertEqual(self.try_limit(4).status_code, 409)  # better, still too low
        member = db.get_user_with_hash("member0")
        self.assertEqual(self.client("pgp_admin").patch(f"/api/org/users/{member['user_id']}",
                                                        json={"is_active": False}).status_code, 200)
        self.set_limit(4)

    def test_an_admin_with_the_only_seat_is_not_told_to_deactivate_someone(self):
        self.set_limit(1)
        response = self.client("pgp_admin").post("/api/org/users", json={
            "username": "extra", "password": "member-pass-123", "role": "customer_viewer"})
        self.assertEqual(response.json()["detail"],
                         "Your organisation has reached its limit of 1 user. Contact Unnati 5D to raise it.")

    def test_lowering_the_limit_counts_a_user_being_added_at_that_moment(self):
        import threading
        import time

        self.add_member("pgp_view")
        holder = db.get_conn()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO users (username, username_key, password_hash, role, company_id, is_active,"
                       " created_at, updated_at) VALUES ('pgp_y', 'pgp_y', 'h', 'customer_viewer', ?, 1, 't', 't')",
                       (self.pgp,))
        result = {}

        def lower():
            try:
                db.update_company(self.pgp, max_users=2)
                result["outcome"] = "lowered"
            except db.LimitBelowActiveUsers as exc:
                result["outcome"] = exc.active

        thread = threading.Thread(target=lower)
        thread.start()
        time.sleep(0.5)
        holder.commit()
        holder.close()
        thread.join(10)
        self.assertEqual(result.get("outcome"), 3)
        self.assertEqual(db.get_company(self.pgp)["max_users"], 10)

    def test_only_the_super_admin_changes_a_company(self):
        response = self.client("pgp_admin").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": 50})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client("boss").patch("/api/admin/companies/9999",
                                                   json={"max_users": 5}).status_code, 404)
        self.assertEqual(self.client("boss").patch(f"/api/admin/companies/{self.pgp}",
                                                   json={"max_users": 0}).status_code, 422)


class CompanySuspendTests(OrgAdminCase):
    def test_suspended_company_cannot_sign_in_and_is_cut_off(self):
        self.add_member("pgp_view")
        signed_in = self.client("pgp_view", "member-pass-123")
        response = self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"is_active": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(signed_in.get("/api/me").status_code, 401)
        from fastapi.testclient import TestClient
        login = TestClient(self.main.app).post("/login", json={"username": "pgp_admin",
                                                               "password": "test-password-123"})
        self.assertEqual(login.status_code, 401)
        # Another company is unaffected.
        self.assertEqual(self.client("acme_admin").get("/api/me").status_code, 200)
        self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"is_active": True})
        self.assertEqual(self.client("pgp_view", "member-pass-123").get("/api/me").status_code, 200)


class SuperAdminLockTests(OrgAdminCase):
    def test_org_admin_cannot_undo_a_super_admin_deactivation(self):
        member = self.add_member("pgp_view")
        boss = self.client("boss")
        self.assertEqual(boss.patch(f"/api/admin/users/{member['user_id']}",
                                    json={"is_active": False}).status_code, 200)
        self.assertTrue(db.get_user(member["user_id"])["locked_by_admin"])
        admin = self.client("pgp_admin")
        for change in ({"is_active": True}, {"password": "another-pass-123"}, {"role": "customer_operator"}):
            for path in (f"/api/org/users/{member['user_id']}", f"/api/admin/users/{member['user_id']}"):
                response = admin.patch(path, json=change)
                self.assertEqual(response.status_code, 403, (path, change, response.text))
        self.assertFalse(db.get_user(member["user_id"])["is_active"])
        # The super admin can undo it, which also unlocks it.
        self.assertEqual(boss.patch(f"/api/admin/users/{member['user_id']}",
                                    json={"is_active": True}).status_code, 200)
        self.assertFalse(db.get_user(member["user_id"])["locked_by_admin"])
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"is_active": False}).status_code, 200)

    def test_org_admin_deactivation_is_not_locked(self):
        member = self.add_member("pgp_view")
        admin = self.client("pgp_admin")
        admin.patch(f"/api/org/users/{member['user_id']}", json={"is_active": False})
        self.assertFalse(db.get_user(member["user_id"])["locked_by_admin"])
        self.assertEqual(admin.patch(f"/api/org/users/{member['user_id']}",
                                     json={"is_active": True}).status_code, 200)


ORIGIN = {"origin": "http://testserver"}


class ReviewRegressionTests(OrgAdminCase):
    """Bugs found reviewing the limit / suspend / lock change."""

    def test_reactivation_reads_the_current_state_under_the_write_lock(self):
        # Request A (uncommitted) deactivates x and adds y; request B reactivates x.
        # B used to read x's old state before taking the write lock, skip the
        # limit check, and leave the company at 3 of 2.
        import threading
        import time

        self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": 2})
        x = self.add_member("pgp_x")
        holder = db.get_conn()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("UPDATE users SET is_active = 0 WHERE user_id = ?", (x["user_id"],))
        holder.execute("INSERT INTO users (username, username_key, password_hash, role, company_id, is_active,"
                       " created_at, updated_at) VALUES ('pgp_y', 'pgp_y', 'h', 'customer_viewer', ?, 1, 't', 't')",
                       (self.pgp,))
        result = {}

        def reactivate():
            try:
                db.update_user(x["user_id"], is_active=True)
                result["outcome"] = "reactivated"
            except db.UserLimitReached:
                result["outcome"] = "limit"

        thread = threading.Thread(target=reactivate)
        thread.start()
        time.sleep(0.5)
        holder.commit()
        holder.close()
        thread.join(10)
        self.assertEqual(result.get("outcome"), "limit")
        self.assertEqual(db.get_company(self.pgp)["active_users"], 2)

    def test_a_refused_reactivation_changes_nothing(self):
        # Machine access used to be saved before the seat check that refused the
        # request. Simulated race: the console's own count says a seat is free.
        from unittest.mock import patch

        self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": 2})
        member = self.add_member("pgp_view")
        admin = self.client("pgp_admin")
        admin.patch(f"/api/org/users/{member['user_id']}", json={"is_active": False})
        self.add_member("pgp_view2")
        stale = {**db.get_company(self.pgp), "active_users": 1}
        with patch.object(db, "get_company", return_value=stale):
            response = admin.patch(f"/api/org/users/{member['user_id']}",
                                   json={"is_active": True, "all_devices": False, "device_ids": ["pgp_2"]})
        self.assertEqual(response.status_code, 409, response.text)
        user = db.get_user(member["user_id"])
        self.assertFalse(user["is_active"])
        self.assertTrue(user["all_devices"])
        self.assertEqual(db.user_device_ids(member["user_id"]), [])

    def test_suspending_a_company_closes_its_live_feeds(self):
        from starlette.websockets import WebSocketDisconnect

        self.add_member("pgp_view")
        boss = self.client("boss")
        with self.client("pgp_admin").websocket_connect("/ws?view=machine", headers=ORIGIN) as machine_feed, \
                self.client("pgp_view", "member-pass-123").websocket_connect("/ws", headers=ORIGIN) as report_feed, \
                boss.websocket_connect("/ws", headers=ORIGIN) as staff_feed:
            for ws in (machine_feed, report_feed, staff_feed):
                ws.receive_json()
            boss.patch(f"/api/admin/companies/{self.pgp}", json={"is_active": False})
            machine_feed.portal.call(self.main.close_signed_out_sockets)
            for ws in (machine_feed, report_feed):
                with self.assertRaises(WebSocketDisconnect) as closed:
                    ws.receive_json()
                self.assertEqual(closed.exception.code, 1008)

            # Staff are not part of any company: their feed keeps running.
            async def push():
                await self.main.manager.broadcast({"type": "session_reset"})
            staff_feed.portal.call(push)
            self.assertEqual(staff_feed.receive_json()["type"], "session_reset")

    def test_a_deactivated_users_live_feed_is_closed(self):
        from starlette.websockets import WebSocketDisconnect

        member = self.add_member("pgp_view")
        with self.client("pgp_view", "member-pass-123").websocket_connect("/ws", headers=ORIGIN) as ws:
            ws.receive_json()
            self.client("boss").patch(f"/api/admin/users/{member['user_id']}", json={"is_active": False})
            ws.portal.call(self.main.close_signed_out_sockets)
            with self.assertRaises(WebSocketDisconnect):
                ws.receive_json()


class ReviewVerificationTests(OrgAdminCase):
    """What the review checked that was already right; kept so it stays right."""

    def test_suspend_covers_every_company_role_but_not_staff_or_machine_data(self):
        from fastapi.testclient import TestClient

        boss = self.client("boss")
        machine = boss.post("/api/admin/devices", json={"device_id": "pgp_live", "company_id": self.pgp}).json()
        self.add_member("pgp_view")
        self.add_member("pgp_op", role="customer_operator")
        boss.patch(f"/api/admin/companies/{self.pgp}", json={"is_active": False})
        anon = TestClient(self.main.app)
        for username, password in (("pgp_admin", "test-password-123"), ("pgp_view", "member-pass-123"),
                                   ("pgp_op", "member-pass-123")):
            self.assertEqual(anon.post("/login", json={"username": username, "password": password}).status_code,
                             401, username)
        self.assertEqual(self.client("boss").get("/api/me").status_code, 200)
        self.assertEqual(self.client("op").get("/api/me").status_code, 200)
        ingest = anon.post("/api/ingest/events", json={"events": []},
                           headers={"Authorization": f"Bearer pgp_live:{machine['password']}"})
        self.assertEqual(ingest.status_code, 200, ingest.text)

    def test_an_existing_database_gets_the_new_columns_with_defaults(self):
        # A params.db from before this change: the columns are missing.
        import sqlite3

        db.ensure_company("Old Co")
        conn = sqlite3.connect(db.DB_PATH)
        for table, column in (("companies", "max_users"), ("companies", "is_active"), ("users", "locked_by_admin")):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.commit()
        conn.close()
        db.init_db()
        company = next(c for c in db.list_companies() if c["name"] == "Old Co")
        self.assertEqual((company["max_users"], company["is_active"]), (10, 1))
        self.assertTrue(all(u["locked_by_admin"] == 0 for u in db.list_users()))

    def test_company_admins_cannot_lift_a_lock_or_the_limit_through_the_staff_api(self):
        member = self.add_member("pgp_view")
        self.client("boss").patch(f"/api/admin/users/{member['user_id']}", json={"is_active": False})
        admin = self.client("pgp_admin")
        self.assertEqual(admin.patch(f"/api/admin/companies/{self.pgp}", json={"is_active": True}).status_code, 403)
        self.assertEqual(admin.post("/api/admin/users", json={
            "username": "pgp_view", "password": "member-pass-123", "role": "customer_viewer"}).status_code, 409)
        listed = {u["username"]: u for u in admin.get("/api/org/users").json()}
        self.assertTrue(listed["pgp_view"]["locked_by_admin"])


class AdminConsoleTextTests(OrgAdminCase):
    def test_an_unlocked_inactive_account_is_not_attributed_to_the_org_admin(self):
        # No browser in the suite: a static check on the console script. An
        # unlocked inactive account may predate the lock or be a staff account.
        from pathlib import Path

        script = (Path(__file__).resolve().parent.parent / "ui" / "admin.js").read_text(encoding="utf-8")
        self.assertNotIn("by org admin", script)
        self.assertIn("const locked = !u.is_active && u.locked_by_admin;", script)
        self.assertIn('locked ? "🔒" : ""', script)
        # There can be several super admins: it may not have been this one.
        self.assertNotIn("by you", script)


class LiveFeedRecheckTests(OrgAdminCase):
    def test_the_recheck_does_not_keep_an_idle_session_alive(self):
        # Only a person's requests count as activity: the background recheck of
        # an open feed must not slide the idle timeout.
        from datetime import datetime, timedelta, timezone

        from server.security import AUTH_COOKIE_NAME

        client = self.client("pgp_admin")
        token_hash = security._token_hash(client.cookies.get(AUTH_COOKIE_NAME))
        with client.websocket_connect("/ws?view=machine", headers=ORIGIN) as ws:
            ws.receive_json()
            # Idle for two hours since connecting, still inside the idle timeout.
            idle_since = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            with db.transaction() as conn:
                conn.execute("UPDATE user_sessions SET last_seen_at = ? WHERE token_hash = ?",
                             (idle_since, token_hash))
            before = db.get_login_session(token_hash)
            security.clear_session_cache()
            ws.portal.call(self.main.close_signed_out_sockets)
            after = db.get_login_session(token_hash)
        self.assertEqual((after["last_seen_at"], after["expires_at"]),
                         (before["last_seen_at"], before["expires_at"]))


class MessageWordingTests(OrgAdminCase):
    def test_the_super_admin_is_told_how_to_raise_the_limit(self):
        self.client("boss").patch(f"/api/admin/companies/{self.pgp}", json={"max_users": 1})
        response = self.client("boss").post("/api/admin/users", json={
            "username": "extra", "password": "member-pass-123", "role": "customer_viewer",
            "company_id": self.pgp})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"],
                         "PGP Glass has reached its limit of 1 user. "
                         "Raise it under Organisations → Users / limit, or deactivate a user first.")

    def test_the_provider_name_comes_from_the_setting(self):
        from unittest.mock import patch

        member = self.add_member("pgp_view")
        self.client("boss").patch(f"/api/admin/users/{member['user_id']}", json={"is_active": False})
        with patch.dict("os.environ", {"UFAM_PROVIDER_NAME": "Acme Services"}):
            response = self.client("pgp_admin").patch(f"/api/org/users/{member['user_id']}",
                                                      json={"is_active": True})
            org = self.client("pgp_admin").get("/api/org").json()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"],
                         "This account was disabled by Acme Services. Only Acme Services can change it.")
        self.assertEqual(org["provider"], "Acme Services")
