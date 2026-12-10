import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import customer_config as config
from server import customer_stats, db
from auth_helpers import AUTH_COOKIE_NAME, create_access_token
from server.customer_routes import reset_rate_limits, router
from server.state_store import state


class CustomerApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.telemetry_path = Path(self.temp_dir.name) / "telemetry.u5d"
        self.params_path = Path(self.temp_dir.name) / "params.db"
        self._create_telemetry_db()

        self.original_telemetry_path = config.TELEMETRY_DB_PATH
        self.original_device_id = config.CUSTOMER_DEVICE_ID
        self.original_telemetry_tz = config.TELEMETRY_TZ
        self.original_db_path = db.DB_PATH
        self.original_data_dir = db.DATA_DIR
        self.original_env = {
            name: os.environ.get(name)
            for name in ("UFAM_JWT_SECRET", "RMC_AUTH_ENABLED", "RMC_AUTH_TOKENS_JSON")
        }
        with state.lock:
            self.saved_parameters = copy.deepcopy(state.parameters)
            self.saved_rmc_states = copy.deepcopy(state.rmc_states)
            self.saved_machine_statuses = copy.deepcopy(state.machine_statuses)
            state.parameters.clear()
            state.rmc_states.clear()
            state.machine_statuses.clear()

        config.TELEMETRY_DB_PATH = self.telemetry_path
        config.CUSTOMER_DEVICE_ID = "customer-test-device"
        config.TELEMETRY_TZ = "Asia/Kolkata"
        db.DB_PATH = self.params_path
        db.DATA_DIR = Path(self.temp_dir.name) / "data"
        db.init_db()
        os.environ["UFAM_JWT_SECRET"] = "customer-test-secret"
        viewer_token = "viewer-token"
        viewer_digest = hashlib.sha256(viewer_token.encode("utf-8")).hexdigest()
        os.environ["RMC_AUTH_ENABLED"] = "true"
        os.environ["RMC_AUTH_TOKENS_JSON"] = json.dumps(
            {viewer_digest: {"user": "viewer", "role": "viewer"}}
        )
        customer_stats.clear_overview_cache()
        reset_rate_limits()
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)
        self.auth_headers = {"Authorization": f"Bearer {viewer_token}"}
        self.client.cookies.set(AUTH_COOKIE_NAME, create_access_token(
            "customer-viewer", role="customer_viewer", device="customer-test-device"))

    def tearDown(self):
        config.TELEMETRY_DB_PATH = self.original_telemetry_path
        config.CUSTOMER_DEVICE_ID = self.original_device_id
        config.TELEMETRY_TZ = self.original_telemetry_tz
        db.DB_PATH = self.original_db_path
        db.DATA_DIR = self.original_data_dir
        for name, value in self.original_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        with state.lock:
            state.parameters.clear()
            state.parameters.update(self.saved_parameters)
            state.rmc_states.clear()
            state.rmc_states.update(self.saved_rmc_states)
            state.machine_statuses.clear()
            state.machine_statuses.update(self.saved_machine_statuses)
        customer_stats.clear_overview_cache()
        reset_rate_limits()
        self.temp_dir.cleanup()

    def _create_telemetry_db(self):
        conn = sqlite3.connect(self.telemetry_path)
        try:
            conn.execute(
                """
                CREATE TABLE telemetry_events (
                    id INTEGER PRIMARY KEY,
                    event_id TEXT,
                    timestamp TEXT,
                    category TEXT,
                    severity TEXT,
                    source TEXT,
                    session_id TEXT,
                    event_type TEXT,
                    payload TEXT
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_naive_telemetry_and_print_job_timestamps_use_telemetry_timezone(self):
        expected = datetime(2026, 11, 5, 10, 20, 55, 297000, tzinfo=timezone.utc)
        self.assertEqual(
            customer_stats.parse_telemetry_timestamp("05/11/2026 03:50:55.297 PM"), expected
        )
        self._add_event(
            80, expected, "PrintJobEvent", {"status": "started"}, session_id="tz",
            raw_timestamp="05/11/2026 03:50:55.297 PM",
        )
        self.assertEqual(customer_stats._print_events()[0][0], expected)

    def test_server_session_timestamps_remain_utc(self):
        value = "2026-11-05T10:20:59.041979+00:00"
        self.assertEqual(
            customer_stats.parse_server_timestamp(value),
            datetime(2026, 11, 5, 10, 20, 59, 41979, tzinfo=timezone.utc),
        )
        self.assertEqual(
            customer_stats.parse_server_timestamp("2026-11-05T10:20:59"),
            datetime(2026, 11, 5, 10, 20, 59, tzinfo=timezone.utc),
        )

    def test_download_link_has_real_href_and_download_attribute(self):
        html = (Path(__file__).parents[1] / "customer_ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="downloadLogs" href="api/customer/logs/download" download="logs.csv"', html)

    def _add_event(self, event_id, when, event_type, payload, *, severity="INFO", session_id=None, raw_timestamp=None):
        timestamp = raw_timestamp or when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        full_payload = {
            "event_type": event_type,
            "timestamp": timestamp,
            "severity": severity,
            "session_id": session_id,
            **payload,
        }
        conn = sqlite3.connect(self.telemetry_path)
        try:
            conn.execute(
                """INSERT INTO telemetry_events
                (id, event_id, timestamp, category, severity, source, session_id, event_type, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event_id,
                    f"event-{event_id}",
                    timestamp,
                    "machine",
                    severity,
                    "test",
                    session_id,
                    event_type,
                    json.dumps(full_payload),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _job(self, event_id, when, session_id, status, file_name="job.gcode"):
        self._add_event(
            event_id,
            when,
            "PrintJobEvent",
            {"status": status, "gcode_file": file_name},
            severity="WARNING" if status == "stopped" else "INFO",
            session_id=session_id,
        )

    def _session(self, session_id, device_id, file_name, started_at):
        conn = sqlite3.connect(self.params_path)
        try:
            conn.execute(
                """INSERT INTO sessions
                (session_id, device_id, file_name, total_layers, status, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    device_id,
                    file_name,
                    0,
                    "complete",
                    started_at.astimezone(timezone.utc).isoformat(),
                    started_at.astimezone(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _gcode_file(self, file_name, content, *, last_seen=None):
        encoded = content.encode("utf-8")
        sha256 = hashlib.sha256(encoded).hexdigest()
        gcode_dir = db.DATA_DIR / "gcode"
        gcode_dir.mkdir(parents=True, exist_ok=True)
        (gcode_dir / f"{sha256}.nc").write_bytes(encoded)
        seen = (last_seen or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        conn = sqlite3.connect(self.params_path)
        try:
            conn.execute(
                """INSERT INTO gcode_files
                (sha256, file_name, size, first_seen, last_seen, device_id)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (sha256, file_name, len(encoded), seen, seen, "customer-test-device"),
            )
            conn.commit()
        finally:
            conn.close()
        return sha256

    def test_pairing_handles_aborts_unmatched_resume_and_window_boundary(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        self._job(1, now - timedelta(hours=3), "aborted", "started", "old.gcode")
        self._job(2, now - timedelta(hours=2, minutes=55), "aborted", "started", "new.gcode")
        self._job(3, now - timedelta(hours=2, minutes=50), "aborted", "completed", "new.gcode")
        self._job(4, now - timedelta(hours=2), "resumed", "started", "resume.gcode")
        self._job(5, now - timedelta(hours=1, minutes=50), "resumed", "paused", "resume.gcode")
        self._job(6, now - timedelta(hours=1, minutes=40), "resumed", "resumed", "resume.gcode")
        self._job(7, now - timedelta(hours=1, minutes=30), "resumed", "stopped", "resume.gcode")
        self._job(8, now - timedelta(minutes=20), "missing", "completed", "missing.gcode")
        self._job(9, now - timedelta(hours=26), "boundary", "started", "boundary.gcode")
        self._job(10, now - timedelta(hours=24), "boundary", "completed", "boundary.gcode")
        self._job(11, now - timedelta(hours=25), "outside", "started", "outside.gcode")
        self._job(12, now - timedelta(hours=24, seconds=1), "outside", "completed", "outside.gcode")

        summary = customer_stats.job_summary("24h", now=now)

        self.assertEqual(summary["count"], 3)
        self.assertEqual(summary["completed"], 2)
        self.assertEqual(summary["stopped"], 1)
        self.assertNotIn("by_file", summary)

    def test_company_device_is_used_and_other_devices_are_hidden(self):
        self._add_event(
            1, datetime.now(timezone.utc), "StateChangedEvent",
            {"parameter_key": "current_file", "new_value": "reported.gcode"},
        )
        hidden = self.client.get(
            "/api/customer/overview?device_id=other-device", headers=self.auth_headers
        )
        self.assertEqual(hidden.status_code, 404)
        response = self.client.get("/api/customer/overview", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["loaded_file"], "reported.gcode")
        self.assertEqual(data["device_id"], "customer-test-device")
        self.assertEqual(data["machine_hours_scope"], "server")
        self.assertNotIn("by_file", data["jobs"])

    def test_company_without_machines_returns_503(self):
        self.client.cookies.set(AUTH_COOKIE_NAME, create_access_token(
            "lonely-viewer", role="customer_viewer", company="Company Without Machines"))
        response = self.client.get("/api/customer/overview", headers=self.auth_headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "customer_device_not_configured"})

    def test_machine_status_uses_reported_execution_state(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        self._add_event(
            1, now - timedelta(minutes=1), "StateChangedEvent",
            {"parameter_key": "execution_state", "new_value": "idle"},
        )
        self._add_event(
            2, now, "StateChangedEvent",
            {"parameter_key": "execution_state", "new_value": "paused"},
        )

        status = customer_stats.device_status("test", now=now)

        self.assertEqual(status["state"], "paused")
        self.assertEqual(status["last_seen"], "2026-11-06T12:00:00Z")

    def test_overview_uses_fresh_mqtt_status(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        state.update_machine_status("customer-test-device", status="running", progress=42.5, observed_at=now)

        overview = customer_stats.overview("customer-test-device", "7d", now=now)

        self.assertEqual(overview["status"], {"state": "running", "last_seen": "2026-11-06T12:00:00Z"})
        self.assertEqual(overview["progress"], 42.5)
        self.assertEqual(overview["status_source"], "mqtt")

    def test_overview_uses_db_when_mqtt_status_is_stale(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        self._add_event(1, now - timedelta(minutes=1), "StateChangedEvent", {"parameter_key": "execution_state", "new_value": "idle"})
        state.update_machine_status("customer-test-device", status="running", progress=42.5, observed_at=now - timedelta(seconds=31))

        overview = customer_stats.overview("customer-test-device", "7d", now=now)

        self.assertEqual(overview["status"]["state"], "idle")
        self.assertIsNone(overview["progress"])
        self.assertEqual(overview["status_source"], "db_fallback")

    def test_overview_uses_db_on_boot_before_mqtt(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        self._add_event(1, now, "StateChangedEvent", {"parameter_key": "execution_state", "new_value": "paused"})

        overview = customer_stats.overview("customer-test-device", "7d", now=now)

        self.assertEqual(overview["status"]["state"], "paused")
        self.assertEqual(overview["status_source"], "db_fallback")

    def test_disconnect_event_overrides_stale_idle_state(self):
        now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
        self._add_event(
            1, now - timedelta(seconds=1), "StateChangedEvent",
            {"parameter_key": "execution_state", "new_value": "idle"},
        )
        self._add_event(2, now, "machine_disconnect", {})

        status = customer_stats.device_status("test", now=now)

        self.assertEqual(status["state"], "disconnected")
        self.assertEqual(status["last_seen"], "2026-11-06T12:00:00Z")

    def test_machine_status_is_unknown_without_ufameasy_state(self):
        self.assertEqual(customer_stats.device_status("customer-test-device")["state"], "unknown")

    def test_loaded_file_uses_reported_current_file(self):
        now = datetime.now(timezone.utc)
        self._add_event(
            1, now, "StateChangedEvent",
            {"parameter_key": "current_file", "new_value": "Test_10oct.gcode"},
        )

        self.assertEqual(customer_stats.loaded_file("customer-test-device"), "Test_10oct.gcode")

    def test_invalid_parameters_are_rejected(self):
        for path in (
            "/api/customer/overview?window=bad",
            "/api/customer/logs?severity=bad",
            "/api/customer/logs?limit=101",
            "/api/customer/logs?cursor=not-a-cursor",
            "/api/customer/logs?from=not-a-date",
        ):
            response = self.client.get(path, headers=self.auth_headers)
            self.assertEqual(response.status_code, 400, path)
            self.assertEqual(response.json(), {"detail": "invalid_request"})

    def test_viewer_is_allowed_and_unauthenticated_request_is_denied(self):
        self._job(1, datetime.now(timezone.utc) - timedelta(minutes=1), "one", "started")
        self._job(2, datetime.now(timezone.utc), "one", "completed")

        response = self.client.get("/api/customer/overview", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("jobs", response.json())

        unauthenticated = TestClient(FastAPI())
        unauthenticated.app.include_router(router)
        denied = unauthenticated.get("/api/customer/overview")
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied.json(), {"detail": "authentication_required"})

    def test_operator_routes_are_not_exposed_below_customer_prefix(self):
        response = self.client.get(
            "/api/customer/devices/customer-test-device/commands", headers=self.auth_headers
        )
        self.assertEqual(response.status_code, 404)

    def test_cursor_pagination_returns_safe_log_records(self):
        now = datetime.now(timezone.utc)
        for event_id, status in enumerate(("started", "completed", "started"), start=1):
            self._job(event_id, now - timedelta(minutes=event_id), f"s{event_id}", status, "/secret/path.gcode")

        first = self.client.get("/api/customer/logs?limit=2", headers=self.auth_headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.json()), 2)
        self.assertTrue(first.headers.get("X-Next-Cursor"))
        self.assertEqual(set(first.json()[0]), {"time", "severity", "message"})
        self.assertNotIn("/secret", first.text)

        second = self.client.get(
            f"/api/customer/logs?limit=2&cursor={first.headers['X-Next-Cursor']}",
            headers=self.auth_headers,
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.json()), 1)

    def test_log_messages_redact_paths_ips_and_tracebacks(self):
        self._add_event(
            1,
            datetime.now(timezone.utc),
            "PipelineErrorEvent",
            {"error_message": r"Failed C:\\secrets\\job.gcode at 10.20.30.40 Traceback hidden"},
            severity="ERROR",
        )
        response = self.client.get("/api/customer/logs?severity=ERROR", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        message = response.json()[0]["message"]
        self.assertNotIn("C:\\secrets", message)
        self.assertNotIn("10.20.30.40", message)
        self.assertNotIn("Traceback", message)
        self.assertLessEqual(len(message), 200)

    def test_all_ufameasy_log_rows_are_exposed(self):
        now = datetime.now(timezone.utc)
        self._add_event(1, now - timedelta(minutes=4), "MachineConnectionEvent", {"state": "connected"})
        self._add_event(2, now - timedelta(minutes=3), "MachineConnectionEvent", {"state": "connecting"})
        self._add_event(3, now - timedelta(minutes=2), "SystemStateEvent", {"state": "No Action"})
        self._add_event(4, now - timedelta(minutes=1), "PrintJobEvent", {"status": "paused"})
        self._add_event(5, now, "PrintJobEvent", {"status": "resumed"})

        logs = self.client.get("/api/customer/logs", headers=self.auth_headers)
        self.assertEqual(logs.status_code, 200)
        messages = [item["message"] for item in logs.json()]
        self.assertEqual(messages, [
            "Print job resumed",
            "Print job paused",
            "SystemStateEvent: No Action",
            "Machine connecting",
            "Machine connected",
        ])

        download = self.client.get("/api/customer/logs/download", headers=self.auth_headers)
        self.assertEqual(download.status_code, 200)
        self.assertIn("Print job paused", download.text)
        self.assertIn("Machine connected", download.text)
        self.assertIn("Machine connecting", download.text)
        self.assertIn("No Action", download.text)
        self.assertIn("Print job resumed", download.text)

    def test_history_includes_machine_stopped_job_without_server_session(self):
        now = datetime.now(timezone.utc)
        self._job(1, now - timedelta(minutes=1), "machine-job", "started", "aborted.gcode")
        self._job(2, now, "machine-job", "stopped", "aborted.gcode")

        response = self.client.get("/api/customer/history?window=24h", headers=self.auth_headers)

        self.assertEqual(response.status_code, 200)
        history = response.json()
        self.assertEqual(history["total_runs"], 1)
        self.assertEqual(history["files"][0]["display_name"], "aborted.gcode")

    def test_history_uses_reported_names_and_sorts_newest_first(self):
        now = datetime.now(timezone.utc)
        self._add_event(
            1, now - timedelta(minutes=6), "StateChangedEvent",
            {"parameter_key": "current_file", "new_value": "first.gcode"}, session_id="Untitled",
        )
        self._job(2, now - timedelta(minutes=5), "Untitled", "started", "ufameasy_gcode_old.gcd")
        self._job(3, now - timedelta(minutes=4), "Untitled", "stopped", "ufameasy_gcode_old.gcd")
        self._add_event(
            4, now - timedelta(minutes=3), "StateChangedEvent",
            {"parameter_key": "current_file", "new_value": "latest.gcode"}, session_id="Untitled",
        )
        self._job(5, now - timedelta(minutes=2), "Untitled", "started", "ufameasy_gcode_new.gcd")
        self._job(6, now - timedelta(minutes=1), "Untitled", "stopped", "ufameasy_gcode_new.gcd")

        history = self.client.get("/api/customer/history?window=24h", headers=self.auth_headers).json()

        self.assertEqual([item["display_name"] for item in history["files"]], ["latest.gcode", "first.gcode"])

    def test_unchanged_overview_returns_304_for_its_etag(self):
        now = datetime.now(timezone.utc)
        self._job(1, now - timedelta(minutes=2), "one", "started")
        self._job(2, now - timedelta(minutes=1), "one", "completed")

        first = self.client.get("/api/customer/overview", headers=self.auth_headers)
        self.assertEqual(first.status_code, 200)
        etag = first.headers["ETag"]
        second = self.client.get(
            "/api/customer/overview",
            headers={**self.auth_headers, "If-None-Match": etag},
        )
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.headers["ETag"], etag)

    def test_history_groups_basename_and_excludes_auto_and_other_devices(self):
        now = datetime.now(timezone.utc)
        self._session("one", "customer-test-device", r"C:\\jobs\\Part.GCODE", now - timedelta(hours=2))
        self._session("two", "customer-test-device", "part.gcode", now - timedelta(hours=1))
        self._session("unknown", "customer-test-device", "unknown", now - timedelta(minutes=50))
        self._session("empty", "customer-test-device", "", now - timedelta(minutes=40))
        self._session("auto-42", "customer-test-device", "auto.gcode", now - timedelta(minutes=30))
        self._session("other", "other-device", "other.gcode", now - timedelta(minutes=20))
        self._gcode_file("PART.GCODE", "G1 X1\n")

        response = self.client.get(
            "/api/customer/history?window=24h", headers=self.auth_headers
        )

        self.assertEqual(response.status_code, 200)
        history = response.json()
        self.assertEqual(history["window"], "24h")
        self.assertEqual(history["total_runs"], 4)
        self.assertEqual(history["unnamed_runs"], 2)
        self.assertEqual(len(history["files"]), 2)
        grouped = {item["display_name"].casefold(): item for item in history["files"]}
        self.assertEqual(grouped["part.gcode"]["runs"], 2)
        self.assertTrue(grouped["part.gcode"]["available"])
        self.assertFalse(grouped["no file name"]["available"])

    def test_file_view_and_download_use_registry_name_only(self):
        self._gcode_file("sample.gcode", "G1 X1\nG1 X2\nG1 X3\n")

        view = self.client.get(
            "/api/customer/files/view?name=sample.gcode&lines=2", headers=self.auth_headers
        )
        self.assertEqual(view.status_code, 200)
        self.assertEqual(view.json()["file_name"], "sample.gcode")
        self.assertEqual(view.json()["lines"], ["G1 X1", "G1 X2"])
        self.assertEqual(view.json()["total_lines"], 3)
        self.assertTrue(view.json()["truncated"])

        download = self.client.get(
            "/api/customer/files/download?name=sample.gcode", headers=self.auth_headers
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, b"G1 X1\nG1 X2\nG1 X3\n")
        self.assertIn("attachment", download.headers["content-disposition"])

    def test_file_path_traversal_and_missing_files_are_rejected(self):
        for name in ("../sample.gcode", r"C:\\sample.gcode", "/tmp/sample.gcode", "%2E%2E%2Fsample.gcode"):
            response = self.client.get(
                f"/api/customer/files/view?name={name}", headers=self.auth_headers
            )
            self.assertEqual(response.status_code, 400, name)
        for route in ("view", "download"):
            response = self.client.get(
                f"/api/customer/files/{route}?name=missing.gcode", headers=self.auth_headers
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"detail": "file_not_available"})

    def test_logs_download_is_redacted_csv_and_is_capped(self):
        now = datetime.now(timezone.utc)
        self._add_event(
            1,
            now,
            "PipelineErrorEvent",
            {"error_message": r"Failed C:\\secrets\\job.gcode at 10.20.30.40 Traceback hidden"},
            severity="ERROR",
        )
        response = self.client.get(
            "/api/customer/logs/download?severity=ERROR", headers=self.auth_headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertTrue(response.text.startswith("time_ist,severity,message\r\n"))
        self.assertNotIn("C:\\secrets", response.text)
        self.assertNotIn("10.20.30.40", response.text)
        self.assertNotIn("Traceback", response.text)

        records = [{"time": "2026-11-10T15:32:11.938000Z", "severity": "INFO", "message": "ok"}] * 50_001
        with patch("server.customer_routes.customer_stats.customer_logs", return_value=(records, None)):
            capped = self.client.get("/api/customer/logs/download", headers=self.auth_headers)
        self.assertEqual(len(capped.text.splitlines()), 50_001)
        self.assertIn("10 Nov 2026, 21:02:11 IST", capped.text)

    def test_customer_ws_init_and_broadcasts_exclude_internal_devices(self):
        import sys
        import types
        from server import mqtt_client

        if "dotenv" not in sys.modules:
            try:
                import dotenv  # noqa: F401
            except ModuleNotFoundError:
                stub = types.ModuleType("dotenv")
                stub.load_dotenv = lambda *a, **kw: False
                sys.modules["dotenv"] = stub

        from server import main

        internal_devices = ("machine_rohan", "ded_machine", "nidhi", "device_001", "sanjay")
        saved_sessions = dict(mqtt_client._active_sessions)
        with state.lock:
            saved_rmc_files = copy.deepcopy(state.rmc_files)
            for dev in internal_devices:
                mqtt_client._active_sessions[dev] = f"sess-{dev}"
                state.parameters[dev] = {"current_file": f"{dev}.gcode"}
                state.rmc_states[dev] = {"job_state": "printing"}
                state.rmc_files[dev] = [f"{dev}.gcode"]

        try:
            with patch.object(main, "_record_net_event"):
                ws_client = TestClient(main.app)
                ws_client.cookies.set(AUTH_COOKIE_NAME, create_access_token(
                    "customer-viewer", role="customer_viewer", device="customer-test-device"))
                with ws_client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
                    init_raw = ws.receive_text()
                    init_msg = json.loads(init_raw)
                    self.assertEqual(set(init_msg.keys()), {"type", "device_id", "status", "loaded_file", "last_seen"})
                    self.assertEqual(init_msg["type"], "customer_telemetry_update")
                    self.assertEqual(init_msg["device_id"], "customer-test-device")
                    for forbidden in (*internal_devices, "rmc_states", "rmc_files", "active_sessions", "sessions_data", "live_runtime"):
                        self.assertNotIn(forbidden, init_raw)

                    async def _exercise_broadcasts():
                        await main.manager.broadcast({"type": "rmc_state", "device_id": "machine_rohan", "data": {"job_state": "printing"}})
                        await main.manager.broadcast({"type": "session_start", "device_id": "customer-test-device", "session_id": "s1"})
                        await main.manager.broadcast({"type": "customer_telemetry_update", "device_id": "nidhi"})
                        await main.manager.broadcast({"type": "customer_telemetry_update", "device_id": "customer-test-device"})

                    ws.portal.call(_exercise_broadcasts)
                    bcast_raw = ws.receive_text()
                    bcast_msg = json.loads(bcast_raw)
                    self.assertEqual(set(bcast_msg.keys()), {"type", "device_id", "status", "loaded_file", "last_seen"})
                    self.assertEqual(bcast_msg["type"], "customer_telemetry_update")
                    self.assertEqual(bcast_msg["device_id"], "customer-test-device")
                    for dev in internal_devices:
                        self.assertNotIn(dev, bcast_raw)

                    # Immediate Paused -> Running state change pushes /ws payload with new status and no other device.
                    state.update_machine_status("customer-test-device", status="paused", source="rmc")
                    cached_paused = customer_stats.overview("customer-test-device", "7d")
                    self.assertEqual(cached_paused["status"]["state"], "paused")

                    state.update_machine_status("customer-test-device", status="running", source="rmc")
                    state.update_parameter("customer-test-device", "current_file", "part_run.gcode")

                    async def _push_state_change():
                        await main.manager.broadcast({"type": "rmc_state", "device_id": "customer-test-device", "data": {"job_state": "running"}})

                    ws.portal.call(_push_state_change)
                    state_raw = ws.receive_text()
                    state_msg = json.loads(state_raw)
                    self.assertEqual(state_msg["type"], "customer_telemetry_update")
                    self.assertEqual(state_msg["device_id"], "customer-test-device")
                    self.assertEqual(state_msg["status"], "running")
                    self.assertEqual(state_msg["loaded_file"], "part_run.gcode")
                    self.assertIsNotNone(state_msg["last_seen"])
                    for dev in internal_devices:
                        self.assertNotIn(dev, state_raw)

                    # Cached overview must also overlay Paused -> Running immediately.
                    overlaid = customer_stats.overview("customer-test-device", "7d")
                    self.assertEqual(overlaid["status"]["state"], "running")
                    self.assertEqual(overlaid["loaded_file"], "part_run.gcode")

            with patch.object(main, "_record_net_event"):
                op_client = TestClient(main.app)
                op_client.cookies.set(AUTH_COOKIE_NAME, create_access_token("operator-viewer", role="operator"))
                with op_client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
                    op_init = json.loads(ws.receive_text())
                    self.assertEqual(op_init["type"], "init")
                    self.assertIn("machine_rohan", op_init["rmc_states"])
        finally:
            import gc
            mqtt_client._active_sessions.clear()
            mqtt_client._active_sessions.update(saved_sessions)
            with state.lock:
                state.rmc_files.clear()
                state.rmc_files.update(saved_rmc_files)
            gc.collect()

    def test_single_flight_parallel_identical_requests_compute_once(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        calls = 0
        calls_lock = threading.Lock()
        barrier = threading.Barrier(5)

        def slow_history(device_id, window):
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.05)
            return {"device_id": device_id, "window": window, "files": [], "total_runs": 1}

        def hit_history(_idx):
            barrier.wait(timeout=5)
            return self.client.get("/api/customer/history?window=7d", headers=self.auth_headers)

        with patch("server.customer_routes.customer_stats.customer_history", side_effect=slow_history):
            with ThreadPoolExecutor(max_workers=5) as pool:
                responses = list(pool.map(hit_history, range(5)))

        self.assertEqual(calls, 1)
        for resp in responses:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["total_runs"], 1)

        # Errors must not be cached.
        customer_stats.clear_overview_cache()
        with patch(
            "server.customer_routes.customer_stats.customer_history",
            side_effect=[customer_stats.CustomerDataError("down"), {"ok": True}],
        ):
            self.assertEqual(self.client.get("/api/customer/history?window=7d", headers=self.auth_headers).status_code, 503)
            ok_resp = self.client.get("/api/customer/history?window=7d", headers=self.auth_headers)
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json(), {"ok": True})

    def test_new_telemetry_event_invalidates_shared_cache(self):
        now = datetime.now(timezone.utc)
        self._add_event(1, now, "AlarmEvent", {"message": "first"})
        first = self.client.get("/api/customer/logs", headers=self.auth_headers)
        second = self.client.get("/api/customer/logs", headers=self.auth_headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.json()), 1)
        self.assertEqual(second.json(), first.json())

        # Appending a new telemetry row advances latest_telemetry_event_id() and invalidates cache.
        self._add_event(2, now, "AlarmEvent", {"message": "second"})
        third = self.client.get("/api/customer/logs", headers=self.auth_headers)
        self.assertEqual(third.status_code, 200)
        self.assertEqual(len(third.json()), 2)

        # Returning a copy: mutating cached_query result must not mutate _CACHE.
        res1 = customer_stats.cached_query("customer-test-device", "overview", ("7d",), lambda: {"nested": [1]})
        res1["nested"].append(99)
        res2 = customer_stats.cached_query("customer-test-device", "overview", ("7d",), lambda: {"nested": [2]})
        self.assertEqual(res2, {"nested": [1]})

    def test_different_periods_and_params_get_separate_cache_entries(self):
        self._add_event(1, datetime.now(timezone.utc), "AlarmEvent", {"message": "evt"}, severity="ERROR")
        self.assertEqual(self.client.get("/api/customer/overview?window=24h", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/overview?window=7d", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/history?window=24h", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/history?window=30d", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/report?from=2026-11-01&to=2026-11-02", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/report?from=2026-11-03&to=2026-11-04", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/logs?severity=ERROR&limit=10", headers=self.auth_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/customer/logs?severity=WARNING&limit=20", headers=self.auth_headers).status_code, 200)

        keys = set(customer_stats._CACHE.keys())
        self.assertIn(("customer-test-device", "overview", ("24h",)), keys)
        self.assertIn(("customer-test-device", "overview", ("7d",)), keys)
        self.assertIn(("customer-test-device", "history", ("24h",)), keys)
        self.assertIn(("customer-test-device", "history", ("30d",)), keys)
        self.assertIn(("customer-test-device", "report", ("2026-11-01", "2026-11-02")), keys)
        self.assertIn(("customer-test-device", "report", ("2026-11-03", "2026-11-04")), keys)
        self.assertIn(("customer-test-device", "logs", ("ERROR", None, None, None, 10)), keys)
        self.assertIn(("customer-test-device", "logs", ("WARNING", None, None, None, 20)), keys)


if __name__ == "__main__":
    unittest.main()
