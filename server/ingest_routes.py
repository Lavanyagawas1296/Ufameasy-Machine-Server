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

from server import db, security

ingest_router = APIRouter()

_MAX_BATCH = 500
_RATE_LIMIT_PER_MIN = 60
_RATE_WINDOW_S = 60.0
_RATE_LOCK = Lock()
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


class IngestRequest(BaseModel):
    events: list[dict[str, Any]]


def _check_rate_limit(bucket_key: str) -> None:
    now = time.monotonic()
    cutoff = now - _RATE_WINDOW_S
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[bucket_key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= _RATE_LIMIT_PER_MIN:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        bucket.append(now)


def _legacy_key_allowed() -> bool:
    """The old fleet-wide key, kept for one release while machines move over."""
    return os.getenv("UFAM_ALLOW_LEGACY_INGEST_KEY", "").strip() == "1"


def _check_legacy_key(request: Request) -> None:
    expected = os.getenv("UFAM_INGEST_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Ingest not configured")
    provided = request.headers.get("X-API-Key", "")
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid credentials")


def _authenticate(request: Request) -> tuple[str | None, bool]:
    """Identify the machine behind this request.

    Returns ``(device_id, legacy)``. With a per-machine credential the device id
    comes from the stored credential, so a machine cannot send telemetry as
    another machine. The legacy fleet-wide key authenticates no particular
    machine, so it returns None and the request is only accepted while
    UFAM_ALLOW_LEGACY_INGEST_KEY=1.
    """
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        device_id, _, password = value.strip().partition(":")
        if not password:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        authenticated = security.authenticate_device(device_id, password)
        if authenticated is None:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return authenticated, False

    if not _legacy_key_allowed():
        raise HTTPException(
            status_code=401,
            detail="Machine credentials required: send Authorization: Bearer <device_id>:<password>",
        )
    _check_legacy_key(request)
    return None, True


@ingest_router.post("/api/ingest/events")
async def ingest_events(body: IngestRequest, request: Request) -> dict[str, Any]:
    """Ingest a batch of telemetry events into the server database."""
    # The password check (Argon2) and its database lookups run in a worker
    # thread: on the event loop they would stall every other request,
    # including live video, for each upload.
    device_id, legacy = await run_in_threadpool(_authenticate, request)
    # Rate limit per machine once we know which one it is; behind a reverse
    # proxy every machine shares one source address, so the IP alone would let
    # one busy machine starve the fleet.
    _check_rate_limit(device_id or (request.client.host if request.client else "unknown"))

    events = body.events
    if len(events) > _MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"Batch exceeds max {_MAX_BATCH} events")

    if legacy:
        # No machine identity: fall back to the header the old forwarder sends.
        device_id = request.headers.get("X-Device-Id", "").strip() or None
        # "Disable" on the admin page must hold for the shared key too.
        if device_id and await run_in_threadpool(db.device_status, device_id) == "suspended":
            raise HTTPException(status_code=401, detail="Machine is disabled")
    if device_id:
        await run_in_threadpool(db.mark_device_reported, device_id)
    accepted, last_id = await run_in_threadpool(db.insert_telemetry_events, events, device_id)
    duplicates = len(events) - accepted

    return {"accepted": accepted, "duplicates": duplicates, "last_id": last_id}
