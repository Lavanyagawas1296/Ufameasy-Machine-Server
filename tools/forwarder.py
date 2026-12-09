#!/usr/bin/env python3
"""Telemetry event forwarder from local SQLite DB to cloud ingest API."""

import argparse
import json
import logging
import os
import random
import signal
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import requests

DEFAULT_SOURCE_DB = "~/.ufameasy/telemetry/ufameasy_sys.u5d"
DEFAULT_STATE_FILE = "forwarder_state.json"
BATCH_SIZE = 500
IDLE_SLEEP_SEC = 5.0
MIN_BACKOFF_SEC = 5.0
MAX_BACKOFF_SEC = 300.0
REQUEST_TIMEOUT_SEC = 30.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("forwarder")

_running = True


def _handle_signal(signum: int, _frame: Any) -> None:
    global _running
    logger.info("Received signal %s, shutting down...", signum)
    _running = False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Forward telemetry events to cloud API.")
    parser.add_argument(
        "--source-db",
        default=os.environ.get("SOURCE_DB", DEFAULT_SOURCE_DB),
        help=f"Path to source SQLite DB (default: {DEFAULT_SOURCE_DB})",
    )
    parser.add_argument(
        "--cloud-url",
        default=os.environ.get("CLOUD_URL", ""),
        help="Base URL of the cloud ingest service",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("API_KEY", ""),
        help="API key for X-API-Key header",
    )
    parser.add_argument(
        "--device-id",
        default=os.environ.get("DEVICE_ID", os.environ.get("UFAMEASY_DEVICE_ID", "")),
        help="Machine device id sent as X-Device-Id (tags telemetry per machine)",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("STATE_FILE", DEFAULT_STATE_FILE),
        help=f"Path to state JSON file (default: {DEFAULT_STATE_FILE})",
    )
    return parser.parse_args()


def load_last_id(state_file: Path) -> int:
    if not state_file.exists():
        return 0
    try:
        with state_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return int(data.get("last_id", 0))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read state file %s (%s); starting from 0", state_file, exc)
        return 0


def save_last_id(state_file: Path, last_id: int) -> None:
    state_dir = state_file.parent
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=str(state_dir),
            prefix=".forwarder_state_",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            tmp_path = tmp.name
            json.dump({"last_id": last_id}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, state_file)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def fetch_batch(db_path: Path, last_id: int) -> tuple[list[dict[str, Any]], int]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, event_id, timestamp, category, severity, source, session_id, event_type, payload
            FROM telemetry_events
            WHERE id > ?
            ORDER BY id
            LIMIT ?
            """,
            (last_id, BATCH_SIZE),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    if not rows:
        return [], last_id

    events: list[dict[str, Any]] = []
    for row in rows:
        payload_val = row[8]
        if isinstance(payload_val, str):
            try:
                payload_val = json.loads(payload_val)
            except json.JSONDecodeError:
                pass
        events.append(
            {
                "event_id": row[1],
                "timestamp": row[2],
                "category": row[3],
                "severity": row[4],
                "source": row[5],
                "session_id": row[6],
                "event_type": row[7],
                "payload": payload_val,
            }
        )
    new_last_id = int(rows[-1][0])
    return events, new_last_id


def sleep_with_backoff(backoff: float) -> float:
    jittered = min(MAX_BACKOFF_SEC, backoff) * random.uniform(0.5, 1.5)
    delay = min(MAX_BACKOFF_SEC, max(MIN_BACKOFF_SEC, jittered))
    logger.info("Backing off for %.2fs", delay)
    time.sleep(delay)
    return min(MAX_BACKOFF_SEC, backoff * 2.0)


def main() -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    args = parse_args()
    cloud_url = args.cloud_url.rstrip("/")
    api_key = args.api_key
    if not cloud_url or not api_key:
        logger.error("CLOUD_URL and API_KEY must be provided via env or CLI args.")
        return 1

    db_path = Path(os.path.expanduser(args.source_db))
    state_file = Path(os.path.expanduser(args.state_file))
    ingest_url = f"{cloud_url}/api/ingest/events"
    headers = {"X-API-Key": api_key}
    if args.device_id.strip():
        headers["X-Device-Id"] = args.device_id.strip()

    last_id = load_last_id(state_file)
    logger.info("Starting forwarder (db=%s, state=%s, last_id=%d)", db_path, state_file, last_id)

    backoff = MIN_BACKOFF_SEC
    session = requests.Session()

    while _running:
        try:
            events, new_last_id = fetch_batch(db_path, last_id)
            if not events:
                backoff = MIN_BACKOFF_SEC
                time.sleep(IDLE_SLEEP_SEC)
                continue

            resp = session.post(
                ingest_url,
                json={"events": events},
                headers=headers,
                timeout=REQUEST_TIMEOUT_SEC,
            )
            if resp.status_code != 200:
                logger.warning("Ingest returned HTTP %d: %s", resp.status_code, resp.text[:200])
                backoff = sleep_with_backoff(backoff)
                continue

            body = resp.json() if resp.content else {}
            accepted = body.get("accepted", len(events))
            duplicates = body.get("duplicates", 0)
            logger.info(
                "Forwarded batch_size=%d accepted=%s duplicates=%s",
                len(events),
                accepted,
                duplicates,
            )

            save_last_id(state_file, new_last_id)
            last_id = new_last_id
            backoff = MIN_BACKOFF_SEC

            if len(events) < BATCH_SIZE:
                time.sleep(IDLE_SLEEP_SEC)
        except Exception as exc:
            logger.error("Forwarder loop error: %s", exc)
            backoff = sleep_with_backoff(backoff)

    logger.info("Forwarder stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
