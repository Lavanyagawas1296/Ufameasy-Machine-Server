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


if __name__ == "__main__":
    unittest.main()
