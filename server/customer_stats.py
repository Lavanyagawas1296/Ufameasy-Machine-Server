"""Read-only aggregation helpers for the customer API."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from typing import Any, Callable, TypeVar

from server import customer_config as config
from server import db
from server.routes import _machine_hours
from server.state_store import state


class CustomerDataError(Exception):
    """Raised when the customer API's read-only telemetry source is unavailable."""


T = TypeVar("T")


class _InflightSlot:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = Event()
        self.result: Any = None
        self.error: BaseException | None = None


_CACHE: dict[tuple[Any, ...], tuple[float, int | None, Any]] = {}
_INFLIGHT: dict[tuple[Any, ...], _InflightSlot] = {}
_CACHE_LOCK = Lock()
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$", re.IGNORECASE)
_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{12}_", re.IGNORECASE)
_UNNAMED_HISTORY_RE = re.compile(r"^unnamed\d*$", re.IGNORECASE)
_CONTROLLER_GCODE_RE = re.compile(r"^ufameasy_gcode_[\w-]+\.gcd$", re.IGNORECASE)


def clear_overview_cache() -> None:
    """Clear cached customer query data; used by tests and safe operational reloads."""
    with _CACHE_LOCK:
        _CACHE.clear()


def cached_query(
    device_id: str,
    route: str,
    params: tuple[Any, ...],
    compute: Callable[[], T],
) -> T:
    """Return a deep copy of a cached payload, or compute once under single-flight.

    An entry is valid only while ``latest_telemetry_event_id()`` is unchanged and
    its age is strictly below ``config.POLL_CACHE_TTL_S``.  Errors are never cached.
    """
    key = (device_id, route, params)
    latest_id = latest_telemetry_event_id()
    now_mono = time.monotonic()
    slot_to_wait: _InflightSlot | None = None
    owner_slot: _InflightSlot | None = None

    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            cached_at, cached_event_id, payload = cached
            if (
                cached_event_id == latest_id
                and (now_mono - cached_at) < config.POLL_CACHE_TTL_S
            ):
                return copy.deepcopy(payload)
        existing = _INFLIGHT.get(key)
        if existing is not None:
            slot_to_wait = existing
        else:
            owner_slot = _InflightSlot()
            _INFLIGHT[key] = owner_slot

    if slot_to_wait is not None:
        slot_to_wait.event.wait()
        if slot_to_wait.error is not None:
            raise slot_to_wait.error
        return copy.deepcopy(slot_to_wait.result)

    assert owner_slot is not None
    try:
        result = compute()
        stored = copy.deepcopy(result)
        cached_at = time.monotonic()
        with _CACHE_LOCK:
            _CACHE[key] = (cached_at, latest_id, stored)
            owner_slot.result = stored
        return copy.deepcopy(stored)
    except BaseException as exc:
        owner_slot.error = exc
        raise
    finally:
        with _CACHE_LOCK:
            if _INFLIGHT.get(key) is owner_slot:
                _INFLIGHT.pop(key, None)
        owner_slot.event.set()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _telemetry_timezone():
    """Return the workbench timestamp zone without requiring system tzdata for IST."""
    if config.TELEMETRY_TZ == "Asia/Kolkata":
        return timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(config.TELEMETRY_TZ)
    except Exception as exc:
        raise CustomerDataError("telemetry timezone unavailable") from exc


def parse_telemetry_timestamp(value: object) -> datetime | None:
    """Parse workbench-local telemetry timestamps into UTC.

    Legacy telemetry has no offset and is written in ``TELEMETRY_TZ``.  ISO
    values carrying an offset (including ``Z``) retain that authoritative zone.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    for fmt in ("%d/%m/%Y %I:%M:%S.%f %p", "%d/%m/%Y %I:%M:%S %p"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=_telemetry_timezone()).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        return _as_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except ValueError:
        return None


def parse_server_timestamp(value: object) -> datetime | None:
    """Parse server-stamped ISO values; a legacy naive value is UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _as_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def file_basename(value: object) -> str:
    """Return only a display-safe basename for either slash convention."""
    if not isinstance(value, str):
        return "unknown"
    name = value.strip().replace("\\", "/").rsplit("/", 1)[-1]
    return name or "unknown"


def _telemetry_path() -> Path:
    return Path(config.TELEMETRY_DB_PATH)


def _open_telemetry():
    """Telemetry store: PostgreSQL table, or the read-only SQLite file."""
    try:
        return db.get_telemetry_conn(readonly=True)
    except (OSError, *db.DBError) as exc:
        raise CustomerDataError("telemetry unavailable") from exc


_DEVICE_SCOPE: ContextVar[str | None] = ContextVar("customer_device_scope", default=None)


@contextmanager
def device_scope(device_id: str | None):
    """Limit telemetry reads in this context to one machine (PostgreSQL).

    The SQLite fallback holds a single machine's telemetry file, so it is
    not filtered.
    """
    token = _DEVICE_SCOPE.set(device_id)
    try:
        yield
    finally:
        _DEVICE_SCOPE.reset(token)


def _scoped_sql(sql: str, params: tuple[object, ...]) -> tuple[str, tuple[object, ...]]:
    device_id = _DEVICE_SCOPE.get()
    if not device_id or not db.using_postgres():
        return sql, params
    # Every telemetry query reads FROM telemetry_events before any placeholder,
    # so the device filter's parameter goes first.
    scoped = sql.replace(
        "FROM telemetry_events",
        "FROM (SELECT * FROM telemetry_events WHERE device_id = ?) AS telemetry_events",
        1,
    )
    return scoped, (device_id, *params)


def _read_rows(sql: str, params: tuple[object, ...] = ()) -> list[Any]:
    sql, params = _scoped_sql(sql, params)
    conn = _open_telemetry()
    try:
        return conn.execute(sql, params).fetchall()
    except db.DBError as exc:
        raise CustomerDataError("telemetry unavailable") from exc
    finally:
        conn.close()


def latest_telemetry_event_id() -> int | None:
    """Return the newest UFAMeasy telemetry row for live notifications."""
    row = _read_rows("SELECT MAX(id) AS event_id FROM telemetry_events")[0]
    value = row["event_id"]
    return int(value) if value is not None else None


def _print_events() -> list[tuple[datetime, int, str, dict[str, Any]]]:
    rows = _read_rows(
        "SELECT id, timestamp, session_id, payload FROM telemetry_events WHERE event_type = ?",
        ("PrintJobEvent",),
    )
    events: list[tuple[datetime, int, str, dict[str, Any]]] = []
    for row in rows:
        timestamp = parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        session_id = payload.get("session_id") or row["session_id"] or "__unknown__"
        events.append((timestamp, int(row["id"]), str(session_id), payload))
    return sorted(events, key=lambda item: (item[0], item[1]))


def _state_change_values(parameter_key: str) -> list[tuple[datetime, int, object]]:
    """Read a UFAMeasy machine-state field directly from telemetry."""
    rows = _read_rows(
        "SELECT id, timestamp, payload FROM telemetry_events WHERE event_type = ?",
        ("StateChangedEvent",),
    )
    values: list[tuple[datetime, int, object]] = []
    for row in rows:
        timestamp = parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("parameter_key") == parameter_key:
            values.append((timestamp, int(row["id"]), payload.get("new_value")))
    return sorted(values, key=lambda item: (item[0], item[1]))


def _connection_state_values() -> list[tuple[datetime, int, str]]:
    """Read machine-authoritative connection changes from UFAMeasy telemetry."""
    rows = _read_rows(
        """SELECT id, timestamp, event_type, payload FROM telemetry_events
           WHERE event_type IN (?, ?, ?)""",
        ("MachineConnectionEvent", "machine_connect", "machine_disconnect"),
    )
    values: list[tuple[datetime, int, str]] = []
    for row in rows:
        timestamp = parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None:
            continue
        event_type = str(row["event_type"])
        if event_type == "machine_disconnect":
            values.append((timestamp, int(row["id"]), "disconnected"))
            continue
        if event_type == "machine_connect":
            values.append((timestamp, int(row["id"]), "connected"))
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        state_name = str(
            payload.get("state") or payload.get("status") or payload.get("connection_state") or ""
        ).strip().lower()
        if state_name:
            values.append((timestamp, int(row["id"]), state_name))
    return sorted(values, key=lambda item: (item[0], item[1]))


# -- time without machine data --------------------------------------------------
# While cloud sync is switched off at the machine, UFAMeasy does not queue its
# events, so what happened in that time never arrives, also not later.
_MIN_DATA_GAP_S = 60
_MAX_LISTED_GAPS = 2

DataGap = tuple[datetime, "datetime | None"]      # (switched off, switched on or None)


def data_gaps() -> list[DataGap]:
    """When cloud sync was switched off, from the machine's SettingChangedEvents."""
    rows = _read_rows(
        "SELECT id, timestamp, payload FROM telemetry_events WHERE event_type = ? ORDER BY id",
        ("SettingChangedEvent",),
    )
    gaps: list[DataGap] = []
    off_since: datetime | None = None
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        services = payload.get("services") if isinstance(payload, dict) else None
        cloud_sync = services.get("cloud_sync") if isinstance(services, dict) else None
        if not isinstance(cloud_sync, bool):
            continue
        changed = parse_server_timestamp(services.get("changed_at")) or parse_telemetry_timestamp(row["timestamp"])
        if changed is None:
            continue
        if not cloud_sync:
            off_since = off_since or changed
        elif off_since is not None:
            if (changed - off_since).total_seconds() >= _MIN_DATA_GAP_S:
                gaps.append((off_since, changed))
            off_since = None
    if off_since is not None:
        gaps.append((off_since, None))
    return gaps


def last_data_at() -> datetime | None:
    """When the machine last sent data (a changed setting is not machine data)."""
    rows = _read_rows(
        "SELECT timestamp FROM telemetry_events WHERE event_type <> ? ORDER BY id DESC LIMIT 50",
        ("SettingChangedEvent",),
    )
    return max((t for row in rows if (t := parse_telemetry_timestamp(row["timestamp"])) is not None), default=None)


def data_note(gaps: list[DataGap], start: datetime, end: datetime, subject: str) -> str | None:
    """What to tell the customer about missing data between *start* and *end*, or None.

    The page, the PDF and the CSV files all show this text. ASCII only: it is
    also sent as a response header.
    """
    tz = _telemetry_timezone()

    def day(moment: datetime) -> str:
        local = moment.astimezone(tz)
        return f"{local.day} {local:%b %Y}"

    def clock(moment: datetime) -> str:
        return f"{moment.astimezone(tz):%H:%M}"

    inside = [(off, on) for off, on in gaps if off < end and (on is None or on > start)]
    sentences = []
    if inside and inside[-1][1] is None:
        off = inside.pop()[0]
        sentences.append(f"This machine is not sending new data. {subject} is complete up to {day(off)}, {clock(off)}.")
    if inside:
        listed = [
            f"{day(off)}, {clock(off)} to {clock(on) if day(off) == day(on) else f'{day(on)}, {clock(on)}'}"
            for off, on in inside[-_MAX_LISTED_GAPS:]
        ]
        more = len(inside) - len(listed)
        sentences.append(f"No machine data was received: {'; '.join(listed)}"
                         f"{f' and {more} earlier' if more else ''}. Work done in that time is not included.")
    return " ".join(sentences) or None


# "failed" = the workbench ended the job itself (E-stop, lost controller, start failure).
_JOB_END_STATUSES = frozenset({"stopped", "completed", "aborted", "failed"})
_JOB_FILE_KEYS = ("gcode_file", "file_name", "current_file", "file")
UNKNOWN_OPERATOR = "—"
# Legacy `user` values that name no person (workbench fallbacks before/without login).
# "master" is the DEV bypass account; it names nobody real.
_NO_OPERATOR_VALUES = frozenset({"", "unknown", "system", "master"})
_MAX_OPERATOR_LEN = 64


def _job_file_name(*payloads: dict[str, Any]) -> str:
    """Get the file the machine reported for a job attempt, if any.

    ``gcode_file`` wins over the other keys in every payload, so a real name on
    the start event is not hidden by a generic key on the end event.
    """
    for key in _JOB_FILE_KEYS:
        for payload in payloads:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return file_basename(value)
    return ""


def _clean_operator(value: object) -> str | None:
    """A display-safe operator name, or None when the value names nobody."""
    if not isinstance(value, str):
        return None
    printable = "".join(ch for ch in value if ch.isprintable())
    name = " ".join(printable.split())[:_MAX_OPERATOR_LEN].strip()
    if name.casefold() in _NO_OPERATOR_VALUES:
        return None
    return name


def _legacy_user_name(value: object) -> str | None:
    """Name part of the workbench's legacy ``user`` field, strip trailing role suffix.

    Strips a trailing ``\\s*\\([^)]*\\)$`` group (e.g. `` (Operator)``) so that
    ``"alice (Operator)"`` becomes ``"alice"``.  ``"master (Master)"`` → ``"master"``
    which is in ``_NO_OPERATOR_VALUES`` and therefore returns ``None``.
    """
    if not isinstance(value, str):
        return None
    text = re.sub(r'\s*\([^)]*\)$', '', value.strip())
    return _clean_operator(text)


def _job_operator(*payloads: dict[str, Any]) -> str:
    """Operator of a job: ``operator`` (frozen at Start), else legacy ``user``, else ``"—"``.

    Pass the start event first: the person who pressed Start owns the job, even
    if someone else is logged in when it ends.

    Resolution order (first non-empty value wins):
    1. ``operator`` field of each payload (checked first payload first).
    2. ``user`` field with trailing role suffix stripped via ``\\s*\\([^)]*\\)$``.
    Values that are ``""``, ``"master"``, or ``"Unknown"`` (case-insensitive)
    are treated as empty.  Returns ``"—"`` when nothing resolves.
    """
    for payload in payloads:
        name = _clean_operator(payload.get("operator"))
        if name:
            return name
    for payload in payloads:
        name = _legacy_user_name(payload.get("user"))
        if name:
            return name
    return UNKNOWN_OPERATOR


def _job_key(session_id: str, payload: dict[str, Any]) -> str:
    """Pair start and end events by ``job_id`` when the workbench sends one."""
    job_id = payload.get("job_id")
    if isinstance(job_id, str) and job_id.strip():
        return f"job:{job_id.strip()}"
    return f"session:{session_id}"


def _real_file_name(reported_file: str, *payloads: dict[str, Any]) -> str:
    """File name from the job events; the controller's temp copy is replaced by the
    ``current_file`` the machine reported when the job started."""
    file_name = _job_file_name(*payloads)
    if _CONTROLLER_GCODE_RE.fullmatch(file_name) and reported_file:
        return reported_file
    return file_name


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


def _job_reason(status: str, payload: dict[str, Any]) -> str:
    """Short, display-safe reason a job ended early ("" when it completed)."""
    if status == "failed":
        return redact_message(payload.get("error_message"), "Fault (reason not reported)")
    if status == "aborted":
        return "Aborted"
    return ""


def _job_runs() -> list[dict[str, Any]]:
    """Every job attempt in the telemetry, in the order it was settled.

    ``status`` is the end status for a closed job, ``"open"`` for a start with no
    end yet, or ``"unrecorded"`` when a new start replaced a start that never got
    an end event (UFAMeasy closed or crashed during the job).
    """
    open_jobs: dict[str, dict[str, Any]] = {}
    runs: list[dict[str, Any]] = []
    current_file = ""
    file_changes = _state_change_values("current_file")
    file_index = 0

    def opened_run(timestamp: datetime, payload: dict[str, Any], reported_file: str) -> dict[str, Any]:
        total_lines = _number(payload.get("total_lines"))
        return {
            "started_at": timestamp,
            "ended_at": None,
            "status": "open",
            "file_name": _real_file_name(reported_file, payload),
            "operator": _job_operator(payload),
            "run_seconds": None,
            "reason": "",
            "total_lines": int(total_lines) if total_lines is not None else None,
            "_start_payload": payload,
            "_reported_file": reported_file,
        }

    for timestamp, event_id, session_id, payload in _print_events():
        while file_index < len(file_changes) and file_changes[file_index][:2] <= (timestamp, event_id):
            value = file_changes[file_index][2]
            current_file = file_basename(value) if isinstance(value, str) and value.strip() else ""
            file_index += 1
        status = str(payload.get("status") or "").lower()
        key = _job_key(session_id, payload)
        if status == "started":
            replaced = open_jobs.pop(key, None)
            if replaced is not None:
                replaced["status"] = "unrecorded"
                runs.append(replaced)
            open_jobs[key] = opened_run(timestamp, payload, current_file)
        elif status in _JOB_END_STATUSES:
            run = open_jobs.pop(key, None)
            if run is None:
                continue
            start_payload = run["_start_payload"]
            elapsed = _number(payload.get("elapsed_seconds"))
            run.update(
                ended_at=timestamp,
                status=status,
                file_name=_real_file_name(run["_reported_file"], payload, start_payload),
                operator=_job_operator(start_payload),
                run_seconds=elapsed if elapsed is not None else max(0.0, (timestamp - run["started_at"]).total_seconds()),
                reason=_job_reason(status, payload),
            )
            runs.append(run)
        # paused and resumed preserve an already-open job.
    runs.extend(open_jobs.values())
    for run in runs:
        run.pop("_start_payload", None)
        run.pop("_reported_file", None)
    return runs


def _closed_job_attempts() -> list[tuple[datetime, str, str, str]]:
    """Pair telemetry job starts with their terminal events.

    Returns (ended_at, status, file_name, operator) per closed job. The machine's
    telemetry log is authoritative for runs initiated locally, including an
    operator abort, which may not create a server-side session.
    """
    return [
        (run["ended_at"], run["status"], run["file_name"], run["operator"])
        for run in _job_runs()
        if run["status"] in _JOB_END_STATUSES
    ]


def _closed_jobs() -> list[tuple[datetime, str]]:
    """Return closed attempts for the overview counters."""
    return [(ended_at, status) for ended_at, status, _file_name, _operator in _closed_job_attempts()]


def _has_active_job() -> bool:
    """True while telemetry has a started job without a terminal event."""
    active_jobs: set[str] = set()
    for _timestamp, _event_id, session_id, payload in _print_events():
        status = str(payload.get("status") or "").lower()
        key = _job_key(session_id, payload)
        if status == "started":
            active_jobs.add(key)
        elif status in _JOB_END_STATUSES:
            active_jobs.discard(key)
    return bool(active_jobs)


def job_summary(window: str, *, now: datetime | None = None) -> dict[str, Any]:
    now_utc = _as_utc(now or datetime.now(timezone.utc))
    cutoff = now_utc - config.WINDOWS[window]
    total = 0
    completed = 0
    stopped = 0
    failed = 0
    for closed_at, status in _closed_jobs():
        if not cutoff <= closed_at <= now_utc:
            continue
        total += 1
        if status == "completed":
            completed += 1
        elif status == "failed":
            failed += 1
        else:
            stopped += 1
    return {
        "window": window,
        "count": total,
        "completed": completed,
        "stopped": stopped,
        "failed": failed,
    }


def _device_last_seen(device_id: str) -> datetime | None:
    candidates: list[datetime] = []
    live = parse_server_timestamp(state.get_rmc_state(device_id).get("received_at"))
    if live is not None:
        candidates.append(live)
    conn = None
    try:
        conn = db.get_conn()
        row = conn.execute("SELECT last_seen FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        persisted = parse_server_timestamp(row["last_seen"] if row else None)
        if persisted is not None:
            candidates.append(persisted)
    except db.DBError:
        pass
    finally:
        if conn is not None:
            conn.close()
    try:
        rows = _read_rows("SELECT timestamp FROM telemetry_events ORDER BY id DESC LIMIT 50")
        candidates.extend(
            timestamp
            for row in rows
            if (timestamp := parse_telemetry_timestamp(row["timestamp"])) is not None
        )
    except CustomerDataError:
        pass
    return max(candidates) if candidates else None


def device_status(device_id: str, *, now: datetime | None = None) -> dict[str, str | None]:
    del device_id, now
    execution_values = _state_change_values("execution_state")
    connection_values = _connection_state_values()
    if connection_values:
        timestamp, event_id, connection_state = connection_values[-1]
        # A later UFAMeasy disconnect is authoritative: do not leave the
        # dashboard showing the stale execution state (for example, "idle").
        if connection_state in {"disconnected", "offline"} and (
            not execution_values or (timestamp, event_id) >= execution_values[-1][:2]
        ):
            return {"state": "disconnected", "last_seen": iso_utc(timestamp)}
    if not execution_values:
        return {"state": "unknown", "last_seen": None}
    timestamp, _event_id, value = execution_values[-1]
    state_name = str(value).strip().lower() if value is not None else "unknown"
    return {"state": state_name or "unknown", "last_seen": iso_utc(timestamp)}


def live_device_status(device_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Use a fresh MQTT snapshot, otherwise return the established DB state."""
    now_utc = _as_utc(now or datetime.now(timezone.utc))
    live = state.get_machine_status(device_id)
    received = parse_server_timestamp(live.get("ts"))
    if received is not None and (now_utc - received).total_seconds() <= config.MQTT_STATUS_FRESHNESS_S:
        return {
            "status": {"state": live.get("status", "unknown"), "last_seen": iso_utc(received)},
            "progress": live.get("progress"),
            "ts": iso_utc(received),
            "status_source": "mqtt",
        }
    fallback = device_status(device_id, now=now_utc)
    return {
        "status": fallback,
        "progress": None,
        "ts": fallback["last_seen"],
        "status_source": "db_fallback",
    }


def seed_machine_status(device_id: str) -> None:
    """Prime memory from telemetry without presenting the seed as live MQTT."""
    fallback = device_status(device_id)
    timestamp = parse_server_timestamp(fallback["last_seen"])
    if timestamp is not None:
        state.update_machine_status(device_id, status=fallback["state"], source="db_seed", observed_at=timestamp)


def loaded_file(device_id: str) -> str | None:
    del device_id
    values = _state_change_values("current_file")
    if not values:
        return None
    value = values[-1][2]
    return file_basename(value) if isinstance(value, str) and value.strip() else None


def customer_ws_status(device_id: str | None) -> dict[str, Any]:
    """Build the single-device live status payload for customer /ws messages."""
    if not device_id:
        return {"type": "customer_telemetry_update"}
    try:
        live = live_device_status(device_id)
        status_info = live.get("status") or {}
        status_state = status_info.get("state") or "unknown"
        last_seen = status_info.get("last_seen") or live.get("ts")
    except CustomerDataError:
        status_state = "unknown"
        last_seen = None
    current_file = state.get_parameters(device_id).get("current_file")
    if isinstance(current_file, str) and current_file.strip() and current_file.strip().lower() != "unknown":
        file_name: str | None = file_basename(current_file)
    else:
        try:
            file_name = cached_query(device_id, "loaded_file", (), lambda: loaded_file(device_id))
        except CustomerDataError:
            file_name = None
    return {
        "type": "customer_telemetry_update",
        "device_id": device_id,
        "status": status_state,
        "loaded_file": file_name,
        "last_seen": last_seen,
    }


def overview(device_id: str, window: str, *, now: datetime | None = None) -> dict[str, Any]:
    params = (window,) if now is None else (window, iso_utc(_as_utc(now)))

    def _compute() -> dict[str, Any]:
        now_utc = _as_utc(now or datetime.now(timezone.utc))
        result = {
            "server_time": iso_utc(now_utc),
            "device_id": device_id,
            "machine_label": config.machine_label(device_id),
            "loaded_file": loaded_file(device_id),
            "machine_hours": _machine_hours(device_id),
            "machine_hours_scope": "device",
            "jobs": job_summary(window, now=now_utc),
        }
        result.update(live_device_status(device_id, now=now_utc))
        return result

    data = cached_query(device_id, "overview", params, _compute)
    # Always overlay fresh in-memory MQTT status (e.g. Paused -> Running) without DB scans.
    now_utc = _as_utc(now or datetime.now(timezone.utc))
    live = state.get_machine_status(device_id)
    received = parse_server_timestamp(live.get("ts"))
    if received is not None and (now_utc - received).total_seconds() <= config.MQTT_STATUS_FRESHNESS_S:
        data.update({
            "status": {"state": live.get("status", "unknown"), "last_seen": iso_utc(received)},
            "progress": live.get("progress"),
            "ts": iso_utc(received),
            "status_source": "mqtt",
        })
    elif data.get("status_source") == "mqtt":
        # Cached MQTT snapshot aged past freshness; recompute fallback.
        data.update(live_device_status(device_id, now=now_utc))
    current_file = state.get_parameters(device_id).get("current_file")
    if isinstance(current_file, str) and current_file.strip() and current_file.strip().lower() != "unknown":
        data["loaded_file"] = file_basename(current_file)
    return data


def _history_bounds(window: str, now: datetime) -> tuple[datetime | None, datetime | None]:
    if window == "all":
        return None, None
    if window not in config.WINDOWS:
        raise ValueError("invalid window")
    return now - config.WINDOWS[window], now


def _history_display_name(value: object) -> str:
    """Normalise uploaded names for grouping without changing download names."""
    name = file_basename(value).strip()
    name = _UPLOAD_PREFIX_RE.sub("", name)
    if _CONTROLLER_GCODE_RE.fullmatch(name):
        return "Controller G-code"
    if not name or name.casefold() in {"unknown", "untitled"} or _UNNAMED_HISTORY_RE.fullmatch(name):
        return "No file name"
    return name


def _is_unnamed_file(value: object) -> bool:
    return _history_display_name(value) == "No file name"


def _available_gcode_file(name: str) -> tuple[str, Path] | None:
    """Return this machine's newest on-disk registry entry matching a basename.

    Only files the machine in scope has used are considered: two customers may
    both have a "part.nc", and neither may be handed the other's.

    The request name is only ever used as a SQL parameter.  The filesystem
    path comes from the content hash persisted by the server's G-code ingest.
    """
    names = [file_basename(name)]
    clean_name = _UPLOAD_PREFIX_RE.sub("", names[0])
    if clean_name and clean_name not in names:
        names.append(clean_name)

    device_id = _DEVICE_SCOPE.get() or config.CUSTOMER_DEVICE_ID

    def registry_file() -> tuple[str, Path] | None:
        conn = db.get_conn()
        try:
            row = None
            for candidate in names:
                row = conn.execute(
                    """SELECT sha256, file_name FROM (
                           SELECT sha256, file_name, last_seen FROM gcode_files WHERE device_id = ?
                           UNION ALL
                           SELECT sha256, file_name, last_seen FROM gcode_file_devices WHERE device_id = ?
                       ) AS files
                       WHERE lower(file_name) = lower(?)
                       ORDER BY last_seen DESC, sha256 DESC
                       LIMIT 1""",
                    (device_id, device_id, candidate),
                ).fetchone()
                if row is not None:
                    break
        except db.DBError as exc:
            raise CustomerDataError("file registry unavailable") from exc
        finally:
            conn.close()
        if row is None:
            return None
        sha256 = str(row["sha256"])
        if _SHA256_RE.fullmatch(sha256) is None:
            return None
        path = db.DATA_DIR / "gcode" / f"{sha256}.nc"
        return (str(row["file_name"]), path) if path.is_file() else None

    result = registry_file()
    if result is not None:
        return result

    # Backfill an old on-premise job once from an explicitly trusted root.
    # New/cloud jobs use the server upload archive below instead.
    source = _legacy_gcode_source(clean_name)
    if source is not None:
        try:
            from server.gcode_ingest import ingest_gcode_file

            ingest_gcode_file(source, clean_name, device_id=device_id)
        except (OSError, *db.DBError):
            pass
        result = registry_file()
        if result is not None:
            return result

    # Files uploaded through Remote Machine Control already reside in the
    # server archive. Serve only those of a company that may see this machine.
    conn = db.get_conn()
    try:
        row = None
        for candidate in names:
            row = conn.execute(
                """SELECT display_name, stored_name FROM rmc_server_files
                   WHERE lower(display_name) = lower(?)
                     AND company_id IN (
                         SELECT company_id FROM devices WHERE device_id = ?
                         UNION SELECT company_id FROM device_shares WHERE device_id = ?)
                   ORDER BY uploaded_at DESC
                   LIMIT 1""",
                (candidate, device_id, device_id),
            ).fetchone()
            if row is not None:
                break
    except db.DBError as exc:
        raise CustomerDataError("file registry unavailable") from exc
    finally:
        conn.close()
    if row is None:
        return None
    path = db.RMC_FILES_DIR / str(row["stored_name"])
    return (str(row["display_name"]), path) if path.is_file() else None


def _legacy_gcode_source(name: str) -> Path | None:
    """Find a telemetry-referenced local source only beneath trusted roots."""
    if not config.LEGACY_GCODE_ROOTS:
        return None
    roots: list[Path] = []
    for root in config.LEGACY_GCODE_ROOTS:
        try:
            roots.append(root.resolve(strict=True))
        except OSError:
            continue
    if not roots:
        return None
    rows = _read_rows(
        "SELECT timestamp, payload FROM telemetry_events WHERE event_type = ?",
        ("JobEstimationEvent",),
    )
    candidates: list[tuple[datetime, Path]] = []
    for row in rows:
        timestamp = parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None:
            continue
        try:
            target = json.loads(row["payload"]).get("target_file")
        except (TypeError, json.JSONDecodeError, AttributeError):
            continue
        if not isinstance(target, str) or file_basename(target).casefold() != name.casefold():
            continue
        try:
            path = Path(target).resolve(strict=True)
        except OSError:
            continue
        if any(path.is_relative_to(root) for root in roots):
            candidates.append((timestamp, path))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def customer_history(device_id: str, window: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Group completed/aborted machine runs by a display-safe file name."""
    now_utc = _as_utc(now or datetime.now(timezone.utc))
    start, end = _history_bounds(window, now_utc)
    runs = [
        (ended_at, file_name, operator)
        for ended_at, _status, file_name, operator in _closed_job_attempts()
        if (start is None or ended_at >= start) and (end is None or ended_at <= end)
    ]

    # Older server-created sessions remain a fallback for installations that
    # predate machine PrintJobEvent telemetry.
    if not runs:
        where = [
            "device_id = ?",
            "started_at IS NOT NULL",
            "session_id NOT LIKE ?",
        ]
        params: list[object] = [device_id, "auto-%"]
        if start is not None and end is not None:
            where.extend(["started_at >= ?", "started_at <= ?"])
            params.extend([start.isoformat(), end.isoformat()])
        sessions_sql = "SELECT file_name, started_at FROM sessions WHERE " + " AND ".join(where)
        conn = db.get_conn()
        try:
            rows = conn.execute(sessions_sql, tuple(params)).fetchall()
        except db.DBError as exc:
            raise CustomerDataError("session history unavailable") from exc
        finally:
            conn.close()
        runs = [
            (started_at, file_basename(row["file_name"]), UNKNOWN_OPERATOR)
            for row in rows
            if (started_at := parse_server_timestamp(row["started_at"])) is not None
        ]

    show_operator = config.show_operator()
    groups: dict[str, dict[str, Any]] = {}
    total_runs = 0
    unnamed_runs = 0
    for started_at, original_name, operator in runs:
        total_runs += 1
        name = _history_display_name(original_name)
        if _is_unnamed_file(original_name):
            unnamed_runs += 1
        key = name.casefold()
        group = groups.setdefault(
            key,
            {
                "file_name": original_name if name != "No file name" else "",
                "display_name": name,
                "runs": 0,
                "last_run": started_at,
                "available": name != "No file name",
                "last_operator": operator,
            },
        )
        group["runs"] += 1
        if started_at > group["last_run"]:
            group["last_run"] = started_at
            group["file_name"] = original_name if name != "No file name" else ""
            group["last_operator"] = operator

    selected_groups = sorted(
        groups.values(),
        key=lambda group: group["last_run"],
        reverse=True,
    )[:100]
    files: list[dict[str, Any]] = []
    for group in selected_groups:
        name = str(group["file_name"])
        item = {
            "file_name": name,
            "display_name": group["display_name"],
            "runs": group["runs"],
            "last_run": iso_utc(group["last_run"]),
            "available": bool(group["available"]) and _available_gcode_file(name) is not None,
        }
        if show_operator:
            # Operator of the newest run of this file. Off by default (personal data).
            item["last_operator"] = group["last_operator"]
        files.append(item)
    return {"window": window, "total_runs": total_runs, "unnamed_runs": unnamed_runs, "files": files}


def customer_gcode_file(name: str) -> tuple[str, Path] | None:
    """Look up a customer-downloadable file by a registry basename only."""
    return _available_gcode_file(name)


def gcode_preview(name: str, line_limit: int) -> dict[str, Any] | None:
    file_record = customer_gcode_file(name)
    if file_record is None:
        return None
    file_name, path = file_record
    lines: list[str] = []
    total_lines = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                total_lines += 1
                if total_lines <= line_limit:
                    lines.append(line.rstrip("\r\n"))
    except OSError:
        return None
    return {
        "file_name": file_name,
        "lines": lines,
        "total_lines": total_lines,
        "truncated": total_lines > line_limit,
    }


_FILE_PATH_RE = re.compile(r"(?i)(?:[a-z]:[\\/]|\\\\|/)(?:[^\s\"'<>]+[\\/])+[^\s\"'<>]*")
_IP_ADDRESS_RE = re.compile(
    r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?::\d{1,5})?(?![\w.])"
)


def redact_message(value: object, fallback: str) -> str:
    """Keep log text short while excluding paths, IP addresses, and tracebacks."""
    message = str(value) if isinstance(value, str) else fallback
    message = re.split(r"traceback", message, maxsplit=1, flags=re.IGNORECASE)[0]
    message = _FILE_PATH_RE.sub("[redacted]", message)
    message = _IP_ADDRESS_RE.sub("[redacted]", message)
    message = " ".join(message.split())[:200].rstrip()
    return message or fallback[:200]


def _safe_message(event_type: str, payload: object) -> str:
    values = payload if isinstance(payload, dict) else {}
    if event_type == "PrintJobEvent":
        status = redact_message(values.get("status"), "updated").lower()
        return f"Print job {status}"
    if event_type == "MachineConnectionEvent":
        state_name = str(
            values.get("state") or values.get("status") or values.get("connection_state") or ""
        ).strip().lower()
        return f"Machine {state_name}" if state_name else "Machine connection updated"
    if event_type == "RoleChangedEvent":
        # Who signed in stays out of the logs; only the role is shown.
        role = redact_message(values.get("new_role"), "")
        return f"UFAMeasy sign-in ({role})" if role else "UFAMeasy sign-in"
    if event_type == "machine_connect":
        return "Machine connected"
    if event_type == "machine_disconnect":
        return "Machine disconnected"
    if event_type == "PipelineErrorEvent":
        return redact_message(values.get("error_message") or values.get("message"), "Machine pipeline error")
    if event_type == "AlarmEvent":
        return redact_message(values.get("message"), "Machine alarm")
    if event_type == "StateChangedEvent":
        parameter = redact_message(values.get("parameter_key"), "Machine state")
        if "new_value" in values:
            return f"{parameter} changed to {redact_message(str(values['new_value']), 'updated')}"
        return f"{parameter} changed"
    detail = (
        values.get("message")
        or values.get("error_message")
        or values.get("detail")
        or values.get("state")
        or values.get("status")
    )
    label = redact_message(
        re.sub(r"([a-z])([A-Z])", r"\1 \2", re.sub(r"Event$", "", event_type or "")), "UFAMeasy event"
    )
    if detail is None:
        # Same idea as the admin log view: show the event's own simple fields
        # (action, file, ...). Who did it stays out; paths are cut to file names.
        parts = []
        for key, value in values.items():
            if key in _LOG_NOISE_KEYS or value is None or value == "" or isinstance(value, (dict, list)):
                continue
            text = str(value)
            if "path" in key or "file" in key:
                text = re.split(r"[\\/]", text)[-1]
            parts.append(f"{key.replace('_', ' ').capitalize()}: {text}")
            if len(parts) == 4:
                break
        return redact_message(f"{label} · {' · '.join(parts)}", label) if parts else label
    return redact_message(f"{label}: {detail}", label)


_LOG_NOISE_KEYS = frozenset({
    "user", "username", "operator", "role", "new_role", "old_role", "source", "category",
    "event_id", "severity", "timestamp", "event_type", "session_id", "details", "device_id",
})


def customer_logs(
    *,
    severity: str | tuple[str, str] | None,
    start: datetime,
    end: datetime,
    cursor: tuple[datetime, int] | None,
    limit: int,
) -> tuple[list[dict[str, str]], str | None]:
    params: list[object] = []
    sql = "SELECT id, timestamp, severity, event_type, payload FROM telemetry_events WHERE 1 = 1"
    if isinstance(severity, tuple):
        sql += " AND severity IN (?, ?)"
        params.extend(severity)
    elif severity:
        sql += " AND severity = ?"
        params.append(severity)
    rows = _read_rows(sql, tuple(params))
    records: list[tuple[datetime, int, dict[str, str]]] = []
    for row in rows:
        timestamp = parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None or not start <= timestamp <= end:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            payload = {}
        message = _safe_message(str(row["event_type"]), payload)
        record = {
            "time": iso_utc(timestamp) or "",
            "severity": str(row["severity"] or "INFO").upper(),
            "message": message,
        }
        records.append((timestamp, int(row["id"]), record))
    records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if cursor is not None:
        records = [item for item in records if (item[0], item[1]) < cursor]
    page = records[:limit]
    next_cursor = None
    if len(records) > limit and page:
        next_cursor = encode_cursor(page[-1][0], page[-1][1])
    return [item[2] for item in page], next_cursor


def encode_cursor(timestamp: datetime, event_id: int) -> str:
    import base64

    value = json.dumps({"t": iso_utc(timestamp), "id": event_id}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, int] | None:
    import base64

    if not value or len(value) > 256:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        timestamp = parse_server_timestamp(decoded.get("t"))
        event_id = decoded.get("id")
        if timestamp is None or not isinstance(event_id, int) or event_id < 0:
            return None
        return timestamp, event_id
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return None
