"""Job settings from the G-code header, shown in History."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from auth_helpers import PASSWORD, create_user
from server import customer_config as config
from server import db, mqtt_client, security
from server.gcode_header import parse_header_lines

HEADER = """% ====================================================================
%  UFAMeasy DED Job Configuration
% ====================================================================
%  G-Code Flavor: Unnati DED
% --------------------------------------------------------------------
% --- Geometry & Slicing ---
%  Spot Size (mm): 1.2
%  Layer Thickness (mm): 1.0
% --- Energy & Material ---
%  Laser Power (%): 50
%  Powder Feeder 1: 30% (ON)
% --- Other ---
%  --thin-wall-mode: false
%  CLC_SENSOR_IP: 127.0.0.1:5005
% ====================================================================
G90
%LAYER_START 1 (Z=0.000)
%  Not A Param: 1
""".splitlines()


class _Msg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = json.dumps(payload).encode()


class GcodeHeaderParserTests(unittest.TestCase):
    def test_sections_and_values(self):
        sections = parse_header_lines(HEADER)
        self.assertEqual([s["section"] for s in sections],
                         ["General", "Geometry & Slicing", "Energy & Material", "Other"])
        energy = {p["name"]: p["value"] for p in sections[2]["params"]}
        self.assertEqual(energy, {"Laser Power (%)": "50", "Powder Feeder 1": "30% (ON)"})
        other = {p["name"]: p["value"] for p in sections[3]["params"]}
        self.assertEqual(other["thin-wall-mode"], "false")
        self.assertEqual(other["CLC_SENSOR_IP"], "127.0.0.1:5005")

    def test_stops_at_first_gcode_line(self):
        names = [p["name"] for s in parse_header_lines(HEADER) for p in s["params"]]
        self.assertNotIn("Not A Param", names)

    def test_file_without_header(self):
        self.assertEqual(parse_header_lines(["G90", "G1 X1"]), [])


class SessionGcodeParamsTests(unittest.TestCase):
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
        self.patches = [patch.object(mqtt_client, "_broadcast"),
                        patch.dict(os.environ, {"UFAM_JWT_SECRET": "gcode-test-secret"})]
        for p in self.patches:
            p.start()
        create_user("boss", "super_admin")
        mqtt_client._device_checks.clear()
        db.register_device("ded_1", "ded_1")  # the server ignores unregistered machines

    def tearDown(self):
        for p in self.patches:
            p.stop()
        mqtt_client._active_sessions.clear()
        db.DB_PATH, db.DATA_DIR, config.CUSTOMER_DEVICE_ID = self.saved
        security.clear_session_cache()
        self.temp.cleanup()

    def _client(self):
        client = TestClient(self.main.app)
        self.assertEqual(client.post("/login", json={"username": "boss", "password": PASSWORD}).status_code, 200)
        return client

    def test_file_update_with_header_is_stored_and_served(self):
        mqtt_client.on_message(None, None, _Msg("ufameasy/ded_1/session/start",
                                                {"session_id": "s1", "file_name": "unknown", "total_layers": 0}))
        mqtt_client.on_message(None, None, _Msg("ufameasy/ded_1/file/update",
                                                {"file_name": "cube.gcode", "gcode_header": HEADER[:15]}))
        data = self._client().get("/sessions/s1/gcode-params").json()
        self.assertEqual(data["file_name"], "cube.gcode")
        self.assertEqual(data["sections"][1]["params"][0], {"name": "Spot Size (mm)", "value": "1.2"})

    def test_session_without_header_returns_empty_sections(self):
        db.create_session("s2", "ded_1", "old.gcode", 5)
        client = self._client()
        self.assertEqual(client.get("/sessions/s2/gcode-params").json()["sections"], [])
        self.assertEqual(client.get("/sessions/missing/gcode-params").status_code, 404)

    def test_new_session_marks_older_running_sessions_interrupted(self):
        db.create_session("old", "ded_1", "a.gcode", 1)
        db.create_session("other_machine", "ded_2", "b.gcode", 1)
        db.create_session("new", "ded_1", "c.gcode", 1)
        self.assertEqual(db.get_session_by_id("old")["status"], "interrupted")
        self.assertEqual(db.get_session_by_id("new")["status"], "running")
        self.assertEqual(db.get_session_by_id("other_machine")["status"], "running")

    def test_device_name_survives_machine_messages(self):
        db.register_device("ded_1", "ded_1")
        with db.transaction() as conn:
            conn.execute("UPDATE devices SET name = ? WHERE device_id = ?", ("DED Machine", "ded_1"))
        db.register_device("ded_1", "ded_1")  # what every MQTT state message does
        self.assertEqual({d["device_id"]: d["name"] for d in db.list_devices()}["ded_1"], "DED Machine")

    def test_overview_prefers_hours_reported_by_machine(self):
        from server import routes
        from server.state_store import state
        state.update_rmc_state("ded_1", {"job_state": "idle", "seq": 1, "machine_hours": 12.5})
        self.assertEqual(routes._machine_hours("ded_1"), 12.5)


if __name__ == "__main__":
    unittest.main()
