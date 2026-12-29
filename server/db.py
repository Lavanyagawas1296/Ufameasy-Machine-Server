"""Server database access.

Backend selection
-----------------
* ``DATABASE_URL`` set (``postgresql+psycopg://...``): PostgreSQL. This is the
  production/VPS backend.  The schema is managed by Alembic (``migrations/``)
  and applied automatically by :func:`init_db`.  Machine telemetry lives in the
  same database (``telemetry_events``).
* ``DATABASE_URL`` empty: SQLite fallback (``server/data/params.db`` plus the
  telemetry file at ``UFAM_TELEMETRY_DB``).  Used by the test-suite and by
  single-PC installs.

Callers use one API for both: ``get_conn()`` returns a connection whose
``execute(sql, params)`` accepts ``?`` placeholders and whose rows support
``row["col"]``, ``row[0]`` and ``dict(row)``.  SQL must stay in the common
subset of SQLite and PostgreSQL (``ON CONFLICT ... DO ...`` is fine,
``INSERT OR IGNORE`` / ``COLLATE NOCASE`` / ``json_extract`` are not).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any, Iterator

import psycopg

from server import schema

logger = logging.getLogger(__name__)

# Server-owned files (uploaded job files, G-code archive, SQLite fallback).
# In a container, mount a volume here and set UFAM_DATA_DIR.
DATA_DIR = Path(os.getenv("UFAM_DATA_DIR", "").strip() or Path(__file__).resolve().parent / "data")
DB_PATH = DATA_DIR / "params.db"
RMC_FILES_DIR = DATA_DIR / "rmc_files"
REPO_ROOT = Path(__file__).resolve().parent.parent
_telemetry_index_attempted: set[Path] = set()
_telemetry_index_lock = Lock()
_engines: dict[str, Any] = {}
_engines_lock = Lock()

# Catch these instead of sqlite3.Error / sqlite3.IntegrityError.
DBError = (sqlite3.Error, psycopg.Error)
IntegrityError = (sqlite3.IntegrityError, psycopg.IntegrityError)

# Accounts (active users, the company admin included) a new company may have.
# The super admin changes it per company on /admin.
DEFAULT_MAX_USERS = 10


# ---------------------------------------------------------------------------
# Backend selection and connections
# ---------------------------------------------------------------------------

def database_url() -> str:
    return os.getenv("DATABASE_URL", "").strip()


def using_postgres() -> bool:
    return database_url().startswith("postgresql")


def get_engine(url: str | None = None):
    """Return the pooled SQLAlchemy engine for *url* (default ``DATABASE_URL``)."""
    from sqlalchemy import create_engine, event
    from psycopg.types.json import set_json_loads

    url = url or database_url()
    with _engines_lock:
        engine = _engines.get(url)
        if engine is None:
            engine = create_engine(
                url,
                pool_size=int(os.getenv("DB_POOL_SIZE", "10")),
                max_overflow=int(os.getenv("DB_POOL_OVERFLOW", "20")),
                pool_pre_ping=True,
                pool_recycle=1800,
            )

            @event.listens_for(engine, "connect")
            def _on_connect(dbapi_conn, _record):
                # Hand JSON/JSONB back as text so callers keep using json.loads,
                # exactly as with the SQLite backend.
                set_json_loads(_json_as_text, dbapi_conn)

            _engines[url] = engine
        return engine


def _json_as_text(value):
    return value if isinstance(value, str) else bytes(value).decode("utf-8")


@lru_cache(maxsize=512)
def _to_pg_sql(sql: str) -> str:
    return sql.replace("%", "%%").replace("?", "%s")


class Row(dict):
    """Row usable as ``row["col"]``, ``row[0]`` and ``dict(row)`` (like sqlite3.Row)."""

    __slots__ = ("_values",)

    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._values = tuple(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter(self._values)


def _row_factory(cursor):
    names = [column.name for column in (cursor.description or ())]
    return lambda values: Row(names, values)


class PgConnection:
    """Thin sqlite3-compatible facade over a pooled psycopg connection."""

    def __init__(self, raw):
        self._raw = raw
        self._pg = raw.driver_connection

    def execute(self, sql: str, params=()):
        cursor = self._pg.cursor(row_factory=_row_factory)
        cursor.execute(_to_pg_sql(sql), tuple(params) if params else None)
        return cursor

    def executemany(self, sql: str, seq_of_params):
        cursor = self._pg.cursor(row_factory=_row_factory)
        cursor.executemany(_to_pg_sql(sql), [tuple(p) for p in seq_of_params])
        return cursor

    def commit(self) -> None:
        self._pg.commit()

    def rollback(self) -> None:
        self._pg.rollback()

    def close(self) -> None:
        if self._raw is not None:
            self._raw.close()  # returns the connection to the pool (rolled back)
            self._raw = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def get_conn():
    """Open a connection to the main server database (caller closes it)."""
    if using_postgres():
        return PgConnection(get_engine().raw_connection())
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def get_telemetry_conn(*, readonly: bool = True):
    """Open the telemetry store.

    PostgreSQL: the main database.  SQLite: ``UFAM_TELEMETRY_DB`` (read-only
    unless *readonly* is False).  Raises ``FileNotFoundError`` when a
    read-only SQLite telemetry file does not exist yet.
    """
    if using_postgres():
        return get_conn()
    from server import customer_config

    path = Path(customer_config.TELEMETRY_DB_PATH)
    if not readonly:
        ensure_telemetry_db(path)
        conn = sqlite3.connect(str(path), timeout=5)
    else:
        if not path.is_file():
            raise FileNotFoundError(str(path))
        try:
            ensure_telemetry_timestamp_index(path)
        except OSError:
            pass
        # Read-only mode still sees the workbench's SQLite WAL.
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction() -> Iterator[Any]:
    """Yield a connection; commit on success, roll back on error, always close."""
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def connection() -> Iterator[Any]:
    """Yield a read connection that is always closed."""
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def run_migrations(url: str | None = None) -> None:
    """Apply Alembic migrations up to head (PostgreSQL)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["database_url"] = url or database_url()
    command.upgrade(cfg, "head")


def ensure_telemetry_timestamp_index(db_path: Path) -> None:
    """SQLite only: add the timestamp index when the external DB lacks one."""
    path = Path(db_path).resolve()
    if not path.is_file():
        return
    with _telemetry_index_lock:
        if path in _telemetry_index_attempted:
            return
        _telemetry_index_attempted.add(path)
    conn = None
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=0)
        indexes = conn.execute("PRAGMA index_list(telemetry_events)").fetchall()
        for index in indexes:
            columns = conn.execute(f'PRAGMA index_info("{index[1]}")').fetchall()
            if columns and columns[0][2] == "timestamp":
                return
        conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON telemetry_events(timestamp)")
        conn.commit()
    except (sqlite3.Error, OSError):
        # The active workbench database may be exclusively locked.
        return
    finally:
        if conn is not None:
            conn.close()


def ensure_telemetry_db(db_path: Path) -> None:
    """SQLite only: create the server-side telemetry DB if missing.

    No-op on PostgreSQL, where ``telemetry_events`` is part of the migrated
    schema.
    """
    if using_postgres():
        return
    path = Path(db_path).expanduser()
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telemetry_events (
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
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_telemetry_event_id ON telemetry_events(event_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON telemetry_events(timestamp)")
        conn.commit()
    finally:
        conn.close()


def _init_sqlite() -> None:
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{Path(DB_PATH).as_posix()}")
    try:
        schema.metadata.create_all(engine, tables=list(schema.MAIN_TABLES))
    finally:
        engine.dispose()
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Columns added after the first releases (older params.db files).
        legacy_columns = {
            "devices": (("machine_ip", "TEXT"), ("company_id", "INTEGER"), ("site_id", "INTEGER"),
                        ("company_disabled", "INTEGER NOT NULL DEFAULT 0")),
            "users": (("all_devices", "INTEGER NOT NULL DEFAULT 1"),
                      ("locked_by_admin", "INTEGER NOT NULL DEFAULT 0")),
            "device_credentials": (("broker_hash", "TEXT"),),
            "companies": (("dashboards", "TEXT"),
                          ("max_users", f"INTEGER NOT NULL DEFAULT {DEFAULT_MAX_USERS}"),
                          ("is_active", "INTEGER NOT NULL DEFAULT 1")),
            "sessions": (("gcode_params", "TEXT"),),
            "rmc_server_files": (("company_id", "INTEGER"),),
            "rmc_control_locks": (
                ("client_id", "TEXT NOT NULL DEFAULT ''"),
                ("operator_name", "TEXT NOT NULL DEFAULT ''"),
            ),
        }
        for table, columns in legacy_columns.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    RMC_FILES_DIR.mkdir(parents=True, exist_ok=True)
    if using_postgres():
        run_migrations()
    else:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _init_sqlite()


# ---------------------------------------------------------------------------
# Value coercion (PostgreSQL is strictly typed; SQLite was not)
# ---------------------------------------------------------------------------

def _as_int(value):
    if value is None or isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _as_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_text(value):
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _coerce(value, type_):
    from sqlalchemy import Float, Integer

    if type_ is Integer:
        return _as_int(value)
    if type_ is Float:
        return _as_float(value)
    return _as_text(value)


# ---------------------------------------------------------------------------
# Devices and tenancy
# ---------------------------------------------------------------------------

def register_device(device_id, name):
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO devices (device_id, name, last_seen)
            VALUES (?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                last_seen = excluded.last_seen
            """,
            # The name is set once; later updates must not undo set-device-name.
            (device_id, name, now),
        )


def set_device_ip(device_id, machine_ip):
    """Store the LAN IP the machine reported for itself."""
    with transaction() as conn:
        conn.execute("UPDATE devices SET machine_ip = ? WHERE device_id = ?", (machine_ip, device_id))


def get_device_by_ip(machine_ip):
    with connection() as conn:
        row = conn.execute("SELECT device_id FROM devices WHERE machine_ip = ?", (machine_ip,)).fetchone()
    return row[0] if row else None


def list_devices() -> list[dict]:
    with connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM devices ORDER BY device_id").fetchall()]


def device_exists(device_id: str) -> bool:
    with connection() as conn:
        return conn.execute("SELECT 1 FROM devices WHERE device_id = ?", (device_id,)).fetchone() is not None


def ensure_company(name: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO companies (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
            (name, now),
        )
        return int(conn.execute("SELECT company_id FROM companies WHERE name = ?", (name,)).fetchone()[0])


# ---------------------------------------------------------------------------
# Machine credentials
#
# A machine proves who it is with device_id + password. The server looks the
# password up and takes the device id FROM THE STORED ROW, never from the
# request, so a machine cannot claim to be another machine.
# ---------------------------------------------------------------------------

def create_device_credential(device_id: str, password_hash: str, *,
                             created_by: int | None = None,
                             expires_at: str | None = None,
                             broker_hash: str | None = None) -> int:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO device_credentials
                   (device_id, password_hash, broker_hash, created_at, created_by, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (device_id, password_hash, broker_hash, _now_iso(), created_by, expires_at),
        )
        return int(conn.execute(
            "SELECT MAX(credential_id) FROM device_credentials WHERE device_id = ?", (device_id,)
        ).fetchone()[0])


def live_device_credentials(device_id: str) -> list[dict]:
    """Credentials that could still authenticate: not revoked, not expired."""
    now = _now_iso()
    with connection() as conn:
        rows = conn.execute(
            """SELECT credential_id, device_id, password_hash, created_at, expires_at, last_used_at
               FROM device_credentials
               WHERE device_id = ? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)
               ORDER BY credential_id DESC""",
            (device_id, now),
        ).fetchall()
    return [dict(r) for r in rows]


def broker_accounts() -> list[tuple[str, str]]:
    """(device_id, broker_hash) of every machine that may log in to the broker.

    A suspended machine has none. Otherwise its newest live password that has
    a broker hash, so a rotation replaces the old one.
    """
    now = _now_iso()
    with connection() as conn:
        rows = conn.execute(
            """SELECT c.device_id, c.broker_hash FROM device_credentials c
               JOIN devices d ON d.device_id = c.device_id
               WHERE c.broker_hash IS NOT NULL AND c.revoked_at IS NULL
                 AND (c.expires_at IS NULL OR c.expires_at > ?)
                 AND COALESCE(d.status, 'provisioned') <> 'suspended'
               ORDER BY c.device_id, c.credential_id DESC""",
            (now,),
        ).fetchall()
    newest: dict[str, str] = {}
    for row in rows:
        newest.setdefault(row[0], row[1])
    return sorted(newest.items())


def touch_device_credential(credential_id: int) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE device_credentials SET last_used_at = ? WHERE credential_id = ?",
            (_now_iso(), credential_id),
        )


def revoke_device_credential(credential_id: int) -> bool:
    with transaction() as conn:
        return conn.execute(
            "UPDATE device_credentials SET revoked_at = ? WHERE credential_id = ? AND revoked_at IS NULL",
            (_now_iso(), credential_id),
        ).rowcount > 0


def revoke_all_device_credentials(device_id: str) -> int:
    with transaction() as conn:
        return max(conn.execute(
            "UPDATE device_credentials SET revoked_at = ? WHERE device_id = ? AND revoked_at IS NULL",
            (_now_iso(), device_id),
        ).rowcount, 0)


def device_name(device_id: str) -> str | None:
    """The name given to a machine on /admin, if any."""
    with connection() as conn:
        row = conn.execute("SELECT name FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    return (row[0] or None) if row else None


def device_status(device_id: str) -> str | None:
    with connection() as conn:
        row = conn.execute("SELECT status FROM devices WHERE device_id = ?", (device_id,)).fetchone()
    return (row[0] or "provisioned") if row else None


def mark_device_reported(device_id: str) -> None:
    """First contact turns a provisioned machine into an active one."""
    now = _now_iso()
    with transaction() as conn:
        conn.execute(
            "UPDATE devices SET status = 'active', first_seen = COALESCE(first_seen, ?), last_seen = ?"
            " WHERE device_id = ? AND COALESCE(status, '') <> 'suspended'",
            (now, now, device_id),
        )


def set_device_status(device_id: str, status: str) -> bool:
    with transaction() as conn:
        return conn.execute(
            "UPDATE devices SET status = ? WHERE device_id = ?", (status, device_id)
        ).rowcount > 0


def rename_device(device_id: str, name: str) -> bool:
    with transaction() as conn:
        return conn.execute(
            "UPDATE devices SET name = ? WHERE device_id = ?", (name, device_id)
        ).rowcount > 0


def list_sites(company_id: int) -> list[dict]:
    with connection() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT site_id, name FROM sites WHERE company_id = ? ORDER BY name", (company_id,)
        ).fetchall()]


def ensure_site(company_id: int, name: str) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO sites (company_id, name, created_at) VALUES (?, ?, ?)
               ON CONFLICT(company_id, name) DO NOTHING""",
            (company_id, name, now),
        )
        return int(conn.execute(
            "SELECT site_id FROM sites WHERE company_id = ? AND name = ?", (company_id, name)
        ).fetchone()[0])


def assign_device(device_id: str, company_id: int, site_id: int, name: str | None = None) -> None:
    """Create the device if needed and attach it to a company site."""
    with transaction() as conn:
        conn.execute(
            """INSERT INTO devices (device_id, name, company_id, site_id) VALUES (?, ?, ?, ?)
               ON CONFLICT(device_id) DO UPDATE SET company_id = excluded.company_id,
                   site_id = excluded.site_id""",
            (device_id, name or device_id, company_id, site_id),
        )


# ---------------------------------------------------------------------------
# Sessions and runtime data
# ---------------------------------------------------------------------------

def _ensure_device_row(conn, device_id) -> None:
    # sessions.device_id is a foreign key on PostgreSQL.
    if device_id:
        conn.execute(
            "INSERT INTO devices (device_id, name) VALUES (?, ?) ON CONFLICT(device_id) DO NOTHING",
            (device_id, device_id),
        )


def create_session(session_id, device_id, file_name, total_layers):
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        _ensure_device_row(conn, device_id)
        # A machine runs one job at a time: earlier "running" rows never got an
        # end message (crash, power loss), so mark them interrupted.
        conn.execute(
            "UPDATE sessions SET status = 'interrupted', ended_at = ? "
            "WHERE device_id = ? AND status = 'running' AND session_id <> ?",
            (now, device_id, session_id),
        )
        conn.execute(
            """
            INSERT INTO sessions (session_id, device_id, file_name, total_layers, status, started_at, ended_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, device_id, _as_text(file_name), _as_int(total_layers), "running", now, None),
        )


def close_session(session_id, status):
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            "UPDATE sessions SET status = ?, ended_at = ? WHERE session_id = ?",
            (status, now, session_id),
        )


def update_session_file_name(session_id: str, file_name: str):
    """Persist the gcode file name on the active session row."""
    with transaction() as conn:
        conn.execute("UPDATE sessions SET file_name = ? WHERE session_id = ?", (_as_text(file_name), session_id))


def update_session_gcode_params(session_id: str, sections: list) -> None:
    """Store the job settings parsed from the G-code header on the session."""
    with transaction() as conn:
        conn.execute(
            "UPDATE sessions SET gcode_params = ? WHERE session_id = ?",
            (json.dumps(sections), session_id),
        )


def update_session_total_layers(session_id: str, total_layers: int):
    with transaction() as conn:
        conn.execute(
            "UPDATE sessions SET total_layers = ? WHERE session_id = ?",
            (_as_int(total_layers), session_id),
        )


def delete_session(session_id: str) -> None:
    with transaction() as conn:
        conn.execute("DELETE FROM slice_data WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM runtime_log WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))


def list_sessions(device_id: str | None = None) -> list[dict]:
    with connection() as conn:
        if device_id:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE device_id = ? ORDER BY started_at DESC", (device_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM sessions ORDER BY started_at DESC").fetchall()
    return [dict(row) for row in rows]


def session_ids_that_ran(device_id: str) -> set[str]:
    """Sessions of a machine in which a named file really ran.

    A session is one machine connection, so many never run anything. Sessions
    with no recorded state (older data, or samples past their retention) are
    kept when they name a file and were closed.
    """
    with connection() as conn:
        rows = conn.execute(
            """SELECT s.session_id FROM sessions s
               LEFT JOIN runtime_log r ON r.session_id = s.session_id
               WHERE s.device_id = ?
                 AND lower(COALESCE(s.file_name, '')) NOT IN ('', 'unknown', 'untitled')
               GROUP BY s.session_id, s.status
               HAVING SUM(CASE WHEN lower(r.execution_state) = 'running' THEN 1 ELSE 0 END) > 0
                   OR (COUNT(r.execution_state) = 0 AND s.status <> 'running')""",
            (device_id,),
        ).fetchall()
    return {r[0] for r in rows}


_STOP_STATES = {"error", "fault", "estop", "e-stop", "emergency", "emergency_stop",
                "stopped", "aborted", "cancelled", "canceled", "failed", "alarm"}
_DONE_PCT = 99.0          # build progress treated as finished
_STALE_S = 120            # no samples for this long while running/paused = crash


def _ts(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _judge_run(samples: list[tuple], now: datetime) -> dict:
    """Outcome of one job from its (recorded_at, state, progress) samples.

    Machine flow: idle -> running (paused <-> running allowed) -> loaded.
    Completed only when build progress reached 100 %; a pause that is resumed
    does not count. Interrupted: ended or went quiet while paused, went quiet
    while running (crash / power loss), or left running below 100 % (operator
    stop, emergency stop).
    """
    run_started = run_ended = None
    max_pct = 0.0
    paused_s = 0.0
    pause_at = None
    stop_state = False
    prev_state = None
    last_t = None
    for t_raw, state, pct in samples:
        t = _ts(t_raw)
        st = str(state or "").lower()
        if pct is not None:
            try:
                max_pct = max(max_pct, float(pct))
            except (TypeError, ValueError):
                pass
        if t is not None:
            last_t = t
        if not st:
            continue
        if st == "running":
            if run_started is None:
                run_started = t
            if pause_at and t:
                paused_s += (t - pause_at).total_seconds()
            pause_at = None
            run_ended = None
        elif st == "paused":
            if run_started is not None and pause_at is None:
                pause_at = t
        elif run_started is not None and prev_state in ("running", "paused") and run_ended is None:
            run_ended = t
            if pause_at and t:
                paused_s += (t - pause_at).total_seconds()
                pause_at = None
            if st in _STOP_STATES:
                stop_state = True
        prev_state = st

    if run_started is None:
        return {}
    last_state = prev_state or ""
    quiet = last_t is None or (now - last_t).total_seconds() > _STALE_S
    done = max_pct >= _DONE_PCT

    if last_state == "running" and not quiet:
        outcome = "running"
    elif last_state == "paused" and not quiet:
        outcome = "paused"
    elif run_ended is not None and done and not stop_state:
        outcome = "completed"
    elif run_ended is None and done:
        # Reached 100 % but the end sample never arrived.
        outcome = "completed"
    else:
        outcome = "interrupted"

    end = run_ended or (pause_at if last_state == "paused" else last_t)
    if pause_at and end and end > pause_at and last_state != "paused":
        paused_s += (end - pause_at).total_seconds()
    duration = None
    if end and outcome not in ("running", "paused"):
        duration = max(0.0, (end - run_started).total_seconds() - paused_s)
    return {
        "outcome": outcome,
        "last_state": last_state,
        "progress_pct": round(max_pct, 1),
        "run_started_at": run_started.isoformat() if run_started else None,
        "run_ended_at": end.isoformat() if end and outcome not in ("running", "paused") else None,
        "run_seconds": duration,
    }


def job_run_states(device_id: str, *, now: datetime | None = None) -> dict[str, dict]:
    """Per session that ran a file: outcome (running / paused / completed /
    interrupted), build progress and run duration excluding pauses."""
    now = now or datetime.now(timezone.utc)
    with connection() as conn:
        rows = conn.execute(
            """SELECT r.session_id, r.recorded_at, r.execution_state, r.progress_pct
               FROM runtime_log r JOIN sessions s ON s.session_id = r.session_id
               WHERE s.device_id = ? AND r.session_id IN (
                   SELECT session_id FROM runtime_log WHERE lower(execution_state) = 'running')
               ORDER BY r.session_id, r.id""",
            (device_id,),
        ).fetchall()
    grouped: dict[str, list[tuple]] = {}
    for sid, t, st, pct in rows:
        grouped.setdefault(sid, []).append((t, st, pct))
    out = {}
    for sid, samples in grouped.items():
        judged = _judge_run(samples, now)
        if judged:
            out[sid] = judged
    return out


def session_device_id(session_id: str) -> str | None:
    """The machine a job belongs to, for per-company access checks."""
    with connection() as conn:
        row = conn.execute(
            "SELECT device_id FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    return row[0] if row else None


def get_session_replay_rows(session_id: str) -> tuple[dict | None, list[dict], list[dict]]:
    with connection() as conn:
        session = conn.execute("SELECT device_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        runtime = conn.execute(
            "SELECT * FROM runtime_log WHERE session_id = ? ORDER BY recorded_at, id", (session_id,)
        ).fetchall()
        slices = conn.execute(
            "SELECT * FROM slice_data WHERE session_id = ? ORDER BY slice_index, id", (session_id,)
        ).fetchall()
    return (dict(session) if session else None), [dict(r) for r in runtime], [dict(s) for s in slices]


def insert_slice_data(session_id, slice_index, params_dict):
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO slice_data (session_id, slice_index, params_json, recorded_at) VALUES (?, ?, ?, ?)",
            (session_id, _as_int(slice_index), json.dumps(params_dict), now),
        )


_RUNTIME_SQL = "INSERT INTO runtime_log (session_id, {cols}, recorded_at) VALUES (?, {marks}, ?)".format(
    cols=", ".join(f'"{name}"' for name, _ in schema.RUNTIME_COLUMNS),
    marks=", ".join("?" for _ in schema.RUNTIME_COLUMNS),
)
_RUNTIME_JSON_COLUMNS = frozenset({"xma", "xmr"})


def insert_runtime_log(session_id, runtime_dict):
    now = datetime.now(timezone.utc).isoformat()
    values = []
    for name, type_ in schema.RUNTIME_COLUMNS:
        value = runtime_dict.get(name)
        values.append(json.dumps(value) if name in _RUNTIME_JSON_COLUMNS else _coerce(value, type_))
    with transaction() as conn:
        conn.execute(_RUNTIME_SQL, (session_id, *values, now))


def get_sessions_by_device(device_id):
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT session_id, device_id, file_name, total_layers, status, started_at, ended_at
            FROM sessions
            WHERE device_id = ?
            ORDER BY started_at DESC
            """,
            (device_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_session_by_id(session_id: str) -> dict:
    with connection() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return dict(row) if row else {}


def get_running_sessions() -> list[dict]:
    """Return the most recent running session per device, for restoring state after restart."""
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT s1.*
            FROM sessions s1
            INNER JOIN (
                SELECT device_id, MAX(started_at) AS max_start
                FROM sessions
                WHERE status = 'running'
                GROUP BY device_id
            ) s2 ON s1.device_id = s2.device_id AND s1.started_at = s2.max_start
            WHERE s1.status = 'running'
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_runtime_latest(session_id):
    with connection() as conn:
        row = conn.execute(
            """
            SELECT id, session_id, current_layer, execution_state, laser_on, gas_enabled,
                   laser_power, xma, xmr, time_remaining, recorded_at
            FROM runtime_log
            WHERE session_id = ?
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1
            """,
            (session_id,),
        ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Remote Machine Control
# ---------------------------------------------------------------------------

_HISTORY_SQL = (
    "INSERT INTO rmc_command_history (cmd_id, status, reason_code, message, recorded_at) VALUES (?, ?, ?, ?, ?)"
)


def create_rmc_command(command: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO rmc_commands
               (cmd_id, device_id, action, params_json, issued_by, issued_at, status, reason_code, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (command["cmd_id"], command["device_id"], command["action"],
             json.dumps(command["params"], sort_keys=True), command["issued_by"],
             command["issued_at"], "sent", None, now),
        )
        conn.execute(_HISTORY_SQL, (command["cmd_id"], "sent", None, "Command published", now))


def update_rmc_command(cmd_id: str, status: str, reason_code: str | None = None, message: str | None = None) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        changed = conn.execute(
            "UPDATE rmc_commands SET status = ?, reason_code = ?, updated_at = ? WHERE cmd_id = ?",
            (status, reason_code, now, cmd_id),
        ).rowcount
        if changed:
            conn.execute(_HISTORY_SQL, (cmd_id, status, reason_code, message, now))
    return bool(changed)


def get_rmc_command(cmd_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute("SELECT * FROM rmc_commands WHERE cmd_id = ?", (cmd_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["params"] = json.loads(result.pop("params_json"))
        history = conn.execute(
            "SELECT status, reason_code, message, recorded_at FROM rmc_command_history WHERE cmd_id = ? ORDER BY id",
            (cmd_id,),
        ).fetchall()
    result["history"] = [dict(item) for item in history]
    return result


def list_rmc_commands(device_id: str, limit: int = 50) -> list[dict]:
    with connection() as conn:
        rows = conn.execute(
            "SELECT * FROM rmc_commands WHERE device_id = ? ORDER BY issued_at DESC LIMIT ?",
            (device_id, limit),
        ).fetchall()
    return [{**dict(row), "params": json.loads(row["params_json"])} for row in rows]


def mark_rmc_inflight_unknown() -> int:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        rows = conn.execute(
            "SELECT cmd_id FROM rmc_commands WHERE status IN ('sent', 'received', 'accepted')"
        ).fetchall()
        for row in rows:
            cmd_id = row["cmd_id"]
            conn.execute("UPDATE rmc_commands SET status = 'unknown', updated_at = ? WHERE cmd_id = ?", (now, cmd_id))
            conn.execute(_HISTORY_SQL, (cmd_id, "unknown", None, "Server restarted while command was in flight", now))
    return len(rows)


def get_rmc_lock(device_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute("SELECT * FROM rmc_control_locks WHERE device_id = ?", (device_id,)).fetchone()
    return dict(row) if row else None


def upsert_rmc_lock(device_id: str, issued_by: str, client_id: str, operator_name: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO rmc_control_locks (device_id, issued_by, client_id, operator_name, acquired_at, touched_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id) DO UPDATE SET issued_by = excluded.issued_by, client_id = excluded.client_id,
                   operator_name = excluded.operator_name, touched_at = excluded.touched_at""",
            (device_id, issued_by, client_id, operator_name, now, now),
        )


def delete_rmc_lock(device_id: str) -> None:
    with transaction() as conn:
        conn.execute("DELETE FROM rmc_control_locks WHERE device_id = ?", (device_id,))


def delete_rmc_locks_for_owner(issued_by: str, client_id: str) -> None:
    with transaction() as conn:
        conn.execute(
            "DELETE FROM rmc_control_locks WHERE issued_by = ? AND client_id = ?",
            (issued_by, client_id),
        )


def add_rmc_lock_event(device_id: str, event: str, issued_by: str, operator_name: str) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT INTO rmc_lock_events (device_id, event, issued_by, operator_name, recorded_at) VALUES (?, ?, ?, ?, ?)",
            (device_id, event, issued_by, operator_name, datetime.now(timezone.utc).isoformat()),
        )


def create_rmc_server_file(
    file_id: str,
    display_name: str,
    size: int,
    sha256: str,
    uploaded_by: str,
    uploaded_at: str,
    stored_name: str,
    company_id: int | None = None,
) -> dict:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO rmc_server_files
               (file_id, display_name, size, sha256, uploaded_by, uploaded_at, stored_name, company_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_id, display_name, size, sha256, uploaded_by, uploaded_at, stored_name, company_id),
        )
    return {
        "file_id": file_id,
        "display_name": display_name,
        "size": size,
        "sha256": sha256,
        "uploaded_by": uploaded_by,
        "uploaded_at": uploaded_at,
        "stored_name": stored_name,
        "company_id": company_id,
    }


def get_rmc_server_file(file_id: str) -> dict | None:
    with connection() as conn:
        row = conn.execute("SELECT * FROM rmc_server_files WHERE file_id = ?", (file_id,)).fetchone()
    return dict(row) if row else None


def get_rmc_server_file_by_sha256(sha256: str, company_id: int | None = None) -> dict | None:
    """The copy owned by *company_id* (None: the one uploaded by staff)."""
    with connection() as conn:
        row = conn.execute(
            "SELECT * FROM rmc_server_files WHERE sha256 = ? AND COALESCE(company_id, 0) = ?",
            (sha256, company_id or 0),
        ).fetchone()
    return dict(row) if row else None


def list_rmc_server_files(company_id: int | None = None) -> list[dict]:
    """Files of one company, or every file when *company_id* is None (staff)."""
    with connection() as conn:
        if company_id is None:
            rows = conn.execute("SELECT * FROM rmc_server_files ORDER BY uploaded_at DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM rmc_server_files WHERE company_id = ? ORDER BY uploaded_at DESC",
                (company_id,),
            ).fetchall()
    return [dict(row) for row in rows]


def delete_rmc_server_file(file_id: str) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM rmc_server_files WHERE file_id = ?", (file_id,))
        return bool(cur.rowcount)


def link_gcode_to_device(sha256: str, device_id: str, file_name: str) -> None:
    """Remember that this machine used this file, so its own history can open it."""
    with transaction() as conn:
        conn.execute(
            """INSERT INTO gcode_file_devices (sha256, device_id, file_name, last_seen) VALUES (?, ?, ?, ?)
               ON CONFLICT(sha256, device_id) DO UPDATE SET file_name = excluded.file_name,
                   last_seen = excluded.last_seen""",
            (sha256, device_id, file_name, _now_iso()),
        )


def is_rmc_file_in_flight(file_id: str) -> bool:
    with connection() as conn:
        rows = conn.execute(
            """SELECT params_json FROM rmc_commands
               WHERE action = 'load' AND status IN ('sent', 'received', 'accepted', 'progress')"""
        ).fetchall()
    for row in rows:
        try:
            if json.loads(row["params_json"]).get("file_id") == file_id:
                return True
        except (TypeError, ValueError, AttributeError):
            pass
    return False


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------

_TELEMETRY_FIELDS = ("event_id", "timestamp", "category", "severity", "source", "session_id", "event_type")


def _clean_text(value):
    value = _as_text(value)
    # PostgreSQL text cannot hold NUL characters.
    return value.replace("\x00", "") if isinstance(value, str) else value


def insert_telemetry_events(events: list[dict], device_id: str | None = None) -> tuple[int, int | None]:
    """Insert telemetry events, ignoring duplicate ``event_id``s.

    Returns ``(accepted, last_id)``.
    """
    rows = []
    for ev in events:
        payload = ev.get("payload")
        if isinstance(payload, (dict, list)):
            payload_str = json.dumps(payload)
        elif payload is None:
            payload_str = "{}"
        else:
            payload_str = str(payload)
        rows.append([_clean_text(ev.get(field)) for field in _TELEMETRY_FIELDS] + [payload_str.replace("\x00", "")])

    accepted = 0
    if using_postgres():
        sql = (
            "INSERT INTO telemetry_events (event_id, timestamp, category, severity, source, session_id,"
            " event_type, payload, device_id) VALUES (?, ?, ?, ?, ?, ?, ?, CAST(? AS jsonb), ?)"
            " ON CONFLICT (event_id) DO NOTHING"
        )
        for row, ev in zip(rows, events):
            try:
                json.loads(row[7])
            except ValueError:
                row[7] = json.dumps(row[7])  # keep non-JSON payloads as a JSON string
            row.append(_as_text(device_id or ev.get("device_id")))
    else:
        # UFAMeasy's own telemetry file may lack a unique index on event_id.
        sql = (
            "INSERT OR IGNORE INTO telemetry_events (event_id, timestamp, category, severity, source,"
            " session_id, event_type, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
    conn = get_telemetry_conn(readonly=False)
    try:
        for row in rows:
            accepted += max(conn.execute(sql, tuple(row)).rowcount, 0)
        conn.commit()
        last = conn.execute("SELECT MAX(id) FROM telemetry_events").fetchone()
        last_id = int(last[0]) if last and last[0] is not None else None
    finally:
        conn.close()
    return accepted, last_id


# ---------------------------------------------------------------------------
# Users, login sessions, audit log (RBAC)
# ---------------------------------------------------------------------------

_USER_COLUMNS = (
    "user_id, username, display_name, role, company_id, is_active, created_at, updated_at, last_login_at,"
    " all_devices, locked_by_admin"
)


class UserLimitReached(Exception):
    """The company already has as many active accounts as it is allowed."""

    def __init__(self, limit: int, company_id: int | None = None, active: int | None = None):
        # Neutral wording: the API turns it into a message for whoever reads it
        # (security.user_limit_message).
        super().__init__(f"This organisation has reached its limit of {limit} users.")
        self.limit = limit
        self.company_id = company_id
        # Active accounts now, without the refused one. Above the limit when
        # the company was already over it.
        self.active = limit if active is None else active


class LimitBelowActiveUsers(Exception):
    """The new user limit is lower than the company's active accounts."""

    def __init__(self, limit: int, active: int, company_name: str):
        super().__init__(f"{company_name} has {active} active users; the limit cannot be {limit}.")
        self.limit = limit
        self.active = active
        self.company_name = company_name


def _enforce_user_limit(conn, company_id: int | None) -> None:
    """Raise UserLimitReached if the company now has more active users than allowed.

    Called inside the write transaction, after the insert or update, so the
    caller's change is rolled back. On PostgreSQL the company row is locked
    so two admins adding the last seat at once cannot both succeed; SQLite
    already allows one writer at a time. NO KEY UPDATE, not UPDATE: the
    insert's foreign-key check already holds KEY SHARE on this row, and FOR
    UPDATE conflicts with that, so concurrent inserts would deadlock.
    """
    if company_id is None:
        return
    lock = " FOR NO KEY UPDATE" if using_postgres() else ""
    row = conn.execute(f"SELECT max_users FROM companies WHERE company_id = ?{lock}", (company_id,)).fetchone()
    if row is None:
        return
    limit = int(row[0] if row[0] is not None else DEFAULT_MAX_USERS)
    active = int(conn.execute("SELECT COUNT(*) FROM users WHERE company_id = ? AND is_active = 1",
                              (company_id,)).fetchone()[0])
    if active > limit:
        raise UserLimitReached(limit, company_id, active - 1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def count_users() -> int:
    with connection() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def create_user(username: str, password_hash: str, role: str, company_id: int | None = None,
                display_name: str | None = None) -> int:
    now = _now_iso()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO users (username, username_key, display_name, password_hash, role, company_id,
                                  is_active, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
            (username, username.casefold(), display_name, password_hash, role, company_id, now, now),
        )
        _enforce_user_limit(conn, company_id)
        return int(conn.execute(
            "SELECT user_id FROM users WHERE username_key = ?", (username.casefold(),)
        ).fetchone()[0])


def get_user_with_hash(username: str) -> dict | None:
    with connection() as conn:
        row = conn.execute(
            f"SELECT {_USER_COLUMNS}, password_hash,"
            " (SELECT c.is_active FROM companies c WHERE c.company_id = users.company_id) AS company_active"
            " FROM users WHERE username_key = ?",
            (username.casefold(),),
        ).fetchone()
    return dict(row) if row else None


def get_user(user_id: int) -> dict | None:
    with connection() as conn:
        row = conn.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def list_users(company_id: int | None = None) -> list[dict]:
    sql = f"SELECT {_USER_COLUMNS} FROM users"
    params: tuple = ()
    if company_id is not None:
        sql += " WHERE company_id = ?"
        params = (company_id,)
    with connection() as conn:
        return [dict(r) for r in conn.execute(sql + " ORDER BY username_key", params).fetchall()]


def update_user(user_id: int, **fields) -> bool:
    """Raises UserLimitReached (and changes nothing) when the change would
    take a seat in a company that has none left: reactivating an account or
    moving one into another company."""
    allowed = {"display_name", "password_hash", "role", "company_id", "is_active", "last_login_at",
               "all_devices", "locked_by_admin"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    for flag in ("is_active", "all_devices", "locked_by_admin"):
        if flag in fields:
            fields[flag] = 1 if fields[flag] else 0
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with transaction() as conn:
        # Read the old state under the write lock: read before it, a concurrent
        # change can make the seat check below look unnecessary.
        if using_postgres():
            lock = " FOR NO KEY UPDATE"
        else:
            conn.execute("BEGIN IMMEDIATE")
            lock = ""
        before = conn.execute(f"SELECT company_id, is_active FROM users WHERE user_id = ?{lock}",
                              (user_id,)).fetchone()
        changed = conn.execute(
            f"UPDATE users SET {assignments}, updated_at = ? WHERE user_id = ?",
            (*fields.values(), _now_iso(), user_id),
        ).rowcount
        if before is not None:
            company_id = fields.get("company_id", before[0])
            active = fields.get("is_active", before[1])
            takes_seat = active and (not before[1] or company_id != before[0])
            if takes_seat:
                _enforce_user_limit(conn, company_id)
    return bool(changed)


def delete_user(user_id: int) -> bool:
    """Remove an account for good; False when there is none.

    Its sessions and machine list go with it. They are deleted here, not left to
    ON DELETE CASCADE: SQLite does not enforce foreign keys on our connections
    and can give the same user_id to the next account, which would inherit them.
    Machine passwords it issued keep working. The audit log and the command
    history store the username as text, so they are untouched.
    """
    with transaction() as conn:
        if using_postgres():
            # Locked first, so no password or session can be added for the
            # account between the clean-up below and the delete.
            conn.execute("SELECT user_id FROM users WHERE user_id = ? FOR UPDATE", (user_id,))
        conn.execute("UPDATE device_credentials SET created_by = NULL WHERE created_by = ?", (user_id,))
        conn.execute("DELETE FROM user_devices WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        return bool(conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,)).rowcount)


def create_login_session(token_hash: str, user_id: int, expires_at: str,
                         client_ip: str | None, user_agent: str | None) -> None:
    now = _now_iso()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO user_sessions (token_hash, user_id, created_at, last_seen_at, expires_at,
                                          client_ip, user_agent)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (token_hash, user_id, now, now, expires_at, client_ip, (user_agent or "")[:300]),
        )
        conn.execute("UPDATE users SET last_login_at = ? WHERE user_id = ?", (now, user_id))


def get_login_session(token_hash: str) -> dict | None:
    """Session joined with its user (inactive users and revoked sessions included)."""
    with connection() as conn:
        row = conn.execute(
            """SELECT s.token_hash, s.user_id, s.created_at, s.last_seen_at, s.expires_at, s.revoked_at,
                      u.username, u.display_name, u.role, u.company_id, u.is_active,
                      c.is_active AS company_active, c.name AS company_name, c.dashboards AS company_dashboards
               FROM user_sessions s JOIN users u ON u.user_id = s.user_id
               LEFT JOIN companies c ON c.company_id = u.company_id
               WHERE s.token_hash = ?""",
            (token_hash,),
        ).fetchone()
    return dict(row) if row else None


def touch_login_session(token_hash: str, last_seen_at: str, expires_at: str) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE user_sessions SET last_seen_at = ?, expires_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
            (last_seen_at, expires_at, token_hash),
        )


def revoke_login_session(token_hash: str) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE user_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
            (_now_iso(), token_hash),
        )


def revoke_user_sessions(user_id: int, except_token_hash: str | None = None) -> None:
    """End every session of a user, optionally keeping one (the caller's own)."""
    with transaction() as conn:
        conn.execute(
            "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL"
            " AND token_hash <> ?",
            (_now_iso(), user_id, except_token_hash or ""),
        )


def purge_expired_login_sessions(older_than_days: int = 30) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
    with transaction() as conn:
        conn.execute("DELETE FROM user_sessions WHERE expires_at < ?", (cutoff,))


# Machine time-series kept for TELEMETRY_RETENTION_DAYS (0 = keep forever).
# Job rows (``sessions``) stay; only their per-second and per-layer samples and
# the forwarded UFAMeasy events go.
TELEMETRY_RETENTION_DEFAULT_DAYS = 180
_PURGE_BATCH = 5000


def telemetry_retention_days() -> int:
    raw = os.getenv("TELEMETRY_RETENTION_DAYS", "").strip()
    try:
        days = int(raw) if raw else TELEMETRY_RETENTION_DEFAULT_DAYS
    except ValueError:
        logger.warning("Invalid TELEMETRY_RETENTION_DAYS %r; using %d", raw, TELEMETRY_RETENTION_DEFAULT_DAYS)
        days = TELEMETRY_RETENTION_DEFAULT_DAYS
    return max(days, 0)


# telemetry_events.timestamp older than a cutoff date (PostgreSQL). ISO values
# ("2026-12-14T...") compare by their date; the machine's "14/12/2026 06:16 PM"
# is read as day/month/year. Anything else is kept.
_TELEMETRY_OLDER_THAN = (
    "(CASE"
    " WHEN timestamp ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}' THEN substr(timestamp, 1, 10) < ?"
    " WHEN timestamp ~ '^[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}'"
    " THEN to_date(split_part(timestamp, ' ', 1), 'DD/MM/YYYY') < CAST(? AS date)"
    " ELSE FALSE END)"
)


# The dashboard shows a machine's service switches from its last SettingChangedEvent,
# however long ago that was.
_NOT_A_CURRENT_SETTING = (
    "id NOT IN (SELECT MAX(id) FROM telemetry_events WHERE event_type = 'SettingChangedEvent' GROUP BY device_id)"
)


def purge_old_telemetry(retention_days: int | None = None, *, now: datetime | None = None) -> dict[str, int]:
    """Delete machine time-series older than *retention_days*; returns rows removed per table.

    Compares calendar dates. Server-stamped columns are ISO (``YYYY-MM-DD...``);
    machine events use the machine's ``dd/mm/yyyy`` local time.
    Deletes in batches so a large backlog never holds one long lock.
    In the SQLite fallback ``telemetry_events`` is UFAMeasy's own file on the
    machine PC, so it is never touched there.
    """
    days = telemetry_retention_days() if retention_days is None else retention_days
    if days <= 0:
        return {}
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).date().isoformat()
    postgres = using_postgres()
    # A plain text comparison (no COLLATE) so the recorded_at/timestamp indexes
    # are used. Every value starts with YYYY-MM-DD, which sorts the same under
    # byte order and the usual locale collations.
    targets = [("runtime_log", "recorded_at < ?"), ("slice_data", "recorded_at < ?")]
    if postgres:
        # The machine writes its own local time, "dd/mm/yyyy hh:mm:ss AM", which
        # does not sort as text: compare real dates, and never delete a value
        # whose format is not recognised.
        targets.append(("telemetry_events", f"{_TELEMETRY_OLDER_THAN} AND {_NOT_A_CURRENT_SETTING}"))
    removed: dict[str, int] = {}
    for table, condition in targets:
        params = (cutoff,) * condition.count("?")
        total = 0
        while True:
            with transaction() as conn:
                count = conn.execute(
                    f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table}"
                    f" WHERE {condition} LIMIT {_PURGE_BATCH})",
                    params,
                ).rowcount
            total += max(count or 0, 0)
            if not count or count < _PURGE_BATCH:
                break
        removed[table] = total
    return removed


def add_audit(action: str, *, user_id: int | None = None, username: str | None = None,
              target: str | None = None, detail: dict | str | None = None,
              client_ip: str | None = None) -> None:
    if isinstance(detail, dict):
        detail = json.dumps(detail, sort_keys=True, default=str)
    with transaction() as conn:
        conn.execute(
            """INSERT INTO audit_log (ts, user_id, username, action, target, detail, client_ip)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (_now_iso(), user_id, username, action, target, detail, client_ip),
        )


def list_audit(limit: int = 200) -> list[dict]:
    with connection() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def customer_device_ids(user_id: int, company_id: int, *, manager: bool) -> list[str]:
    """Machines one customer account may use.

    Every account starts from its organisation's machines (own and shared). The
    organisation's admin (*manager*) sees all of them. Viewers and operators do
    not see machines the admin disabled, and when their ``all_devices`` flag is
    off, only the machines listed for them in ``user_devices``.
    """
    with connection() as conn:
        rows = conn.execute(
            """SELECT d.device_id FROM devices d
               WHERE (d.company_id = ?
                      OR d.device_id IN (SELECT device_id FROM device_shares WHERE company_id = ?))
                 AND (? = 1 OR COALESCE(d.company_disabled, 0) = 0)
                 AND (? = 1
                      OR COALESCE((SELECT all_devices FROM users WHERE user_id = ?), 1) = 1
                      OR d.device_id IN (SELECT device_id FROM user_devices WHERE user_id = ?))
               ORDER BY d.device_id""",
            (company_id, company_id, int(manager), int(manager), user_id, user_id),
        ).fetchall()
    return [r[0] for r in rows]


def user_device_ids(user_id: int) -> list[str]:
    """The machines listed for one user (used when users.all_devices = 0)."""
    with connection() as conn:
        rows = conn.execute(
            "SELECT device_id FROM user_devices WHERE user_id = ? ORDER BY device_id", (user_id,)
        ).fetchall()
    return [r[0] for r in rows]


def set_user_devices(user_id: int, all_devices: bool, device_ids: list[str]) -> None:
    """Replace a user's machine list. With *all_devices* the list is kept empty."""
    with transaction() as conn:
        conn.execute("UPDATE users SET all_devices = ?, updated_at = ? WHERE user_id = ?",
                     (1 if all_devices else 0, _now_iso(), user_id))
        conn.execute("DELETE FROM user_devices WHERE user_id = ?", (user_id,))
        if not all_devices:
            for device_id in sorted(set(device_ids)):
                conn.execute("INSERT INTO user_devices (user_id, device_id) VALUES (?, ?)",
                             (user_id, device_id))


def set_company_disabled(device_id: str, disabled: bool) -> bool:
    with transaction() as conn:
        return conn.execute(
            "UPDATE devices SET company_disabled = ? WHERE device_id = ?",
            (1 if disabled else 0, device_id),
        ).rowcount > 0


def hidden_device_ids() -> set[str]:
    """Machines no dashboard lists: suspended by the provider, or disabled by
    their organisation's admin."""
    with connection() as conn:
        rows = conn.execute(
            """SELECT device_id FROM devices
               WHERE COALESCE(status, '') = 'suspended' OR COALESCE(company_disabled, 0) = 1"""
        ).fetchall()
    return {r[0] for r in rows}


def company_device_ids(company_id: int) -> list[str]:
    """Machines a company may see: its own, plus any shared with it."""
    with connection() as conn:
        rows = conn.execute(
            """SELECT device_id FROM devices WHERE company_id = ?
               UNION SELECT device_id FROM device_shares WHERE company_id = ?
               ORDER BY device_id""", (company_id, company_id)
        ).fetchall()
    return [r[0] for r in rows]


def share_device(device_id: str, company_id: int) -> None:
    """Let another company see this machine too; its owner does not change."""
    with transaction() as conn:
        conn.execute(
            """INSERT INTO device_shares (device_id, company_id, created_at) VALUES (?, ?, ?)
               ON CONFLICT(device_id, company_id) DO NOTHING""",
            (device_id, company_id, _now_iso()),
        )


def unshare_device(device_id: str, company_id: int) -> bool:
    with transaction() as conn:
        return conn.execute(
            "DELETE FROM device_shares WHERE device_id = ? AND company_id = ?", (device_id, company_id)
        ).rowcount > 0


def list_device_shares() -> list[dict]:
    with connection() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT s.device_id, s.company_id, c.name AS company FROM device_shares s
               JOIN companies c ON c.company_id = s.company_id ORDER BY s.device_id, c.name"""
        ).fetchall()]


def list_company_devices(company_id: int | None) -> list[dict]:
    """Machines of one company, or every machine when *company_id* is None (staff).

    ``last_seen`` is NULL until a machine first reports, which is what the
    dashboards show as "waiting for first connection".
    """
    sql = ("SELECT device_id, name, company_id, site_id, last_seen, status,"
           " COALESCE(company_disabled, 0) AS company_disabled FROM devices"
           " {where} ORDER BY COALESCE(name, device_id)")
    with connection() as conn:
        if company_id is None:
            rows = conn.execute(sql.format(where="")).fetchall()
        else:
            rows = conn.execute(sql.format(
                where="WHERE company_id = ? OR device_id IN"
                      " (SELECT device_id FROM device_shares WHERE company_id = ?)"),
                (company_id, company_id)).fetchall()
    return [dict(r) for r in rows]


def list_companies() -> list[dict]:
    """Every company, with active_users: the accounts counted against max_users."""
    with connection() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT c.*, (SELECT COUNT(*) FROM users u
                            WHERE u.company_id = c.company_id AND u.is_active = 1) AS active_users
               FROM companies c ORDER BY c.name""").fetchall()]


def get_company(company_id: int) -> dict | None:
    return next((c for c in list_companies() if c["company_id"] == company_id), None)


def update_company(company_id: int, *, is_active: bool | None = None, max_users: int | None = None) -> bool:
    """Suspend or restore a company, or change its user limit (super admin only).

    Raises LimitBelowActiveUsers (and changes nothing) when max_users is lower
    than the company's active accounts: which ones to deactivate is a person's
    choice, so it has to happen first.
    """
    fields: dict = {}
    if is_active is not None:
        fields["is_active"] = 1 if is_active else 0
    if max_users is not None:
        fields["max_users"] = int(max_users)
    if not fields:
        return get_company(company_id) is not None
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with transaction() as conn:
        if max_users is not None:
            # Count under the same company lock that adding a user takes
            # (_enforce_user_limit), so neither can slip past the other.
            if using_postgres():
                lock = " FOR NO KEY UPDATE"
            else:
                conn.execute("BEGIN IMMEDIATE")
                lock = ""
            row = conn.execute(f"SELECT name FROM companies WHERE company_id = ?{lock}", (company_id,)).fetchone()
            if row is None:
                return False
            active = int(conn.execute("SELECT COUNT(*) FROM users WHERE company_id = ? AND is_active = 1",
                                      (company_id,)).fetchone()[0])
            if fields["max_users"] < active:
                raise LimitBelowActiveUsers(fields["max_users"], active, row[0])
        return conn.execute(f"UPDATE companies SET {assignments} WHERE company_id = ?",
                            (*fields.values(), company_id)).rowcount > 0


def set_company_dashboards(company_id: int, dashboards: str) -> bool:
    """'main', 'customer' or 'both' for one organisation."""
    with transaction() as conn:
        return conn.execute("UPDATE companies SET dashboards = ? WHERE company_id = ?",
                            (dashboards, company_id)).rowcount > 0
