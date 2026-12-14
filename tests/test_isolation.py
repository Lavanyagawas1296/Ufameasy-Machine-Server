"""Company and machine isolation: nobody may see or change another's data."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import PASSWORD, create_user
from server import customer_config as config
from server import customer_stats, db, gcode_ingest, mqtt_client, security
from server.state_store import state

ORIGIN = {"origin": "http://testserver"}


class IsolationCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.saved = (db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR, config.CUSTOMER_DEVICE_ID)
        db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR = root / "params.db", root / "data", root / "rmc_files"
        config.CUSTOMER_DEVICE_ID = None
        db.init_db()
        self._clear()
        from server import main

        self.main = main
        main._unlock_failures.clear()
        self.env = patch.dict(os.environ, {"UFAM_JWT_SECRET": "isolation-test-secret",
                                           "CONTROL_PASSWORD": "control-pass"})
        self.env.start()
        create_user("boss", "super_admin")
        create_user("pgp_admin", "customer_admin", device="pgp_1", company="PGP Glass")
        create_user("pgp_view", "customer_viewer", device="pgp_1", company="PGP Glass")
        create_user("acme_admin", "customer_admin", device="acme_1", company="Acme")
        create_user("acme_view", "customer_viewer", device="acme_1", company="Acme")
        self.companies = {c["name"]: c["company_id"] for c in db.list_companies()}

    def _clear(self):
        security.clear_session_cache()
        mqtt_client._active_sessions.clear()
        mqtt_client._device_checks.clear()
        mqtt_client._refused_logged.clear()
        mqtt_client._last_runtime_persisted.clear()
        for device in ("pgp_1", "acme_1", "stranger"):
            state.rmc_states.pop(device, None)
            state.parameters.pop(device, None)

    def tearDown(self):
        self.env.stop()
        self._clear()
        db.DB_PATH, db.DATA_DIR, db.RMC_FILES_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        self.temp.cleanup()

    def client(self, username):
        client = TestClient(self.main.app)
        response = client.post("/login", json={"username": username, "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    def mqtt(self, topic, payload):
        mqtt_client._handle_message(SimpleNamespace(topic=topic, payload=json.dumps(payload).encode()))


class SharedDeviceTests(IsolationCase):
    def test_a_shared_machine_is_visible_to_both_companies_and_can_be_unshared(self):
        db.share_device("pgp_1", self.companies["Acme"])
        db.share_device("pgp_1", self.companies["Acme"])  # repeating it is harmless
        ids = lambda user: [d["device_id"] for d in self.client(user).get("/devices").json()]
        self.assertEqual(ids("acme_view"), ["acme_1", "pgp_1"])
        self.assertEqual(ids("pgp_view"), ["pgp_1"])  # sharing works one way only
        self.assertEqual({d["device_id"] for d in db.list_company_devices(self.companies["Acme"])},
                         {"acme_1", "pgp_1"})
        owner = next(d for d in db.list_devices() if d["device_id"] == "pgp_1")
        self.assertEqual(owner["company_id"], self.companies["PGP Glass"])

        self.assertTrue(db.unshare_device("pgp_1", self.companies["Acme"]))
        self.assertEqual(ids("acme_view"), ["acme_1"])

    def test_share_command(self):
        from server import manage

        self.assertEqual(manage.main(["share-device", "--device", "pgp_1", "--company", "acme"]), 0)
        self.assertEqual(db.company_device_ids(self.companies["Acme"]), ["acme_1", "pgp_1"])
        self.assertEqual(manage.main(["share-device", "--device", "nope", "--company", "acme"]), 1)
        self.assertEqual(manage.main(["share-device", "--device", "pgp_1", "--company", "nope"]), 1)
        self.assertEqual(manage.main(["unshare-device", "--device", "pgp_1", "--company", "acme"]), 0)
        self.assertEqual(db.company_device_ids(self.companies["Acme"]), ["acme_1"])


class JobFileTests(IsolationCase):
    def _add(self, file_id, sha, company, uploader):
        db.RMC_FILES_DIR.mkdir(parents=True, exist_ok=True)
        (db.RMC_FILES_DIR / f"stored-{file_id}").write_bytes(b"G1 X1")
        db.create_rmc_server_file(file_id, "part.nc", 5, sha, uploader, "2026-12-14T00:00:00+00:00",
                                  f"stored-{file_id}", company_id=self.companies.get(company))

    def test_a_company_sees_and_deletes_only_its_own_files(self):
        self._add("f-pgp", "a" * 64, "PGP Glass", "pgp_admin")
        self._add("f-acme", "a" * 64, "Acme", "acme_admin")  # same content, both allowed
        self._add("f-staff", "a" * 64, None, "boss")
        listed = lambda user: {f["file_id"] for f in self.client(user).get("/api/rmc/files").json()}
        self.assertEqual(listed("acme_admin"), {"f-acme"})
        self.assertEqual(listed("pgp_admin"), {"f-pgp"})
        self.assertEqual(listed("boss"), {"f-pgp", "f-acme", "f-staff"})

        acme = self.client("acme_admin")
        self.assertEqual(acme.delete("/api/rmc/files/f-pgp").status_code, 404)
        self.assertEqual(acme.delete("/api/rmc/files/f-staff").status_code, 404)
        self.assertIsNotNone(db.get_rmc_server_file("f-pgp"))
        self.assertEqual(acme.delete("/api/rmc/files/f-acme").status_code, 200)

    def test_the_same_file_twice_in_one_company_is_a_duplicate(self):
        self._add("f-1", "b" * 64, "Acme", "acme_admin")
        with self.assertRaises(db.IntegrityError):
            self._add("f-2", "b" * 64, "Acme", "acme_admin")

    def test_another_companys_file_cannot_be_loaded_on_a_machine(self):
        self._add("f-pgp", "a" * 64, "PGP Glass", "pgp_admin")
        acme = self.client("acme_admin")
        with patch("server.routes.require_control", return_value={}), \
             patch("server.routes.rmc_service.issue_command") as issue:
            response = acme.post(
                "/api/devices/acme_1/commands",
                json={"action": "load", "params": {"source": "server", "file_id": "f-pgp"}},
                headers={"X-Client-Id": "c", "X-Operator-Name": "probe"})
        self.assertEqual(response.status_code, 404)
        issue.assert_not_called()

    def test_gcode_is_found_only_for_the_machine_that_used_it(self):
        source = Path(self.temp.name) / "job.nc"
        source.write_text("G1 X1")
        gcode_ingest.ingest_gcode_file(source, "part.nc", device_id="pgp_1")

        def find(device):
            with customer_stats.device_scope(device):
                return customer_stats._available_gcode_file("part.nc")

        self.assertIsNotNone(find("pgp_1"))
        self.assertIsNone(find("acme_1"))
        # Same content later used by the other machine: now it has it too.
        gcode_ingest.ingest_gcode_file(source, "part.nc", device_id="acme_1")
        self.assertIsNotNone(find("acme_1"))
        self.assertIsNotNone(find("pgp_1"))

    def test_uploaded_file_is_found_by_name_only_within_the_company(self):
        self._add("f-pgp", "a" * 64, "PGP Glass", "pgp_admin")
        with customer_stats.device_scope("pgp_1"):
            self.assertIsNotNone(customer_stats._available_gcode_file("part.nc"))
        with customer_stats.device_scope("acme_1"):
            self.assertIsNone(customer_stats._available_gcode_file("part.nc"))


class MqttIsolationTests(IsolationCase):
    def test_unregistered_and_disabled_machines_are_ignored(self):
        self.mqtt("ufameasy/stranger/session/start", {"session_id": "s-x", "file_name": "x.nc"})
        self.mqtt("ufameasy/stranger/rmc/state", {"job_state": "idle", "seq": 1})
        self.assertFalse(db.device_exists("stranger"))
        self.assertNotIn("stranger", state.rmc_states)

        db.set_device_status("pgp_1", "suspended")
        self.mqtt("ufameasy/pgp_1/session/start", {"session_id": "s-1", "file_name": "x.nc"})
        self.assertIsNone(db.session_device_id("s-1"))

        db.set_device_status("pgp_1", "active")
        mqtt_client._device_checks.clear()
        self.mqtt("ufameasy/pgp_1/session/start", {"session_id": "s-1", "file_name": "x.nc"})
        self.assertEqual(db.session_device_id("s-1"), "pgp_1")

    def test_first_message_marks_the_machine_active(self):
        self.assertNotEqual(db.device_status("pgp_1"), "active")
        self.mqtt("ufameasy/pgp_1/rmc/state", {"job_state": "idle", "seq": 1})
        row = next(d for d in db.list_devices() if d["device_id"] == "pgp_1")
        self.assertEqual(row["status"], "active")
        self.assertTrue(row["last_seen"])

    def test_a_machine_cannot_touch_another_machines_job(self):
        self.mqtt("ufameasy/pgp_1/session/start", {"session_id": "s-1", "file_name": "x.nc"})
        self.mqtt("ufameasy/acme_1/session/end", {"session_id": "s-1", "status": "aborted"})
        self.assertEqual(db.get_session_by_id("s-1")["status"], "running")
        self.mqtt("ufameasy/acme_1/runtime", {"session_id": "s-1", "current_layer": 99})
        self.mqtt("ufameasy/acme_1/machine/config", {"session_id": "s-1", "current_layer": 99})
        self.assertFalse(db.get_session_replay_rows("s-1")[1])
        self.mqtt("ufameasy/acme_1/session/start", {"session_id": "s-1", "file_name": "y.nc"})
        self.assertNotIn("acme_1", mqtt_client.active_sessions_snapshot())
        self.assertEqual(db.get_session_by_id("s-1")["file_name"], "x.nc")
        # The owner still can.
        self.mqtt("ufameasy/pgp_1/runtime", {"session_id": "s-1", "current_layer": 3})
        self.assertEqual(len(db.get_session_replay_rows("s-1")[1]), 1)
        self.mqtt("ufameasy/pgp_1/session/end", {"session_id": "s-1", "status": "completed"})
        self.assertEqual(db.get_session_by_id("s-1")["status"], "completed")


class LiveUpdateTests(IsolationCase):
    def test_a_customer_gets_full_live_data_for_its_own_machines_only(self):
        for device in ("pgp_1", "acme_1"):
            state.update_rmc_state(device, {"job_state": "idle", "seq": 1})
        acme = self.client("acme_view")
        with acme.websocket_connect("/ws?view=machine", headers=ORIGIN) as ws:
            init = ws.receive_json()
            self.assertEqual(init["type"], "init")
            self.assertEqual(set(init["rmc_states"]), {"acme_1"})
            self.assertNotIn("pgp_1", json.dumps(init))

            async def broadcasts():
                for message in ({"type": "position_update", "device_id": "pgp_1", "data": {}},
                                {"type": "session_reset"},
                                {"type": "position_update", "device_id": "acme_1", "data": {"xma": [1]}}):
                    await self.main.manager.broadcast(message)

            ws.portal.call(broadcasts)
            self.assertEqual(ws.receive_json(),
                             {"type": "position_update", "device_id": "acme_1", "data": {"xma": [1]}})

    def test_the_report_page_keeps_its_summary_feed(self):
        with self.client("pgp_view").websocket_connect("/ws", headers=ORIGIN) as ws:
            message = ws.receive_json()
        self.assertEqual(message["type"], "customer_telemetry_update")
        self.assertEqual(message["device_id"], "pgp_1")

    def test_server_wide_events_are_for_staff(self):
        self.assertEqual(self.client("pgp_admin").get("/events").status_code, 403)
        self.assertEqual(self.client("boss").get("/events").status_code, 200)


class CameraPlaybackTests(IsolationCase):
    def test_customers_get_the_relayed_stream_and_only_for_their_machine(self):
        with patch("server.routes.media_health", return_value={"online": True}):
            acme = self.client("acme_view")
            own = acme.get("/api/media/devices/acme_1/playback")
            self.assertEqual(own.status_code, 200)
            self.assertEqual(own.json()["transport"], "hls")
            self.assertEqual(own.json()["webrtc_url"], "/api/media/devices/acme_1/hls/")
            self.assertEqual(acme.get("/api/media/devices/pgp_1/playback").status_code, 404)
            self.assertEqual(acme.get("/api/media/devices/pgp_1/hls/index.m3u8").status_code, 404)
            staff = self.client("boss").get("/api/media/devices/pgp_1/playback").json()
            self.assertIn(":8889/machines/pgp_1/main", staff["webrtc_url"])


if __name__ == "__main__":
    unittest.main()
