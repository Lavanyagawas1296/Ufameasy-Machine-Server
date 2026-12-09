"""Telemetry ingest endpoint for cloud mode."""

from __future__ import annotations

import hmac
import os
import time
from collections import defaultdict, deque
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from server import db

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
    """Ingest a batch of telemetry events into the server database."""
    _require_ingest_key(request)
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(client_ip)

    events = body.events
    if len(events) > _MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"Batch exceeds max {_MAX_BATCH} events")

    device_id = (request.headers.get("X-Device-Id", "").strip() or None)
    accepted, last_id = await run_in_threadpool(db.insert_telemetry_events, events, device_id)
    duplicates = len(events) - accepted

    return {"accepted": accepted, "duplicates": duplicates, "last_id": last_id}
