"""Tests for POST /api/ingest/events."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

if importlib.util.find_spec("dotenv") is None:
    sys.modules.setdefault("dotenv", SimpleNamespace(load_dotenv=lambda *args, **kwargs: False))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import customer_config as config
from server import ingest_routes, main

app = FastAPI()
app.include_router(ingest_routes.ingest_router)


class TestIngestEvents(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.saved_db_path = config.TELEMETRY_DB_PATH
        self.saved_key = os.environ.get("UFAM_INGEST_KEY")
        config.TELEMETRY_DB_PATH = Path(self._tmpdir.name) / "telemetry.u5d"
        os.environ["UFAM_INGEST_KEY"] = "test-ingest-secret"
        # These cover the legacy fleet-wide key, which the server now accepts
        # only when it is explicitly switched on. Per-machine credentials are
        # covered by DeviceCredentialTests in tests/test_rbac.py.
        self.saved_legacy = os.environ.get("UFAM_ALLOW_LEGACY_INGEST_KEY")
        os.environ["UFAM_ALLOW_LEGACY_INGEST_KEY"] = "1"
        ingest_routes._RATE_BUCKETS.clear()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        config.TELEMETRY_DB_PATH = self.saved_db_path
        if self.saved_key is None:
            os.environ.pop("UFAM_INGEST_KEY", None)
        else:
            os.environ["UFAM_INGEST_KEY"] = self.saved_key
        if self.saved_legacy is None:
            os.environ.pop("UFAM_ALLOW_LEGACY_INGEST_KEY", None)
        else:
            os.environ["UFAM_ALLOW_LEGACY_INGEST_KEY"] = self.saved_legacy
        self._tmpdir.cleanup()

    def _sample_event(self, idx: int) -> dict:
        return {
            "event_id": f"evt-{idx}",
            "timestamp": "2026-12-02T10:00:00Z",
            "category": "system",
            "severity": "INFO",
            "source": "workbench",
            "session_id": "sess-1",
            "event_type": "PrintJobEvent",
            "payload": {"status": "started", "idx": idx},
        }

    def test_valid_batch_and_duplicates_ignored(self) -> None:
        events = [self._sample_event(1), self._sample_event(2)]
        resp = self.client.post(
            "/api/ingest/events",
            json={"events": events},
            headers={"X-API-Key": "test-ingest-secret"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"accepted": 2, "duplicates": 0, "last_id": 2})

        # Re-sending same events + 1 new event
        resp2 = self.client.post(
            "/api/ingest/events",
            json={"events": events + [self._sample_event(3)]},
            headers={"X-API-Key": "test-ingest-secret"},
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json(), {"accepted": 1, "duplicates": 2, "last_id": 3})

    def test_wrong_key_returns_401_and_unset_returns_503(self) -> None:
        resp = self.client.post(
            "/api/ingest/events",
            json={"events": [self._sample_event(1)]},
            headers={"X-API-Key": "wrong-key"},
        )
        self.assertEqual(resp.status_code, 401)

        os.environ.pop("UFAM_INGEST_KEY", None)
        resp_unset = self.client.post(
            "/api/ingest/events",
            json={"events": [self._sample_event(1)]},
            headers={"X-API-Key": "test-ingest-secret"},
        )
        self.assertEqual(resp_unset.status_code, 503)

    def test_the_shared_key_is_off_by_default(self) -> None:
        """Without the opt-in, the fleet-wide key no longer authenticates."""
        os.environ.pop("UFAM_ALLOW_LEGACY_INGEST_KEY", None)
        resp = self.client.post(
            "/api/ingest/events",
            json={"events": [self._sample_event(1)]},
            headers={"X-API-Key": "test-ingest-secret"},
        )
        self.assertEqual(resp.status_code, 401)
        self.assertIn("Bearer", resp.json()["detail"])

    def test_over_500_events_returns_413(self) -> None:
        events = [self._sample_event(i) for i in range(501)]
        resp = self.client.post(
            "/api/ingest/events",
            json={"events": events},
            headers={"X-API-Key": "test-ingest-secret"},
        )
        self.assertEqual(resp.status_code, 413)

    def test_real_app_allows_ingest_and_protects_overview(self) -> None:
        try:
            real_client = TestClient(main.app)
            ingest_resp = real_client.post(
                "/api/ingest/events",
                json={"events": [self._sample_event(99)]},
                headers={"X-API-Key": "test-ingest-secret"},
            )
            self.assertEqual(ingest_resp.status_code, 200)
            self.assertEqual(ingest_resp.json()["accepted"], 1)

            overview_resp = real_client.get("/api/customer/overview")
            self.assertEqual(overview_resp.status_code, 401)
        finally:
            pass
