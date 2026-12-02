import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock


DB_PATH = Path(__file__).resolve().parent / "data" / "params.db"
DATA_DIR = Path(__file__).resolve().parent / "data"
RMC_FILES_DIR = Path(__file__).resolve().parent / "data" / "rmc_files"
_telemetry_index_attempted: set[Path] = set()
_telemetry_index_lock = Lock()


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def ensure_telemetry_timestamp_index(db_path: Path) -> None:
    """Add the telemetry timestamp index only when the external DB lacks one."""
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
            index_name = index[1]
            columns = conn.execute(f'PRAGMA index_info("{index_name}")').fetchall()
            if columns and columns[0][2] == "timestamp":
                return
        conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON telemetry_events(timestamp)")
        conn.commit()
    except (sqlite3.Error, OSError):
        # The active workbench database may be exclusively locked.  Customer
        # reads remain available through the immutable read-only connection.
        return
    finally:
        if conn is not None:
            conn.close()


def ensure_telemetry_db(db_path: Path) -> None:
    """Create the server-side telemetry SQLite DB with WAL and indexes if missing."""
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
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_telemetry_event_id ON telemetry_events(event_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp ON telemetry_events(timestamp)"
        )
        conn.commit()
    finally:
        conn.close()


def init_db():
    RMC_FILES_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS param_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slice_idx TEXT NOT NULL,
                param_id TEXT NOT NULL,
                field TEXT,
                domain TEXT,
                value TEXT,
                unit TEXT,
                timestamp TEXT,
                received_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS devices (
                device_id TEXT PRIMARY KEY,
                name TEXT,
                last_seen TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                device_id TEXT,
                file_name TEXT,
                total_layers INT,
                status TEXT,
                started_at TEXT,
                ended_at TEXT,
                FOREIGN KEY (device_id) REFERENCES devices (device_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slice_data (
                id INTEGER PRIMARY KEY,
                session_id TEXT,
                slice_index INT,
                params_json TEXT,
                recorded_at TEXT,
                FOREIGN KEY (session_id) REFERENCES sessions (session_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runtime_log (
                id INTEGER PRIMARY KEY,
                session_id TEXT,
                current_layer INT,
                execution_state TEXT,
                laser_on INT,
                gas_enabled INT,
                laser_power REAL,
                laser_power_pct REAL,
                machine_connected INT,
                connection_state TEXT,
                powder_enabled INT,
                shielding_enabled INT,
                light_enabled INT,
                feeder_last_purge TEXT,
                elapsed_seconds REAL,
                estimated_seconds REAL,
                remaining_seconds REAL,
                feed_override_pct REAL,
                working_distance_mm REAL,
                spot_size_um REAL,
                melt_pool_high REAL,
                melt_pool_low REAL,
                closed_loop_control INT,
                post_processor TEXT,
                enable_gcode_arcs INT,
                include_gcode_comments INT,
                jog_speed_pct REAL,
                rotary_speed_pct REAL,
                jog_step_mm REAL,
                MAX_LASER_POWER REAL,
                progress_pct REAL,
                xma TEXT,
                xmr TEXT,
                time_remaining TEXT,
                recorded_at TEXT,
                FOREIGN KEY (session_id) REFERENCES sessions (session_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rmc_commands (
                cmd_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                params_json TEXT NOT NULL,
                issued_by TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                status TEXT NOT NULL,
                reason_code TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rmc_command_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cmd_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reason_code TEXT,
                message TEXT,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (cmd_id) REFERENCES rmc_commands (cmd_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rmc_control_locks (
                device_id TEXT PRIMARY KEY,
                issued_by TEXT NOT NULL,
                client_id TEXT NOT NULL DEFAULT '',
                operator_name TEXT NOT NULL DEFAULT '',
                acquired_at TEXT NOT NULL,
                touched_at TEXT NOT NULL
            )
            """
        )
        device_columns = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
        if "machine_ip" not in device_columns:
            conn.execute("ALTER TABLE devices ADD COLUMN machine_ip TEXT")
        lock_columns = {row[1] for row in conn.execute("PRAGMA table_info(rmc_control_locks)")}
        if "client_id" not in lock_columns:
            conn.execute("ALTER TABLE rmc_control_locks ADD COLUMN client_id TEXT NOT NULL DEFAULT ''")
        if "operator_name" not in lock_columns:
            conn.execute("ALTER TABLE rmc_control_locks ADD COLUMN operator_name TEXT NOT NULL DEFAULT ''")
        conn.execute("""CREATE TABLE IF NOT EXISTS rmc_lock_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL, event TEXT NOT NULL,
            issued_by TEXT NOT NULL, operator_name TEXT NOT NULL, recorded_at TEXT NOT NULL)""")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rmc_server_files (
                file_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL UNIQUE,
                uploaded_by TEXT NOT NULL,
                uploaded_at TEXT NOT NULL,
                stored_name TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gcode_files (
                sha256 TEXT PRIMARY KEY,
                file_name TEXT NOT NULL,
                size INTEGER NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                device_id TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS net_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                kind TEXT NOT NULL,
                device_id TEXT,
                client_ip TEXT,
                client_id TEXT,
                value REAL,
                detail TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_net_events_ts ON net_events(ts)")
        conn.execute(
            "DELETE FROM net_events WHERE ts < ?",
            ((datetime.now(timezone.utc) - timedelta(days=14)).isoformat(),),
        )
        conn.commit()
    finally:
        conn.close()


def insert_net_event(
    kind: str,
    device_id: str | None = None,
    client_ip: str | None = None,
    client_id: str | None = None,
    value: float | None = None,
    detail: str | None = None,
    ts: str | None = None,
) -> None:
    """Store one network diagnostic event without retaining a DB connection."""
    conn = None
    try:
        conn = get_conn()
        conn.execute(
            """INSERT INTO net_events (ts, kind, device_id, client_ip, client_id, value, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (ts or datetime.now(timezone.utc).isoformat(), kind, device_id, client_ip,
             client_id, value, detail),
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def query_net_events(since: str, limit: int | None = None) -> list[dict]:
    """Return diagnostic events newer than *since*, newest first."""
    conn = None
    try:
        conn = get_conn()
        sql = "SELECT * FROM net_events WHERE ts >= ? ORDER BY ts DESC, id DESC"
        params: tuple = (since,)
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        if conn is not None:
            conn.close()


def register_device(device_id, name):
    now = datetime.now(timezone.utc).isoformat()
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            """
            INSERT INTO devices (device_id, name, last_seen)
            VALUES (?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                name = excluded.name,
                last_seen = excluded.last_seen
            """,
            (device_id, name, now),
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def set_device_ip(device_id, machine_ip):
    """Store the LAN IP the machine reported for itself (replaces hard-coded IPs)."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE devices SET machine_ip = ? WHERE device_id = ?", (machine_ip, device_id))


def get_device_by_ip(machine_ip):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT device_id FROM devices WHERE machine_ip = ?", (machine_ip,)).fetchone()
    return row[0] if row else None


def create_session(session_id, device_id, file_name, total_layers):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO sessions (
                session_id,
                device_id,
                file_name,
                total_layers,
                status,
                started_at,
                ended_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, device_id, file_name, total_layers, "running", now, None),
        )


def close_session(session_id, status):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE sessions
            SET status = ?, ended_at = ?
            WHERE session_id = ?
            """,
            (status, now, session_id),
        )


def update_session_file_name(session_id: str, file_name: str):
    """Persist the gcode file name on the active session row."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE sessions SET file_name = ? WHERE session_id = ?",
            (file_name, session_id),
        )


def update_session_total_layers(session_id: str, total_layers: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE sessions SET total_layers = ? WHERE session_id = ?",
            (total_layers, session_id),
        )


def insert_slice_data(session_id, slice_index, params_dict):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO slice_data (
                session_id,
                slice_index,
                params_json,
                recorded_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (session_id, slice_index, json.dumps(params_dict), now),
        )


def insert_runtime_log(session_id, runtime_dict):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO runtime_log (
                session_id,
                current_layer,
                execution_state,
                laser_on,
                gas_enabled,
                laser_power,
                laser_power_pct,
                machine_connected,
                connection_state,
                powder_enabled,
                shielding_enabled,
                light_enabled,
                feeder_last_purge,
                elapsed_seconds,
                estimated_seconds,
                remaining_seconds,
                feed_override_pct,
                working_distance_mm,
                spot_size_um,
                melt_pool_high,
                melt_pool_low,
                closed_loop_control,
                post_processor,
                enable_gcode_arcs,
                include_gcode_comments,
                jog_speed_pct,
                rotary_speed_pct,
                jog_step_mm,
                MAX_LASER_POWER,
                progress_pct,
                xma,
                xmr,
                time_remaining,
                recorded_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                runtime_dict.get("current_layer"),
                runtime_dict.get("execution_state"),
                runtime_dict.get("laser_on"),
                runtime_dict.get("gas_enabled"),
                runtime_dict.get("laser_power"),
                runtime_dict.get("laser_power_pct"),
                runtime_dict.get("machine_connected"),
                runtime_dict.get("connection_state"),
                runtime_dict.get("powder_enabled"),
                runtime_dict.get("shielding_enabled"),
                runtime_dict.get("light_enabled"),
                runtime_dict.get("feeder_last_purge"),
                runtime_dict.get("elapsed_seconds"),
                runtime_dict.get("estimated_seconds"),
                runtime_dict.get("remaining_seconds"),
                runtime_dict.get("feed_override_pct"),
                runtime_dict.get("working_distance_mm"),
                runtime_dict.get("spot_size_um"),
                runtime_dict.get("melt_pool_high"),
                runtime_dict.get("melt_pool_low"),
                runtime_dict.get("closed_loop_control"),
                runtime_dict.get("post_processor"),
                runtime_dict.get("enable_gcode_arcs"),
                runtime_dict.get("include_gcode_comments"),
                runtime_dict.get("jog_speed_pct"),
                runtime_dict.get("rotary_speed_pct"),
                runtime_dict.get("jog_step_mm"),
                runtime_dict.get("MAX_LASER_POWER"),
                runtime_dict.get("progress_pct"),
                json.dumps(runtime_dict.get("xma")),
                json.dumps(runtime_dict.get("xmr")),
                runtime_dict.get("time_remaining"),
                now,
            ),
        )


def get_sessions_by_device(device_id):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                session_id,
                device_id,
                file_name,
                total_layers,
                status,
                started_at,
                ended_at
            FROM sessions
            WHERE device_id = ?
            ORDER BY started_at DESC
            """,
            (device_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_session_by_id(session_id: str) -> dict:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row else {}


def get_running_sessions() -> list[dict]:
    """Return the most recent running session per device, for restoring state after restart."""
    with get_conn() as conn:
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
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                id,
                session_id,
                current_layer,
                execution_state,
                laser_on,
                gas_enabled,
                laser_power,
                xma,
                xmr,
                time_remaining,
                recorded_at
            FROM runtime_log
            WHERE session_id = ?
            ORDER BY recorded_at DESC, id DESC
            LIMIT 1
            """,
            (session_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def create_rmc_command(command: dict) -> None:
    conn = None
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = get_conn()
        conn.execute(
            """INSERT INTO rmc_commands
               (cmd_id, device_id, action, params_json, issued_by, issued_at, status, reason_code, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (command["cmd_id"], command["device_id"], command["action"],
             json.dumps(command["params"], sort_keys=True), command["issued_by"],
             command["issued_at"], "sent", None, now),
        )
        conn.execute(
            "INSERT INTO rmc_command_history (cmd_id, status, reason_code, message, recorded_at) VALUES (?, ?, ?, ?, ?)",
            (command["cmd_id"], "sent", None, "Command published", now),
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def update_rmc_command(cmd_id: str, status: str, reason_code: str | None = None, message: str | None = None) -> bool:
    conn = None
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = get_conn()
        changed = conn.execute(
            "UPDATE rmc_commands SET status = ?, reason_code = ?, updated_at = ? WHERE cmd_id = ?",
            (status, reason_code, now, cmd_id),
        ).rowcount
        if changed:
            conn.execute(
                "INSERT INTO rmc_command_history (cmd_id, status, reason_code, message, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (cmd_id, status, reason_code, message, now),
            )
        conn.commit()
        return bool(changed)
    finally:
        if conn is not None:
            conn.close()


def get_rmc_command(cmd_id: str) -> dict | None:
    conn = None
    try:
        conn = get_conn()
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
    finally:
        if conn is not None:
            conn.close()


def list_rmc_commands(device_id: str, limit: int = 50) -> list[dict]:
    conn = None
    try:
        conn = get_conn()
        rows = conn.execute(
            "SELECT * FROM rmc_commands WHERE device_id = ? ORDER BY issued_at DESC LIMIT ?",
            (device_id, limit),
        ).fetchall()
        return [{**dict(row), "params": json.loads(row["params_json"])} for row in rows]
    finally:
        if conn is not None:
            conn.close()


def mark_rmc_inflight_unknown() -> int:
    conn = None
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = get_conn()
        rows = conn.execute(
            "SELECT cmd_id FROM rmc_commands WHERE status IN ('sent', 'received', 'accepted')"
        ).fetchall()
        for row in rows:
            cmd_id = row["cmd_id"]
            conn.execute(
                "UPDATE rmc_commands SET status = 'unknown', updated_at = ? WHERE cmd_id = ?", (now, cmd_id)
            )
            conn.execute(
                "INSERT INTO rmc_command_history (cmd_id, status, reason_code, message, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (cmd_id, "unknown", None, "Server restarted while command was in flight", now),
            )
        conn.commit()
        return len(rows)
    finally:
        if conn is not None:
            conn.close()


def get_rmc_lock(device_id: str) -> dict | None:
    conn = None
    try:
        conn = get_conn()
        row = conn.execute("SELECT * FROM rmc_control_locks WHERE device_id = ?", (device_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn is not None:
            conn.close()


def upsert_rmc_lock(device_id: str, issued_by: str, client_id: str, operator_name: str) -> None:
    conn = None
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn = get_conn()
        conn.execute(
            """INSERT INTO rmc_control_locks (device_id, issued_by, client_id, operator_name, acquired_at, touched_at) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id) DO UPDATE SET issued_by = excluded.issued_by, client_id = excluded.client_id, operator_name = excluded.operator_name, touched_at = excluded.touched_at""",
            (device_id, issued_by, client_id, operator_name, now, now),
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def delete_rmc_lock(device_id: str) -> None:
    conn = None
    try:
        conn = get_conn()
        conn.execute("DELETE FROM rmc_control_locks WHERE device_id = ?", (device_id,))
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def delete_rmc_locks_for_owner(issued_by: str, client_id: str) -> None:
    conn = None
    try:
        conn = get_conn()
        conn.execute(
            "DELETE FROM rmc_control_locks WHERE issued_by = ? AND client_id = ?",
            (issued_by, client_id),
        )
        conn.commit()
    finally:
        if conn is not None:
            conn.close()


def add_rmc_lock_event(device_id: str, event: str, issued_by: str, operator_name: str) -> None:
    conn = get_conn()
    try:
        conn.execute("INSERT INTO rmc_lock_events (device_id, event, issued_by, operator_name, recorded_at) VALUES (?, ?, ?, ?, ?)",
                     (device_id, event, issued_by, operator_name, datetime.now(timezone.utc).isoformat()))
        conn.commit()
    finally:
        conn.close()


def create_rmc_server_file(
    file_id: str,
    display_name: str,
    size: int,
    sha256: str,
    uploaded_by: str,
    uploaded_at: str,
    stored_name: str,
) -> dict:
    conn = None
    try:
        conn = get_conn()
        conn.execute(
            """INSERT INTO rmc_server_files
               (file_id, display_name, size, sha256, uploaded_by, uploaded_at, stored_name)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (file_id, display_name, size, sha256, uploaded_by, uploaded_at, stored_name),
        )
        conn.commit()
        return {
            "file_id": file_id,
            "display_name": display_name,
            "size": size,
            "sha256": sha256,
            "uploaded_by": uploaded_by,
            "uploaded_at": uploaded_at,
            "stored_name": stored_name,
        }
    finally:
        if conn is not None:
            conn.close()


def get_rmc_server_file(file_id: str) -> dict | None:
    conn = None
    try:
        conn = get_conn()
        row = conn.execute("SELECT * FROM rmc_server_files WHERE file_id = ?", (file_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn is not None:
            conn.close()


def get_rmc_server_file_by_sha256(sha256: str) -> dict | None:
    conn = None
    try:
        conn = get_conn()
        row = conn.execute("SELECT * FROM rmc_server_files WHERE sha256 = ?", (sha256,)).fetchone()
        return dict(row) if row else None
    finally:
        if conn is not None:
            conn.close()


def list_rmc_server_files() -> list[dict]:
    conn = None
    try:
        conn = get_conn()
        rows = conn.execute("SELECT * FROM rmc_server_files ORDER BY uploaded_at DESC").fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn is not None:
            conn.close()


def delete_rmc_server_file(file_id: str) -> bool:
    conn = None
    try:
        conn = get_conn()
        cur = conn.execute("DELETE FROM rmc_server_files WHERE file_id = ?", (file_id,))
        conn.commit()
        return bool(cur.rowcount)
    finally:
        if conn is not None:
            conn.close()


def is_rmc_file_in_flight(file_id: str) -> bool:
    conn = None
    try:
        conn = get_conn()
        rows = conn.execute(
            """SELECT params_json FROM rmc_commands
               WHERE action = 'load' AND status IN ('sent', 'received', 'accepted', 'progress')"""
        ).fetchall()
        for row in rows:
            try:
                p = json.loads(row["params_json"])
                if p.get("file_id") == file_id:
                    return True
            except Exception:
                pass
        return False
    finally:
        if conn is not None:
            conn.close()

