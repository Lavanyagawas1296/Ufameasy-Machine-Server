"""The machine's service switches on the dashboard: the last SettingChangedEvent it sent."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import customer_config, db, mqtt_client
from server.routes import _machine_services

T1, T2 = "2026-12-27T10:00:00+00:00", "2026-12-27T11:00:00+00:00"


def services(cloud, mqtt, remote, at, camera=True):
    return {"cloud_sync": cloud, "mqtt": mqtt, "remote_control": remote, "camera": camera, "changed_at": at}


class MachineServicesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (patch.object(customer_config, "TELEMETRY_DB_PATH", Path(tmp.name) / "telemetry.u5d"),
                        patch.object(customer_config, "CUSTOMER_DEVICE_ID", "m1")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def by_event(self, value):
        payload = {"message": "Cloud sync switched off", "services": value}
        self.count = getattr(self, "count", 0) + 1
        db.insert_telemetry_events([{"event_id": f"e{self.count}", "event_type": "SettingChangedEvent",
                                     "payload": json.dumps(payload)}], "m1")

    def test_unknown_for_a_machine_that_never_reported(self):
        self.assertIsNone(_machine_services("m1"))

    def test_the_last_message_counts(self):
        self.by_event(services(True, False, False, T1))
        self.assertEqual(_machine_services("m1"), services(True, False, False, T1))
        self.by_event(services(False, False, False, T2))
        self.assertEqual(_machine_services("m1"), services(False, False, False, T2))

    def test_a_wrong_machine_clock_does_not_hide_the_last_message(self):
        self.by_event(services(True, True, True, T2))
        self.by_event(services(False, True, True, T1))      # the clock was set back in between
        self.assertFalse(_machine_services("m1")["cloud_sync"])

    def test_malformed_values_are_ignored(self):
        self.by_event({"cloud_sync": "<b>yes</b>", "mqtt": True, "remote_control": True})
        self.assertIsNone(_machine_services("m1"))

    def test_a_machine_without_a_camera(self):
        self.by_event(services(True, True, True, T1, camera=False))
        self.assertIs(_machine_services("m1")["camera"], False)

    def test_an_older_version_does_not_report_the_camera(self):
        for value in ({}, {"camera": "no"}):
            self.by_event({"cloud_sync": True, "mqtt": False, "remote_control": False, **value})
            self.assertIsNone(_machine_services("m1")["camera"])
            self.assertFalse(_machine_services("m1")["mqtt"])

    def test_another_machine_does_not_get_these_events(self):
        self.by_event(services(False, False, False, T2))
        self.assertIsNone(_machine_services("m2"))


if __name__ == "__main__":
    unittest.main()
