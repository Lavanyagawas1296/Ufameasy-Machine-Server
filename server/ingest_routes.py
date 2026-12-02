"""Telemetry ingest endpoint for cloud mode."""

from __future__ import annotations

import hmac
import json
import os
import sqlite3
import time
from collections import defaultdict, deque
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from server import customer_config as config
from server.db import ensure_telemetry_db

ingest_router = APIRouter()

_MAX_BATCH = 500
_RATE_LIMIT_PER_MIN = 60
_RATE_WINDOW_S = 60.0
_RATE_LOCK = Lock()
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


class IngestRequest(BaseModel):
    events: list[dict[str, Any]]


def _check_rate_limit(client_ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _RATE_WINDOW_S
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[client_ip]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= _RATE_LIMIT_PER_MIN:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        bucket.append(now)


def _require_ingest_key(request: Request) -> None:
    expected = os.getenv("UFAM_INGEST_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Ingest not configured")
    provided = request.headers.get("X-API-Key", "")
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid API key")


@ingest_router.post("/api/ingest/events")
async def ingest_events(body: IngestRequest, request: Request) -> dict[str, Any]:
    """Ingest a batch of telemetry events into the server-side SQLite DB."""
    _require_ingest_key(request)
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(client_ip)

    events = body.events
    if len(events) > _MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"Batch exceeds max {_MAX_BATCH} events")

    db_path = config.TELEMETRY_DB_PATH
    ensure_telemetry_db(db_path)

    rows = []
    for ev in events:
        payload = ev.get("payload")
        if isinstance(payload, (dict, list)):
            payload_str = json.dumps(payload)
        elif payload is None:
            payload_str = "{}"
        else:
            payload_str = str(payload)
        rows.append((
            ev.get("event_id"),
            ev.get("timestamp"),
            ev.get("category"),
            ev.get("severity"),
            ev.get("source"),
            ev.get("session_id"),
            ev.get("event_type"),
            payload_str,
        ))

    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        before_changes = conn.total_changes
        with conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO telemetry_events (
                    event_id, timestamp, category, severity, source, session_id, event_type, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        accepted = conn.total_changes - before_changes
        duplicates = len(rows) - accepted
        last_row = conn.execute("SELECT MAX(id) FROM telemetry_events").fetchone()
        last_id = int(last_row[0]) if last_row and last_row[0] is not None else None
    finally:
        conn.close()

    return {"accepted": accepted, "duplicates": duplicates, "last_id": last_id}
