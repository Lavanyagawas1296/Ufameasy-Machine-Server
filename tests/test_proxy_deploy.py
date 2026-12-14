"""Behaviour the Docker/nginx deployment relies on (docs/HANDOVER.md section 10)."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import PASSWORD, create_user
from server import customer_config as config
from server import db, mqtt_client, security
from server.auth import CONTROL_COOKIE_NAME
from server.state_store import state


def _set_cookie(response, name):
    return next(h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}="))


class SecureCookieTests(unittest.TestCase):
    """Secure flag follows the browser's scheme unless UFAM_COOKIE_SECURE forces it."""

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
        self.env = patch.dict(os.environ, {
            "UFAM_JWT_SECRET": "proxy-test-secret",
            "UFAM_CONTROL_PASS": "control-pass-123",
            "UFAM_COOKIE_SECURE": "false",
            "TRUST_PROXY_HEADERS": "1",
        })
        self.env.start()
        create_user("op", "operator")

    def tearDown(self):
        self.env.stop()
        db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        security.clear_session_cache()
        self.temp.cleanup()

    def _login_and_unlock(self, headers):
        client = TestClient(self.main.app)
        login = client.post("/login", json={"username": "op", "password": PASSWORD}, headers=headers)
        self.assertEqual(login.status_code, 200, login.text)
        # Send the session explicitly: the test client will not replay a
        # Secure cookie over its plain-http base URL.
        token = _set_cookie(login, security.AUTH_COOKIE_NAME).split(";", 1)[0]
        client.cookies.clear()
        unlock = client.post("/unlock-control", json={"password": "control-pass-123"},
                             headers={**headers, "Cookie": token})
        self.assertEqual(unlock.status_code, 200, unlock.text)
        return login, unlock

    def test_https_via_proxy_sets_secure_cookies(self):
        login, unlock = self._login_and_unlock({"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", _set_cookie(login, security.AUTH_COOKIE_NAME))
        self.assertIn("Secure", _set_cookie(unlock, CONTROL_COOKIE_NAME))

    def test_plain_http_over_tailscale_keeps_cookies_usable(self):
        login, unlock = self._login_and_unlock({})
        self.assertNotIn("Secure", _set_cookie(login, security.AUTH_COOKIE_NAME))
        self.assertNotIn("Secure", _set_cookie(unlock, CONTROL_COOKIE_NAME))

    def test_forwarded_proto_ignored_without_trusted_proxy(self):
        with patch.dict(os.environ, {"TRUST_PROXY_HEADERS": "0"}):
            login, unlock = self._login_and_unlock({"X-Forwarded-Proto": "https"})
        self.assertNotIn("Secure", _set_cookie(unlock, CONTROL_COOKIE_NAME))

    def test_env_flag_still_forces_secure(self):
        with patch.dict(os.environ, {"UFAM_COOKIE_SECURE": "true"}):
            _, unlock = self._login_and_unlock({})
        self.assertIn("Secure", _set_cookie(unlock, CONTROL_COOKIE_NAME))


class SessionResetScopeTests(unittest.TestCase):
    def setUp(self):
        self.saved_snapshots = dict(state.slice_snapshots)
        state.slice_snapshots.clear()
        state.update_snapshot("machine_a", 1, {"layer": 1})
        state.update_snapshot("machine_b", 1, {"layer": 1})
        self.loop = patch.object(mqtt_client, "mqtt_event_loop", None)
        self.loop.start()
        registered = patch.object(mqtt_client, "device_status", return_value="active")
        registered.start()
        self.addCleanup(registered.stop)
        mqtt_client._device_checks.clear()

    def tearDown(self):
        self.loop.stop()
        state.slice_snapshots.clear()
        state.slice_snapshots.update(self.saved_snapshots)

    def _publish(self, topic):
        mqtt_client.on_message(None, None, SimpleNamespace(topic=topic, payload=b""))

    def test_device_scoped_reset_clears_only_that_machine(self):
        self._publish("ufameasy/machine_a/session/reset")
        self.assertEqual(state.get_all_snapshots("machine_a"), {})
        self.assertEqual(state.get_all_snapshots("machine_b"), {"1": {"layer": 1}})

    def test_legacy_unscoped_reset_still_clears_everything(self):
        self._publish("ufameasy/session/reset")
        self.assertEqual(state.get_all_snapshots("machine_a"), {})
        self.assertEqual(state.get_all_snapshots("machine_b"), {})


class TelemetryRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.saved = (db.DB_PATH, db.DATA_DIR)
        db.DB_PATH = Path(self.temp.name) / "params.db"
        db.DATA_DIR = Path(self.temp.name) / "data"
        db.init_db()
        with db.transaction() as conn:
            conn.execute("INSERT INTO sessions (session_id, device_id, started_at) VALUES ('s1', NULL, '2026-01-01')")
            for stamp in ("2026-01-05T10:00:00+00:00", "2026-06-13T23:59:59+00:00",
                          "2026-06-14T00:00:01+00:00", "2026-12-01T08:00:00+00:00"):
                conn.execute("INSERT INTO runtime_log (session_id, recorded_at) VALUES ('s1', ?)", (stamp,))
                conn.execute("INSERT INTO slice_data (session_id, slice_index, recorded_at) VALUES ('s1', 1, ?)", (stamp,))

    def tearDown(self):
        db.DB_PATH, db.DATA_DIR = self.saved
        self.temp.cleanup()

    def _count(self, table):
        with db.connection() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_purges_rows_older_than_retention_and_keeps_jobs(self):
        from datetime import datetime, timezone

        # 180 days before 2026-12-11 is 2026-06-14: earlier dates go, that day stays.
        removed = db.purge_old_telemetry(180, now=datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertEqual(removed, {"runtime_log": 2, "slice_data": 2})
        self.assertEqual(self._count("runtime_log"), 2)
        self.assertEqual(self._count("sessions"), 1)

    def test_zero_keeps_everything(self):
        self.assertEqual(db.purge_old_telemetry(0), {})
        self.assertEqual(self._count("runtime_log"), 4)

    def test_retention_days_from_environment(self):
        with patch.dict(os.environ, {"TELEMETRY_RETENTION_DAYS": "30"}):
            self.assertEqual(db.telemetry_retention_days(), 30)
        with patch.dict(os.environ, {"TELEMETRY_RETENTION_DAYS": ""}):
            self.assertEqual(db.telemetry_retention_days(), 180)
        with patch.dict(os.environ, {"TELEMETRY_RETENTION_DAYS": "abc"}):
            self.assertEqual(db.telemetry_retention_days(), 180)


if __name__ == "__main__":
    unittest.main()
