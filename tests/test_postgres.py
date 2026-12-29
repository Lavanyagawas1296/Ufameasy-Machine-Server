"""PostgreSQL backend tests (run against TEST_DATABASE_URL; skipped when unset).

The test database is wiped on every run — never point this at production.
"""

import json
import os
import unittest
from unittest.mock import patch

TEST_URL = os.getenv("TEST_DATABASE_URL", "").strip()

_TABLES = (
    "telemetry_events, rmc_command_history, rmc_commands, rmc_control_locks, rmc_lock_events, "
    "rmc_server_files, gcode_files, gcode_file_devices, device_shares, device_credentials, param_snapshots, slice_data, runtime_log, "
    "sessions, devices, user_sessions, audit_log, users, sites, companies"
)


@unittest.skipUnless(TEST_URL.startswith("postgresql"), "TEST_DATABASE_URL not configured")
class PostgresBackendTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"DATABASE_URL": TEST_URL, "UFAM_INGEST_KEY": "test-key",
             "UFAM_ALLOW_LEGACY_INGEST_KEY": "1"})
        self.env.start()
        from server import db

        self.db = db
        db.init_db()
        with db.transaction() as conn:
            conn.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")

    def tearDown(self):
        self.env.stop()

    def test_backend_is_postgres(self):
        self.assertTrue(self.db.using_postgres())
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT 1 AS one").fetchone()["one"], 1)

    def test_sessions_runtime_and_replay(self):
        db = self.db
        db.create_session("s1", "machine-a", "part.nc", "10")  # device row is created for the FK
        db.insert_slice_data("s1", "2", {"power": 400})
        db.insert_runtime_log("s1", {"current_layer": "3", "laser_on": True, "MAX_LASER_POWER": 2000,
                                     "laser_power": "bad", "xma": [1.5, 2]})
        latest = db.get_runtime_latest("s1")
        self.assertEqual((latest["current_layer"], latest["laser_on"], latest["laser_power"]), (3, 1, None))
        self.assertEqual(json.loads(latest["xma"]), [1.5, 2])
        session, runtime, slices = db.get_session_replay_rows("s1")
        self.assertEqual(session["device_id"], "machine-a")
        self.assertEqual(runtime[0]["MAX_LASER_POWER"], 2000.0)
        self.assertEqual(slices[0]["slice_index"], 2)
        self.assertEqual([s["session_id"] for s in db.get_running_sessions()], ["s1"])
        db.close_session("s1", "completed")
        self.assertEqual(db.get_running_sessions(), [])
        db.delete_session("s1")
        self.assertEqual(db.list_sessions(), [])

    def test_a_user_who_issued_machine_passwords_can_be_deleted(self):
        # PostgreSQL enforces device_credentials.created_by; SQLite does not.
        db = self.db
        company = db.ensure_company("PGP Glass")
        db.assign_device("m1", company, db.ensure_site(company, "Main"))
        user = db.create_user("issuer", "hash", "super_admin")
        db.create_device_credential("m1", "m1-hash", created_by=user)
        db.set_user_devices(user, False, ["m1"])
        db.create_login_session("token-hash", user, "2099-01-01T00:00:00+00:00", None, None)
        self.assertTrue(db.delete_user(user))
        self.assertIsNone(db.get_user(user))
        self.assertIsNone(db.get_login_session("token-hash"))
        self.assertEqual([c["password_hash"] for c in db.live_device_credentials("m1")], ["m1-hash"])
        self.assertFalse(db.delete_user(user))

    def test_machine_credentials_view_for_the_mqtt_broker(self):
        db = self.db
        company = db.ensure_company("PGP Glass")
        for device in ("m1", "m2", "m3"):
            db.assign_device(device, company, db.ensure_site(company, "Main"))
        db.create_device_credential("m1", "old-hash")
        db.create_device_credential("m1", "new-hash")
        revoked = db.create_device_credential("m2", "revoked-hash")
        db.revoke_device_credential(revoked)
        db.create_device_credential("m2", "expired-hash", expires_at="2020-01-01T00:00:00+00:00")
        db.create_device_credential("m3", "m3-hash")
        db.set_device_status("m3", "suspended")
        with db.connection() as conn:
            rows = {r["device_id"]: r for r in conn.execute("SELECT * FROM machine_credentials").fetchall()}
        self.assertEqual(set(rows), {"m1", "m3"})  # one row per machine, only live passwords
        self.assertEqual((rows["m1"]["password_hash"], rows["m1"]["enabled"]), ("new-hash", True))
        self.assertFalse(rows["m3"]["enabled"])

    def test_company_scoping(self):
        db = self.db
        a, b = db.ensure_company("A"), db.ensure_company("B")
        db.assign_device("m1", a, db.ensure_site(a, "Main"))
        db.share_device("m1", b)
        db.share_device("m1", b)
        self.assertEqual(db.company_device_ids(b), ["m1"])
        self.assertEqual([d["company_id"] for d in db.list_company_devices(b)], [a])
        for file_id, company in (("f-a", a), ("f-b", b), ("f-staff", None)):
            db.create_rmc_server_file(file_id, "part.nc", 1, "s" * 64, "u", "2026-01-01", file_id, company)
        self.assertEqual([f["file_id"] for f in db.list_rmc_server_files(b)], ["f-b"])
        self.assertEqual(len(db.list_rmc_server_files()), 3)
        self.assertEqual(db.get_rmc_server_file_by_sha256("s" * 64)["file_id"], "f-staff")
        with self.assertRaises(db.IntegrityError):
            db.create_rmc_server_file("f-2", "part.nc", 1, "s" * 64, "u", "2026-01-01", "f-2", None)
        db.link_gcode_to_device("s" * 64, "m1", "part.nc")
        db.link_gcode_to_device("s" * 64, "m1", "renamed.nc")
        from server import customer_stats
        with customer_stats.device_scope("m1"):  # valid SQL on PostgreSQL; nothing on disk
            self.assertIsNone(customer_stats._available_gcode_file("renamed.nc"))

    def test_rmc_commands_locks_and_files(self):
        db = self.db
        db.register_device("machine-a", "machine-a")
        db.create_rmc_command({"cmd_id": "c1", "device_id": "machine-a", "action": "load",
                               "params": {"file_id": "f1"}, "issued_by": "op", "issued_at": "2026-01-01"})
        self.assertTrue(db.is_rmc_file_in_flight("f1"))
        self.assertTrue(db.update_rmc_command("c1", "accepted"))
        self.assertFalse(db.update_rmc_command("missing", "accepted"))
        self.assertEqual(db.mark_rmc_inflight_unknown(), 1)
        self.assertEqual([h["status"] for h in db.get_rmc_command("c1")["history"]], ["sent", "accepted", "unknown"])

        db.upsert_rmc_lock("machine-a", "op", "client", "Operator")
        db.upsert_rmc_lock("machine-a", "op2", "client", "Operator 2")
        self.assertEqual(db.get_rmc_lock("machine-a")["issued_by"], "op2")
        db.delete_rmc_locks_for_owner("op2", "client")
        self.assertIsNone(db.get_rmc_lock("machine-a"))

        db.create_rmc_server_file("f1", "a.nc", 3, "abc", "op", "2026-01-01", "f1.nc")
        with self.assertRaises(db.IntegrityError):
            db.create_rmc_server_file("f2", "a.nc", 3, "abc", "op", "2026-01-01", "f2.nc")
        self.assertTrue(db.delete_rmc_server_file("f1"))

    def test_tenancy_assignment(self):
        db = self.db
        company = db.ensure_company("PGP Glass")
        self.assertEqual(db.ensure_company("PGP Glass"), company)
        site = db.ensure_site(company, "Main Site")
        db.assign_device("device_001", company, site)
        device = db.list_devices()[0]
        self.assertEqual((device["company_id"], device["site_id"]), (company, site))

    def test_ingest_endpoint_dedupes_and_stores_jsonb(self):
        from fastapi.testclient import TestClient
        from fastapi import FastAPI
        from server.ingest_routes import ingest_router, _RATE_BUCKETS

        _RATE_BUCKETS.clear()
        app = FastAPI()
        app.include_router(ingest_router)
        client = TestClient(app)
        events = [
            {"event_id": "e1", "timestamp": "2026-12-09T10:00:00", "event_type": "PrintJobEvent",
             "severity": "INFO", "payload": {"status": "started", "session_id": "s1"}},
            {"event_id": "e2", "event_type": "AlarmEvent", "payload": "not-json\x00"},
        ]
        headers = {"X-API-Key": "test-key", "X-Device-Id": "device_001"}
        first = client.post("/api/ingest/events", json={"events": events}, headers=headers).json()
        second = client.post("/api/ingest/events", json={"events": events}, headers=headers).json()
        self.assertEqual((first["accepted"], first["duplicates"]), (2, 0))
        self.assertEqual((second["accepted"], second["duplicates"]), (0, 2))
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT payload->>'status' AS status, device_id FROM telemetry_events WHERE event_id = ?", ("e1",)
            ).fetchone()
        self.assertEqual((row["status"], row["device_id"]), ("started", "device_001"))

    def test_finished_jobs_and_logs_read_from_postgres(self):
        from datetime import datetime, timedelta
        from server import routes

        self.db.insert_telemetry_events([
            {"event_id": "a", "timestamp": "09/12/2026 10:00:00.000 AM", "event_type": "PrintJobEvent",
             "payload": {"status": "started"}},
            {"event_id": "b", "timestamp": "09/12/2026 11:00:00.000 AM", "event_type": "PrintJobEvent",
             "payload": {"status": "completed"}},
        ], "device_001")
        count = routes._count_finished_jobs(None, timedelta(days=1), now=datetime(2026, 12, 9, 12))
        self.assertEqual(count, 1)
        self.assertEqual(routes._count_finished_jobs(None, timedelta(days=1), now=datetime(2026, 12, 9, 12),
                                                     device_id="other_machine"), 0)
        logs = routes._local_log_rows("device_001", 10)
        self.assertEqual([r["event_id"] for r in logs], ["b", "a"])
        self.assertEqual(json.loads(logs[0]["payload"]), {"status": "completed"})
        self.assertEqual(routes._local_log_rows("other_machine", 10), [])

    def test_customer_telemetry_is_scoped_to_its_machine(self):
        from server import customer_stats

        self.db.insert_telemetry_events([{"event_id": "pgp-1", "event_type": "AlarmEvent", "severity": "ERROR",
                                          "payload": {"message": "pgp alarm"}}], "pgp_machine")
        self.db.insert_telemetry_events([{"event_id": "acme-1", "event_type": "AlarmEvent", "severity": "ERROR",
                                          "payload": {"message": "acme alarm"}}], "acme_machine")
        with customer_stats.device_scope("pgp_machine"):
            rows = customer_stats._read_rows("SELECT event_id FROM telemetry_events WHERE severity = ?", ("ERROR",))
            pgp_latest = customer_stats.latest_telemetry_event_id()
        with customer_stats.device_scope("acme_machine"):
            acme_latest = customer_stats.latest_telemetry_event_id()
        self.assertEqual([r["event_id"] for r in rows], ["pgp-1"])
        self.assertLess(pgp_latest, acme_latest)

    def test_users_and_sessions_on_postgres(self):
        from server import security

        company = self.db.ensure_company("PGP Glass")
        user_id = self.db.create_user("Unnati 5d", security.hash_password("a-long-password"), "super_admin")
        self.assertEqual(self.db.get_user_with_hash("unnati 5D")["user_id"], user_id)
        token = security.create_login_session(self.db.get_user(user_id), "127.0.0.1", "test")
        self.assertEqual(security.authenticate_token(token).role, "super_admin")
        security.end_login_session(token)
        self.assertIsNone(security.authenticate_token(token))
        self.db.create_user("pgp", security.hash_password("a-long-password"), "customer_viewer", company)
        self.assertEqual([u["username"] for u in self.db.list_users(company)], ["pgp"])
        self.db.add_audit("login", user_id=user_id, username="Unnati 5d", detail={"x": 1})
        self.assertEqual(self.db.list_audit()[0]["action"], "login")

    def test_user_limit_holds_under_concurrent_creates(self):
        # Many admins adding users to one company at the same moment: exactly the
        # free seats are filled, the rest get UserLimitReached, never a deadlock.
        import threading

        company = self.db.ensure_company("Busy Co")
        self.db.update_company(company, max_users=3)
        barrier = threading.Barrier(8)
        outcomes = []

        def add(n):
            barrier.wait()
            try:
                self.db.create_user(f"busy{n}", "hash", "customer_viewer", company)
                outcomes.append("created")
            except self.db.UserLimitReached:
                outcomes.append("limit")
            except Exception as exc:  # deadlock, serialization failure, ...
                outcomes.append(type(exc).__name__)

        threads = [threading.Thread(target=add, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted(outcomes), ["created"] * 3 + ["limit"] * 5)
        self.assertEqual(self.db.get_company(company)["active_users"], 3)

    def test_reactivation_reads_the_current_state_under_a_lock(self):
        # Request A deactivates x and adds y (uncommitted); request B reactivates x.
        # B must see A's result once A commits, so the company ends at its limit.
        import threading
        import time

        company = self.db.ensure_company("Race Co")
        self.db.update_company(company, max_users=2)
        self.db.create_user("race_admin", "hash", "customer_admin", company)
        x = self.db.create_user("race_x", "hash", "customer_viewer", company)
        result = {}
        with self.db.transaction() as conn:
            conn.execute("UPDATE users SET is_active = 0 WHERE user_id = ?", (x,))
            conn.execute("INSERT INTO users (username, username_key, password_hash, role, company_id, is_active,"
                         " created_at, updated_at) VALUES ('race_y', 'race_y', 'h', 'customer_viewer', ?, 1, 't', 't')",
                         (company,))

            def reactivate():
                try:
                    self.db.update_user(x, is_active=True)
                    result["outcome"] = "reactivated"
                except self.db.UserLimitReached:
                    result["outcome"] = "limit"

            thread = threading.Thread(target=reactivate)
            thread.start()
            time.sleep(0.5)
        thread.join(30)
        self.assertEqual(result.get("outcome"), "limit")
        self.assertEqual(self.db.get_company(company)["active_users"], 2)

    def test_lowering_the_limit_races_with_adding_users(self):
        # Whichever wins each round, the company never ends above its limit.
        import threading

        for round_ in range(5):
            company = self.db.ensure_company(f"Lower Co {round_}")
            self.db.create_user(f"lower{round_}_admin", "hash", "customer_admin", company)
            barrier = threading.Barrier(5)
            unexpected = []

            def run(action):
                barrier.wait()
                try:
                    action()
                except (self.db.UserLimitReached, self.db.LimitBelowActiveUsers):
                    pass
                except Exception as exc:  # deadlock, serialization failure, ...
                    unexpected.append(repr(exc))

            actions = [lambda n=n: self.db.create_user(f"lower{round_}_{n}", "hash", "customer_viewer", company)
                       for n in range(4)]
            actions.append(lambda: self.db.update_company(company, max_users=2))
            threads = [threading.Thread(target=run, args=(a,)) for a in actions]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            row = self.db.get_company(company)
            self.assertEqual(unexpected, [])
            self.assertLessEqual(row["active_users"], row["max_users"])

    def test_sqlite_migration_stores_payload_as_json_object(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from tools.migrate_sqlite_to_pg import migrate_telemetry

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "telemetry.u5d"
            conn = sqlite3.connect(source)
            conn.execute("CREATE TABLE telemetry_events (id INTEGER PRIMARY KEY, event_id TEXT, timestamp TEXT,"
                         " category TEXT, severity TEXT, source TEXT, session_id TEXT, event_type TEXT, payload TEXT)")
            conn.execute("INSERT INTO telemetry_events (event_id, event_type, payload) VALUES (?, ?, ?)",
                         ("m1", "PrintJobEvent", '{"status": "started"}'))
            conn.commit()
            conn.close()
            migrate_telemetry(self.db.get_engine(), source, "device_001")
        with self.db.connection() as conn:
            row = conn.execute("SELECT jsonb_typeof(payload) AS t, payload->>'status' AS status"
                               " FROM telemetry_events WHERE event_id = 'm1'").fetchone()
        self.assertEqual((row["t"], row["status"]), ("object", "started"))


    def test_retention_purge_reads_the_machine_date_format(self):
        from datetime import datetime, timezone

        stamps = ["14/12/2026 06:16:18.839 PM", "01/12/2026 09:00:00 AM", "20/11/2026 10:00:00 AM",
                  "2026-12-01T08:00:00Z", "13/06/2026 11:00:00 PM", "2026-01-05T10:00:00+00:00",
                  "not a date"]
        with self.db.transaction() as conn:
            for i, stamp in enumerate(stamps):
                conn.execute("INSERT INTO telemetry_events (event_id, timestamp, event_type, payload)"
                             " VALUES (?, ?, 'PrintJobEvent', '{}')", (f"e{i}", stamp))
        # 180 days before 2026-12-11 is 2026-06-14: only the two older rows go.
        removed = self.db.purge_old_telemetry(180, now=datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertEqual(removed["telemetry_events"], 2)
        with self.db.connection() as conn:
            left = {r[0] for r in conn.execute("SELECT timestamp FROM telemetry_events").fetchall()}
        self.assertEqual(left, set(stamps) - {"13/06/2026 11:00:00 PM", "2026-01-05T10:00:00+00:00"})

    def test_retention_purge_keeps_each_machines_current_settings(self):
        from datetime import datetime, timezone
        from server.routes import _machine_services

        def event(event_id, cloud, day):
            services = {"cloud_sync": cloud, "mqtt": True, "remote_control": True}
            return {"event_id": event_id, "timestamp": f"{day}/01/2026 09:00:00 AM",
                    "event_type": "SettingChangedEvent", "payload": json.dumps({"services": services})}

        self.db.insert_telemetry_events([event("a1", True, "01"), event("a2", False, "02")], "machine-a")
        self.db.insert_telemetry_events([event("b1", False, "03"), event("b2", True, "04")], "machine-b")
        removed = self.db.purge_old_telemetry(180, now=datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertEqual(removed["telemetry_events"], 2)
        self.assertIs(_machine_services("machine-a")["cloud_sync"], False)
        self.assertIs(_machine_services("machine-b")["cloud_sync"], True)


if __name__ == "__main__":
    unittest.main()
