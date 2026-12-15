"""The server keeps the MQTT broker's machine logins up to date by itself."""

import base64
import hashlib
import os
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import PASSWORD, create_user
from server import broker_accounts
from server import customer_config as config
from server import db, security

REPO = Path(__file__).resolve().parents[1]


def mosquitto_check(line: str, password: str) -> bool:
    """Verify a password the way Mosquitto does for a "$7$" line."""
    _, hashed = line.split(":", 1)
    _, kind, iterations, salt, digest = hashed.split("$")
    salt = base64.b64decode(salt)
    assert kind == "7" and len(salt) == 12
    expected = base64.b64decode(digest)
    assert len(expected) == 64
    return hashlib.pbkdf2_hmac("sha512", password.encode(), salt, int(iterations), 64) == expected


class BrokerAccountTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.saved = (db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID)
        db.DB_PATH = Path(self.temp.name) / "params.db"
        db.DATA_DIR = Path(self.temp.name) / "data"
        config.CUSTOMER_DEVICE_ID = None
        db.init_db()
        security.clear_session_cache()
        self.file = Path(self.temp.name) / "machines.passwd"
        self.env = patch.dict(os.environ, {"UFAM_JWT_SECRET": "broker-test-secret",
                                           "UFAM_BROKER_ACCOUNTS_FILE": str(self.file)})
        self.env.start()
        create_user("boss", "super_admin")
        create_user("acme_view", "customer_viewer", device="acme_machine", company="Acme")
        from server import main
        self.client = TestClient(main.app)
        self.assertEqual(self.client.post("/login", json={"username": "boss", "password": PASSWORD}).status_code, 200)
        self.company = {c["name"]: c["company_id"] for c in db.list_companies()}["Acme"]

    def tearDown(self):
        self.env.stop()
        db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        security.clear_session_cache()
        self.temp.cleanup()

    def accounts(self) -> dict[str, str]:
        text = self.file.read_text() if self.file.exists() else ""
        return {line.split(":", 1)[0]: line for line in text.splitlines()}

    def add(self, device_id: str) -> str:
        response = self.client.post("/api/admin/devices", json={"device_id": device_id, "company_id": self.company})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["password"]

    def test_a_new_machine_can_log_in_straight_away(self):
        password = self.add("line_7")
        line = self.accounts()["line_7"]
        self.assertRegex(line, broker_accounts.LINE_RE)
        self.assertTrue(mosquitto_check(line, password))
        self.assertFalse(mosquitto_check(line, password + "x"))
        # The broker hash never leaves the server.
        listed = self.client.get("/api/admin/devices/line_7/credentials").json()
        self.assertNotIn("broker_hash", str(listed))

    def test_rotation_replaces_the_password(self):
        old = self.add("line_7")
        new = self.client.post("/api/admin/devices/line_7/credentials/rotate").json()["password"]
        line = self.accounts()["line_7"]
        self.assertTrue(mosquitto_check(line, new))
        self.assertFalse(mosquitto_check(line, old))

    def test_disable_removes_the_login_and_enable_brings_it_back(self):
        password = self.add("line_7")
        self.add("line_8")
        self.client.patch("/api/admin/devices/line_7", json={"enabled": False})
        self.assertEqual(set(self.accounts()), {"line_8"})
        self.client.patch("/api/admin/devices/line_7", json={"enabled": True})
        self.assertTrue(mosquitto_check(self.accounts()["line_7"], password))

    def test_no_file_is_written_when_not_configured(self):
        with patch.dict(os.environ, {"UFAM_BROKER_ACCOUNTS_FILE": ""}):
            self.add("line_7")
        self.assertFalse(self.file.exists())
        # The next sync (start-up, hourly) catches up.
        self.assertTrue(broker_accounts.sync())
        self.assertIn("line_7", self.accounts())
        self.assertFalse(broker_accounts.sync())


@unittest.skipUnless(shutil.which("sh") and shutil.which("grep") and shutil.which("sed"), "needs a POSIX shell")
class StartScriptMergeTests(unittest.TestCase):
    """deploy/mosquitto/start.sh: merging the broker's own accounts with the machine ones."""

    def merge(self, base: str | None, machines: str | None) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            script = (REPO / "deploy/mosquitto/start.sh").read_text()
            lines = script.splitlines()
            pattern = next(line for line in lines if line.startswith("LINE="))
            start = lines.index("build() {")
            end = lines.index("}", start)
            body = "\n".join([pattern, *lines[start:end + 1]]).replace("chown mosquitto:mosquitto", "true")
            if base is not None:
                (tmp / "base").write_text(base, newline="\n")
            if machines is not None:
                (tmp / "machines").write_text(machines, newline="\n")
            (tmp / "run.sh").write_text(
                f'BASE="$1/base"; MACHINES="$1/machines"; MERGED="$1/merged"\n{body}\nbuild\n', newline="\n")
            subprocess.run(["sh", (tmp / "run.sh").as_posix(), tmp.as_posix()], check=True)
            return (tmp / "merged").read_text()

    def test_merge(self):
        good = "line_7:" + broker_accounts.mosquitto_hash("pw")
        base = "server:$7$101$SERVER\nline_7:$7$101$OLD"   # hand-made, no final newline
        self.assertEqual(self.merge(base, None), base + "\n")
        self.assertEqual(self.merge(base, ""), base + "\n")
        merged = self.merge(base, f"{good}\nnot a line\nevil:$7$x\n")
        self.assertEqual(merged, f"server:$7$101$SERVER\n{good}\n")


if __name__ == "__main__":
    unittest.main()
