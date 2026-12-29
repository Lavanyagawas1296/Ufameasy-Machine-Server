"""
Additional FastAPI routes for machine state inspection.

Defines HTTP endpoints that read from the shared state store without owning
MQTT or persistence concerns. These routes form the API-facing side of the
MQTT -> StateStore -> API data flow.
"""

import asyncio
import csv
import ftplib
import io
import json
import mimetypes
import os
import posixpath
import queue
import socket
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi.responses import FileResponse

from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Query, Request, UploadFile
from server.rmc_transfer import require_transfer_ready, save_uploaded_file, verify_download_token
from fastapi.responses import Response, StreamingResponse
from server.state_store import state
from server.db import get_sessions_by_device, get_runtime_latest
from server.media_gateway import (
    configured_device_ids,
    health as media_health,
    hls_proxy_url,
    hls_upstream_target,
    open_hls_upstream,
    playback_for_host,
    stream_for,
    valid_hls_file,
    valid_whep_session,
    MAX_SDP_BYTES,
    whep_close,
    whep_offer,
    whep_proxy_url,
    mse_enabled,
    mse_proxy_url,
    public_webrtc_enabled,
    turn_enabled,
    viewer_ice_servers,
    webrtc_reachable,
)
from server import db
from server.auth import (
    CONTROL_COOKIE_NAME,
    get_control_session,
    refresh_control_cookie,
    require_auth,
    require_control,
)
from server.rmc_auth import Principal, require_role
from server.rmc_service import rmc_service
from server.security import (
    CONTROL_MACHINE,
    USE_RMC,
    VIEW_MACHINE_DASHBOARD,
    VIEW_MAIN_DASHBOARD,
    current_user,
    require_permission,
)

router = APIRouter()

# The machine dashboard is open to customers too, so this permission alone says
# only "may look at a machine dashboard". Which machines is decided per request
# by _device_access / _session_access below: a customer sees its own company's
# machines and gets 404 for anything else.
# The signed machine download route below deliberately requires neither.
_machine_dashboard = require_permission(VIEW_MACHINE_DASHBOARD)
# Internal staff only: server-wide views that are not about one machine.
_main_dashboard = require_permission(VIEW_MAIN_DASHBOARD)
# Anything that acts on a machine. Customer admins are scoped to their own
# company by _device_access; customer viewers never get this permission.
_control = require_permission(CONTROL_MACHINE)
# Remote Machine Control only: commands, the control lock and RMC file uploads.
# Same people as _control, except customers while UFAM_CUSTOMER_RMC=0.
_rmc = require_permission(USE_RMC)


def _device_access(device_id: str, request: Request) -> str:
    """Fail unless the signed-in user may see *device_id*.

    404 rather than 403: a customer must not be able to discover that another
    company's machine exists by probing ids.
    """
    if not current_user(request).can_access_device(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    return device_id


def _session_access(session_id: str, request: Request) -> str:
    """Fail unless the signed-in user may see the machine this job ran on."""
    user = current_user(request)
    if user.allowed_device_ids() is None:
        return session_id
    device_id = db.session_device_id(session_id)
    if device_id is None or not user.can_access_device(device_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return session_id


def _rmc_principal(request: Request) -> Principal:
    user = current_user(request)
    return Principal(user.username, user.rmc_role)

REMOTE_LOG_PATH = "ufameasy_sys.csv"
FTP_PORT = 2121
RECORDINGS_ROOT = "recordings"
UFAMEASY_HOME = Path.home() / ".ufameasy"
LOCAL_RECORDINGS_ROOT = UFAMEASY_HOME / "recordings"
LOCAL_TELEMETRY_DIR = UFAMEASY_HOME / "telemetry"
LOCAL_TELEMETRY_DB_NAMES = ("ufameasy_sys.u5d", "ufameasy_sys.U5LOG", "ufameasy_logs.db")
ODOMETER_PATH = UFAMEASY_HOME / "odometer.json"
MACHINE_OVERVIEW_TELEMETRY_DB = LOCAL_TELEMETRY_DIR / "ufameasy_sys.U5LOG"
MACHINE_OVERVIEW_WINDOWS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
_PRINT_JOB_EVENT_TYPE = "PrintJobEvent"
_JOB_START_STATUS = "started"
# The workbench records a normal finish as "completed" and an operator stop
# as "stopped" (adapters/gcode_executor.py).
_JOB_END_STATUSES = ("stopped", "completed")


class LogFetchError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class RecordingFetchError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _parse_telemetry_timestamp(value: str) -> datetime | None:
    """Parse the timestamp format written by the UFAMeasy telemetry consumer."""
    for fmt in ("%d/%m/%Y %I:%M:%S.%f %p", "%d/%m/%Y %I:%M:%S %p"):
        try:
            return datetime.strptime(value, fmt)
        except (TypeError, ValueError):
            pass
    return None


def _machine_hours(device_id: str) -> float | None:
    """Hours reported by the machine itself (RMC state).

    The odometer file is the odometer of the one machine whose PC this server
    runs on, and it carries no device id. Falling back to it on a server that
    hosts several machines showed every machine the same figure -- including
    machines of other companies -- so it is used only on a single-machine,
    on-premise install (the SQLite fallback). A machine that has not reported
    its hours yet returns None, and the dashboard shows a dash.
    """
    reported = state.get_rmc_state(device_id).get("machine_hours")
    try:
        if reported is not None:
            return float(reported)
    except (TypeError, ValueError):
        pass
    if db.using_postgres():
        return None
    # Legacy SQLite telemetry has no device_id column. Its on-disk odometer is
    # safe only when it can be tied to this one machine; never reuse it for a
    # different machine selected in a shared dashboard.
    from server import customer_config
    configured_device = customer_config.CUSTOMER_DEVICE_ID
    if configured_device and configured_device != device_id:
        return None
    if not configured_device:
        device_ids = [row["device_id"] for row in db.list_devices()]
        if len(device_ids) != 1 or device_ids[0] != device_id:
            return None
    return _machine_hours_from_odometer()


def _machine_hours_from_odometer() -> float | None:
    """Use the same persisted source/formula as OdometerManager.get_metrics()."""
    try:
        data = json.loads(ODOMETER_PATH.read_text(encoding="utf-8"))
        return float(data.get("machine_seconds", 0.0)) / 3600.0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _count_finished_jobs(
    db_path: Path | None, window: timedelta, *, now: datetime | None = None, device_id: str | None = None,
) -> int | None:
    """Count start -> stopped/completed pairs whose end is inside *window*.

    *db_path* None reads the server telemetry store (PostgreSQL or
    UFAM_TELEMETRY_DB); a path reads that SQLite file directly.
    """
    sql = "SELECT id, timestamp, payload FROM telemetry_events WHERE event_type = ?"
    params: tuple = (_PRINT_JOB_EVENT_TYPE,)
    # Only the PostgreSQL store records which machine sent each event.
    if db_path is None and device_id and db.using_postgres():
        sql += " AND device_id = ?"
        params += (device_id,)
    sql += " ORDER BY id ASC"
    conn = None
    try:
        if db_path is None:
            conn = db.get_telemetry_conn(readonly=True)
        else:
            if not db_path.is_file():
                return None
            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=2)
        raw_rows = conn.execute(sql, params).fetchall()
    except (OSError, *db.DBError):
        return None
    finally:
        if conn is not None:
            conn.close()

    rows = []
    for _, timestamp, payload in raw_rows:
        try:
            status = json.loads(payload).get("status") if payload else None
        except (TypeError, ValueError, AttributeError):
            continue
        if status == _JOB_START_STATUS or status in _JOB_END_STATUSES:
            rows.append((None, timestamp, status))

    cutoff = (now or datetime.now()) - window
    open_starts = 0
    completed = 0
    for _, timestamp, status in rows:
        if status == _JOB_START_STATUS:
            open_starts += 1
            continue
        if status in _JOB_END_STATUSES and open_starts:
            open_starts -= 1
            ended_at = _parse_telemetry_timestamp(timestamp)
            if ended_at is not None and ended_at >= cutoff:
                completed += 1
    return completed


def _download_log_bytes(ip: str, port: int) -> bytes:
    buffer = io.BytesIO()
    try:
        with ftplib.FTP() as ftp:
            ftp.connect(ip, port, timeout=10)
            ftp.login()
            ftp.retrbinary(f"RETR {REMOTE_LOG_PATH}", buffer.write)
    except ftplib.all_errors as exc:
        raise LogFetchError(502, f"Unable to fetch log file from FTP server: {exc}") from exc

    data = buffer.getvalue()
    if not data:
        raise LogFetchError(404, "Fetched log file is empty")
    return data


def _local_telemetry_db_path() -> Path | None:
    # On a VPS the telemetry DB is the one the machines' cloud forwarder fills through
    # /api/ingest/events (UFAM_TELEMETRY_DB); on a machine PC it is UFAMeasy's own.
    from server import customer_config

    if customer_config.TELEMETRY_DB_PATH.is_file():
        return customer_config.TELEMETRY_DB_PATH
    for filename in LOCAL_TELEMETRY_DB_NAMES:
        path = LOCAL_TELEMETRY_DIR / filename
        if path.is_file():
            return path
    return None


def _read_telemetry_rows(db_path: Path, limit: int | None = None) -> list[dict]:
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        try:
            query = "SELECT * FROM telemetry_events ORDER BY id DESC"
            params = ()
            if limit is not None:
                query += " LIMIT ?"
                params = (limit,)
            rows = conn.execute(query, params).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        detail = "telemetry_events table not found" if "no such table" in str(exc).lower() else str(exc)
        raise LogFetchError(422, detail) from exc
    except sqlite3.DatabaseError as exc:
        raise LogFetchError(422, f"Local telemetry database is not readable: {exc}") from exc
    except OSError as exc:
        raise LogFetchError(500, f"Unable to read local telemetry database: {exc}") from exc


def _rows_to_csv_bytes(rows: list[dict]) -> bytes:
    if not rows:
        return b""
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


def _postgres_log_rows(device_id: str, limit: int | None = None) -> list[dict]:
    """Return only the telemetry records that belong to one machine."""
    query = "SELECT * FROM telemetry_events WHERE device_id = ? ORDER BY id DESC"
    params: tuple = (device_id,)
    if limit is not None:
        query += " LIMIT ?"
        params = (device_id, limit)
    try:
        with db.connection() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]
    except db.DBError as exc:
        raise LogFetchError(503, f"Telemetry database unavailable: {exc}") from exc


def _local_log_rows(device_id: str, limit: int | None = None) -> list[dict] | None:
    if db.using_postgres():
        return _postgres_log_rows(device_id, limit)
    # A legacy local telemetry database has no device id on its records. Do
    # not show those records for an arbitrary dashboard selection.
    from server import customer_config
    configured_device = customer_config.CUSTOMER_DEVICE_ID
    if configured_device and configured_device != device_id:
        return []
    if not configured_device:
        device_ids = [row["device_id"] for row in db.list_devices()]
        if len(device_ids) != 1 or device_ids[0] != device_id:
            return []
    db_path = _local_telemetry_db_path()
    return _read_telemetry_rows(db_path, limit) if db_path else None


def _local_log_csv_bytes(device_id: str) -> bytes | None:
    rows = _local_log_rows(device_id)
    if rows is None:
        return None
    data = _rows_to_csv_bytes(rows)
    if not data:
        raise LogFetchError(404, "Local telemetry log is empty")
    return data


def _telemetry_db_bytes_to_csv(db_bytes: bytes) -> bytes:
    temp_path = None
    conn = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".U5LOG", delete=False) as temp_file:
            temp_file.write(db_bytes)
            temp_path = temp_file.name

        conn = sqlite3.connect(temp_path)
        cursor = conn.execute(
            """
            SELECT * FROM telemetry_events
            WHERE id >= (
                SELECT id FROM telemetry_events
                WHERE event_type IN ('machine_connect', 'MachineConnectionEvent')
                ORDER BY id DESC LIMIT 1
            )
            ORDER BY id
            """
        )
        headers = [column[0] for column in cursor.description or []]
        rows = cursor.fetchall()
    except sqlite3.OperationalError as exc:
        detail = "telemetry_events table not found" if "no such table" in str(exc).lower() else str(exc)
        raise LogFetchError(422, detail) from exc
    except sqlite3.DatabaseError as exc:
        raise LogFetchError(422, f"Fetched log file is not a readable SQLite database: {exc}") from exc
    except OSError as exc:
        raise LogFetchError(500, f"Unable to process fetched log file: {exc}") from exc
    finally:
        if conn:
            conn.close()
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# FTP helpers (logs and recordings pulled from the machine PC).
# Kept for reference only: no route calls them. The server reads logs from its
# own telemetry DB. Remove this block after the exhibition.
# ---------------------------------------------------------------------------
def _fetch_telemetry_events_csv(ip: str, port: int, device_id: str) -> bytes:
    local_bytes = _local_log_csv_bytes(device_id)
    if local_bytes is not None:
        return local_bytes
    return _download_log_bytes(ip, port)


def _fetch_log_csv(ip: str, device_id: str, limit: int | None = None) -> list[dict]:
    local_rows = _local_log_rows(device_id, limit)
    if local_rows is not None:
        return local_rows

    try:
        with _ftp_connect(ip) as ftp:
            buf = io.BytesIO()
            ftp.retrbinary("RETR ufameasy_sys.csv", buf.write)
            buf.seek(0)
            reader = csv.DictReader(io.TextIOWrapper(buf, encoding="utf-8"))
            rows = [row for row in reader]
            return rows[-limit:] if limit is not None else rows
    except ftplib.error_perm as exc:
        raise RecordingFetchError(404, f"Log file not found: {exc}") from exc
    except ftplib.all_errors as exc:
        raise RecordingFetchError(502, f"FTP error fetching logs: {exc}") from exc


def _safe_log_filename(ip: str) -> str:
    safe_ip = "".join(char if char.isalnum() or char in ".-_" else "_" for char in ip)
    return f"ufameasy_logs_{safe_ip or 'machine'}.csv"


def _ftp_connect(ip: str, port: int = FTP_PORT) -> ftplib.FTP:
    ftp = ftplib.FTP()
    ftp.connect(ip, port, timeout=10)
    ftp.login()
    return ftp


def _safe_device_folder(device_id: str) -> str:
    device_id = device_id.strip()
    if not device_id:
        raise RecordingFetchError(400, "device_id is required when provided")
    if device_id in (".", "..") or "/" in device_id or "\\" in device_id:
        raise RecordingFetchError(400, "device_id must be a single folder name")
    return device_id


def _local_recording_path(remote_path: str) -> Path:
    return LOCAL_RECORDINGS_ROOT / Path(*remote_path.split("/")[1:])


def _safe_recording_file_path(file_path: str) -> str:
    cleaned = file_path.strip().replace("\\", "/")
    if cleaned.startswith(f"{RECORDINGS_ROOT}/"):
        cleaned = cleaned[len(RECORDINGS_ROOT) + 1:]
    normalized = posixpath.normpath(cleaned)
    if (
        not normalized
        or normalized in (".", "..")
        or normalized.startswith("/")
        or normalized.startswith("../")
    ):
        raise RecordingFetchError(400, "file must be a relative recording path")
    return posixpath.join(RECORDINGS_ROOT, normalized)


def _ftp_timestamp(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return datetime.strptime(value[:14], "%Y%m%d%H%M%S").isoformat() + "Z"
    except ValueError:
        return value


def _recording_metadata(ftp: ftplib.FTP, device_id: str, filename: str, facts: dict | None = None) -> dict:
    facts = facts or {}
    remote_path = f"{RECORDINGS_ROOT}/{device_id}/{filename}"
    size = facts.get("size")
    modified_at = facts.get("modify")

    if size is None:
        try:
            size = ftp.size(remote_path)
        except ftplib.all_errors:
            size = None
    if modified_at is None:
        try:
            modified_at = ftp.sendcmd(f"MDTM {remote_path}").split(maxsplit=1)[1]
        except (IndexError, ftplib.all_errors):
            modified_at = None

    return {
        "device_id": device_id,
        "filename": filename,
        "path": f"{device_id}/{filename}",
        "size": int(size) if size not in (None, "") else None,
        "modified_at": _ftp_timestamp(modified_at),
    }


def _local_recording_metadata(device_id: str, path: Path) -> dict:
    stat = path.stat()
    return {
        "device_id": device_id,
        "filename": path.name,
        "path": f"{device_id}/{path.name}",
        "size": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _list_local_device_recordings(device_id: str) -> list[dict] | None:
    folder = LOCAL_RECORDINGS_ROOT / _safe_device_folder(device_id)
    if not folder.exists():
        return None
    if not folder.is_dir():
        raise RecordingFetchError(404, f"Recordings path is not a folder for device_id '{device_id}'")
    return [
        _local_recording_metadata(device_id, path)
        for path in sorted(folder.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
        if path.is_file()
    ]


def _list_local_recordings(device_id: str | None = None) -> list[dict] | None:
    if not LOCAL_RECORDINGS_ROOT.exists():
        return None
    if device_id:
        return _list_local_device_recordings(device_id)

    recordings = []
    for folder in sorted(LOCAL_RECORDINGS_ROOT.iterdir()):
        if folder.is_dir():
            recordings.extend(_list_local_device_recordings(folder.name) or [])
    return recordings


def _list_device_recordings(ftp: ftplib.FTP, device_id: str) -> list[dict]:
    base_path = f"{RECORDINGS_ROOT}/{device_id}"
    recordings = []
    try:
        for name, facts in ftp.mlsd(base_path):
            if facts.get("type") != "file":
                continue
            recordings.append(_recording_metadata(ftp, device_id, name, facts))
        return recordings
    except ftplib.all_errors:
        pass

    try:
        names = ftp.nlst(base_path)
    except ftplib.error_perm as exc:
        raise RecordingFetchError(404, f"No recordings found for device_id '{device_id}': {exc}") from exc
    except ftplib.all_errors as exc:
        raise RecordingFetchError(502, f"Unable to list recordings: {exc}") from exc

    for entry in names:
        filename = posixpath.basename(entry.rstrip("/"))
        if filename:
            recordings.append(_recording_metadata(ftp, device_id, filename))
    return recordings


def _list_recording_device_folders(ftp: ftplib.FTP) -> list[str]:
    try:
        return [
            name
            for name, facts in ftp.mlsd(RECORDINGS_ROOT)
            if facts.get("type") == "dir" and name not in (".", "..")
        ]
    except ftplib.all_errors:
        pass

    try:
        original_dir = ftp.pwd()
        ftp.cwd(RECORDINGS_ROOT)
        names = ftp.nlst()
    except ftplib.error_perm as exc:
        raise RecordingFetchError(404, f"Recordings folder not found: {exc}") from exc
    except ftplib.all_errors as exc:
        raise RecordingFetchError(502, f"Unable to list recording folders: {exc}") from exc

    folders = []
    try:
        for entry in names:
            name = posixpath.basename(entry.rstrip("/"))
            if not name or name in (".", ".."):
                continue
            try:
                ftp.cwd(name)
                folders.append(name)
                ftp.cwd("..")
            except ftplib.all_errors:
                continue
    finally:
        try:
            ftp.cwd(original_dir)
        except ftplib.all_errors:
            pass
    return folders


def _list_recordings(ip: str, device_id: str | None = None) -> list[dict]:
    local_recordings = _list_local_recordings(device_id)
    if local_recordings is not None:
        return local_recordings

    try:
        with _ftp_connect(ip) as ftp:
            if device_id:
                return _list_device_recordings(ftp, _safe_device_folder(device_id))
            recordings = []
            for folder in _list_recording_device_folders(ftp):
                recordings.extend(_list_device_recordings(ftp, folder))
            return recordings
    except RecordingFetchError:
        raise
    except ftplib.all_errors as exc:
        raise RecordingFetchError(502, f"Unable to connect to recordings FTP server: {exc}") from exc


def _assert_recording_exists(ip: str, remote_path: str) -> None:
    try:
        with _ftp_connect(ip) as ftp:
            directory = posixpath.dirname(remote_path)
            filename = posixpath.basename(remote_path)
            try:
                ftp.size(remote_path)
                return
            except ftplib.all_errors:
                pass
            try:
                for name, facts in ftp.mlsd(directory):
                    if name == filename and facts.get("type") == "file":
                        return
            except ftplib.all_errors:
                pass
            try:
                names = ftp.nlst(directory)
            except ftplib.all_errors:
                names = []
            if filename in [posixpath.basename(name.rstrip("/")) for name in names]:
                return
            raise ftplib.error_perm("550 recording not found")
    except ftplib.error_perm as exc:
        raise RecordingFetchError(404, f"Recording not found: {exc}") from exc
    except ftplib.all_errors as exc:
        raise RecordingFetchError(502, f"Unable to access recording: {exc}") from exc


def _delete_recording_ftp(ip: str, remote_path: str) -> None:
    try:
        with _ftp_connect(ip) as ftp:
            print(f"[DELETE] attempting ftp.delete({remote_path!r})")
            ftp.delete(remote_path)
    except ftplib.error_perm as exc:
        print(f"[DELETE] perm error: {exc}")
        raise RecordingFetchError(404, f"Recording not found or already deleted: {exc}") from exc
    except ftplib.all_errors as exc:
        print(f"[DELETE] ftp error: {exc}")
        raise RecordingFetchError(502, f"FTP error during delete: {exc}") from exc


def _stream_recording(ip: str, remote_path: str):
    chunks: queue.Queue[bytes | Exception | None] = queue.Queue(maxsize=8)

    def fetch() -> None:
        try:
            with _ftp_connect(ip) as ftp:
                ftp.retrbinary(f"RETR {remote_path}", chunks.put)
        except Exception as exc:
            chunks.put(exc)
        finally:
            chunks.put(None)

    thread = threading.Thread(target=fetch, daemon=True)
    thread.start()

    while True:
        chunk = chunks.get()
        if chunk is None:
            break
        if isinstance(chunk, Exception):
            raise chunk
        yield chunk


def _safe_download_filename(remote_path: str) -> str:
    filename = posixpath.basename(remote_path)
    return "".join(char if char.isalnum() or char in ".-_" else "_" for char in filename) or "recording"

@router.get("/state", dependencies=[Depends(_machine_dashboard)])
def get_state(device_id: str, request: Request):
    """
    Return all known machine parameters.

    Returns:
        Shared dictionary containing the latest parameter values.
    """
    if not device_id or device_id.strip() == "":
        return {"error": "invalid device_id"}
    _device_access(device_id, request)
    return state.get_parameters(device_id)


def _clean_services(raw) -> dict | None:
    """The machine's service switches (UFAMeasy: Settings > Features and Camera), or None.

    ``camera`` is None for a UFAMeasy version that does not report it.
    """
    names = ("cloud_sync", "mqtt", "remote_control")
    if not isinstance(raw, dict) or not all(isinstance(raw.get(name), bool) for name in names):
        return None
    changed_at = _parse_iso(raw.get("changed_at"))
    camera = raw.get("camera")
    return {**{name: raw[name] for name in names},
            "camera": camera if isinstance(camera, bool) else None,
            "changed_at": changed_at.isoformat() if changed_at else None}


def _last_reported_services(device_id: str) -> dict | None:
    """The switches in the last SettingChangedEvent the server confirmed to the machine."""
    sql = "SELECT payload FROM telemetry_events WHERE event_type = 'SettingChangedEvent'"
    params: tuple = ()
    if db.using_postgres():
        sql, params = sql + " AND device_id = ?", (device_id,)
    elif not _local_log_rows(device_id, 1):
        return None         # local telemetry has no device id: only for its own machine
    conn = db.get_telemetry_conn()
    try:
        row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
    finally:
        conn.close()
    payload = row["payload"] if row else None
    if isinstance(payload, str):
        payload = json.loads(payload)
    return _clean_services(payload.get("services")) if isinstance(payload, dict) else None


def _machine_services(device_id: str) -> dict | None:
    """Which services are switched on at the machine; None if it never said."""
    try:
        return _last_reported_services(device_id)
    except (LogFetchError, OSError, ValueError, *db.DBError):
        return None         # the machine's hours must still be shown


@router.get("/api/devices/{device_id}/overview", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def get_device_overview(device_id: str, window: str = Query(default="7d")):
    """Return host-local odometer and completed-job metrics for a device view."""
    if not device_id.strip():
        raise HTTPException(status_code=400, detail="device_id is required")
    interval = MACHINE_OVERVIEW_WINDOWS.get(window)
    if interval is None:
        raise HTTPException(status_code=400, detail="window must be one of 24h, 7d, 30d")
    return {
        "device_id": device_id,
        "machine_hours": _machine_hours(device_id),
        "jobs_run": _count_finished_jobs(
            None if db.using_postgres() else MACHINE_OVERVIEW_TELEMETRY_DB, interval, device_id=device_id,
        ),
        "services": _machine_services(device_id),
    }

@router.get("/parameter/{name}", dependencies=[Depends(_machine_dashboard)])
def get_parameter(name: str, device_id: str, request: Request):
    """
    Return the latest value for a single machine parameter.

    Args:
        name: Parameter name to look up in the state store.

    Returns:
        Dictionary containing the requested name and its value, or None when
        the parameter has not been observed.
    """
    if not device_id or device_id.strip() == "":
        return {"error": "invalid device_id"}
    _device_access(device_id, request)
    return {
        "name": name,
        "device_id": device_id,
        "value": state.get_parameter(device_id, name)
    }

@router.get("/ufameasy/parameter/{name}", dependencies=[Depends(_machine_dashboard)])
def get_ufameasy_parameter(name: str, device_id: str, request: Request):
    """
    Return the latest value for a single ufameasy parameter.

    Args:
        name: Parameter name to look up in the state store.

    Returns:
        Dictionary containing the requested name and its value, or None when
        the parameter has not been observed.
    """
    if not device_id or device_id.strip() == "":
        return {"error": "invalid device_id"}
    _device_access(device_id, request)
    return {
        "name": name,
        "device_id": device_id,
        "value": state.get_parameter(device_id, name)
    }

@router.get("/health")
def health():
    """
    Return an API health probe response.

    Returns:
        Dictionary indicating that the route layer is responsive.
    """
    return {"status": "ok"}


@router.get("/snapshots", dependencies=[Depends(_machine_dashboard)])
def get_snapshots(device_id: str, request: Request):
    if not device_id or device_id.strip() == "":
        return {"error": "invalid device_id"}
    _device_access(device_id, request)
    return state.get_all_snapshots(device_id)

@router.get("/devices", dependencies=[Depends(_machine_dashboard)])
def get_devices(request: Request):
    """Machines this account may see: its own company's, or all for staff."""
    user = current_user(request)
    allowed = user.allowed_device_ids()
    devices = db.list_devices()
    if allowed is None:
        return devices
    permitted = set(allowed)
    return [d for d in devices if d["device_id"] in permitted]


@router.get("/devices/{device_id}/sessions", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def get_device_sessions(device_id: str):
    return get_sessions_by_device(device_id)


@router.get("/api/media/devices/{device_id}/playback", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def get_media_playback(device_id: str, request: Request):
    """Where the dashboard plays the selected machine's camera, fastest first.

    - WebRTC (under 1 s) for viewers on Tailscale or the local network, which
      can reach the video port; signalling goes through this server's login.
      With a Cloudflare TURN key, for everyone else too, relayed by Cloudflare
      ("ice_servers" carries the short-lived relay credentials).
    - Video over WebSocket (under 1 s) for everyone else, e.g. through
      Cloudflare: no port is opened and the VPS address stays hidden.
    - The relayed HLS player (2-3 s) when neither works.
    """
    try:
        stream = playback_for_host(stream_for(device_id), request.url.hostname)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    player_url = hls_proxy_url(device_id)
    direct = public_webrtc_enabled() or webrtc_reachable(request.client.host if request.client else None)
    ice_servers = None if direct or not turn_enabled() else viewer_ice_servers()
    webrtc = direct or bool(ice_servers)
    mse = mse_enabled()
    return {
        "provider": "webrtc",
        "transport": "webrtc" if webrtc else "mse" if mse else "hls",
        "enabled": True,
        "whep_url": whep_proxy_url(device_id) if webrtc else None,
        "ice_servers": ice_servers,
        "mse_url": mse_proxy_url(device_id) if mse else None,
        "hls_player_url": player_url,
        # Older dashboards load this page in an iframe: the relayed HLS player,
        # never MediaMTX's own :8889 page, which has no login.
        "webrtc_url": player_url,
        "hls_url": f"{player_url}index.m3u8",
        "health": media_health(stream),
    }


def _whep_stream(device_id: str):
    if not _is_known_media_device(device_id):
        raise HTTPException(status_code=404, detail="Unknown device")
    try:
        return stream_for(device_id)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Unknown device") from exc


@router.post("/api/media/devices/{device_id}/whep", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
async def proxy_media_whep_offer(device_id: str, request: Request):
    """Relay the browser's WebRTC offer to MediaMTX and return its answer."""
    if not request.headers.get("content-type", "").lower().startswith("application/sdp"):
        raise HTTPException(status_code=415, detail="Expected application/sdp")
    offer = await request.body()
    if not offer or len(offer) > MAX_SDP_BYTES:
        raise HTTPException(status_code=413, detail="Invalid offer")
    loop = asyncio.get_running_loop()
    stream = await loop.run_in_executor(None, _whep_stream, device_id)
    try:
        status, answer, session = await loop.run_in_executor(None, whep_offer, stream, offer)
    except Exception:
        raise HTTPException(status_code=502, detail="Media gateway unavailable") from None
    if status == 404:
        raise HTTPException(status_code=404, detail="The camera is not sending video")
    if status != 201 or not session:
        raise HTTPException(status_code=502, detail="The video service refused the connection")
    return Response(
        content=answer,
        status_code=201,
        media_type="application/sdp",
        headers={"Location": f"{whep_proxy_url(device_id)}/{session}", "Cache-Control": "no-store"},
    )


@router.delete("/api/media/devices/{device_id}/whep/{session_id}", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
async def proxy_media_whep_close(device_id: str, session_id: str):
    """End a WebRTC viewing session (the browser calls this when the player closes)."""
    if not valid_whep_session(session_id):
        raise HTTPException(status_code=404, detail="Unknown session")
    loop = asyncio.get_running_loop()
    stream = await loop.run_in_executor(None, _whep_stream, device_id)
    try:
        await loop.run_in_executor(None, whep_close, stream, session_id)
    except Exception:
        pass  # MediaMTX also drops a session by itself once the browser goes quiet.
    return Response(status_code=204)

def _is_https_request(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _is_known_media_device(device_id: str) -> bool:
    if device_id in configured_device_ids():
        return True
    return db.device_exists(device_id)


@router.get("/api/media/devices/{device_id}/hls/{file:path}", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
async def proxy_media_hls(device_id: str, file: str, request: Request):
    """Relay MediaMTX HLS (player page, playlists, segments) same-origin."""
    if not valid_hls_file(file):
        raise HTTPException(status_code=400, detail="Invalid HLS path")
    loop = asyncio.get_running_loop()
    try:
        known = await loop.run_in_executor(None, _is_known_media_device, device_id)
        target = hls_upstream_target(device_id, file, dict(request.query_params))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Unknown device") from exc
    if not known:
        raise HTTPException(status_code=404, detail="Unknown device")
    try:
        status, headers, body = await open_hls_upstream(target)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, IndexError):
        raise HTTPException(status_code=502, detail="Media gateway unavailable") from None
    if file == "" or file.endswith(".m3u8"):
        headers["cache-control"] = "no-cache"
    media_type = headers.pop("content-type", None)
    return StreamingResponse(body, status_code=status, media_type=media_type, headers=headers)


@router.get("/sessions/{session_id}/runtime", dependencies=[Depends(_machine_dashboard), Depends(_session_access)])
def get_session_runtime(session_id: str):
    if not session_id or session_id.strip() == "":
        return {"error": "invalid session_id"}
    return get_runtime_latest(session_id)

@router.delete("/sessions/{session_id}", dependencies=[Depends(_control), Depends(_session_access)])
def delete_session(session_id: str):
    if not session_id or session_id.strip() == "":
        return {"error": "invalid session_id"}
    db.delete_session(session_id)
    return {"deleted": session_id}

def _server_log_rows(device_id: str, limit: int | None = None) -> list[dict]:
    rows = _local_log_rows(device_id, limit)
    if rows is None:
        raise LogFetchError(404, "No telemetry has reached the server yet. Check that the UFAMeasy cloud forwarder is running on the machine PC.")
    return rows


@router.get("/logs/fetch", dependencies=[Depends(_control)])
async def fetch_logs(device_id: str, request: Request):
    _device_access(device_id, request)
    loop = asyncio.get_running_loop()
    try:
        rows = await loop.run_in_executor(None, _server_log_rows, device_id)
        if not rows:
            raise LogFetchError(404, f"No logs found for device {device_id}")
    except LogFetchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return Response(
        content=_rows_to_csv_bytes(rows),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=ufameasy_logs.csv"},
    )

@router.get("/logs/view", dependencies=[Depends(_control)])
async def view_logs(device_id: str, request: Request, limit: int = 1000):
    _device_access(device_id, request)
    limit = max(100, min(limit, 5000))
    loop = asyncio.get_running_loop()
    try:
        rows = await loop.run_in_executor(None, _server_log_rows, device_id, limit)
        if not rows:
            raise LogFetchError(404, f"No logs found for device {device_id}")
    except LogFetchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {"logs": rows}

# Only G-code programs count as machine runs. An allowlist, so project and
# model files UFAMeasy may add later (.ufam, .fcstd, .stl, ...) never show up.
_MACHINE_PROGRAM_EXTENSIONS = {
    ".gcode", ".gcd", ".gc", ".gco", ".nc", ".ngc", ".tap", ".cnc", ".mpf",
}


def _is_machine_program(file_name: str | None) -> bool:
    name = str(file_name or "").strip().lower()
    dot = name.rfind(".")
    return dot >= 0 and name[dot:] in _MACHINE_PROGRAM_EXTENSIONS


# How the machine says a job ended (PrintJobEvent "status"). "failed" is the
# workbench ending the job itself: emergency stop, lost controller, start failure.
_JOB_END_REASON = {"stopped": "Stopped by operator", "aborted": "Aborted", "failed": "Machine fault"}


def _job_end_events(device_id: str) -> list[tuple[datetime, str, str]]:
    """(time, status, reason) of every job-end event the machine sent."""
    from server import customer_stats
    try:
        with customer_stats.device_scope(device_id):
            events = customer_stats._print_events()
    except Exception:  # telemetry store missing or unreadable: fall back to states
        return []
    out = []
    for when, _id, _sid, payload in events:
        status = str(payload.get("status") or "").strip().lower()
        if status == "completed":
            out.append((when, status, ""))
        elif status in _JOB_END_REASON:
            msg = str(payload.get("error_message") or "").strip()
            out.append((when, status, msg[:120] if status == "failed" and msg else _JOB_END_REASON[status]))
    return out


def _with_job_end_events(device_id: str, runs: dict[str, dict]) -> dict[str, dict]:
    """The machine's own job-end event wins over the state/progress guess.

    Job events carry the workbench project id, not the server session id, so
    they are matched by time: the end event that falls inside the run.
    """
    events = _job_end_events(device_id)
    if not events:
        return runs
    for run in runs.values():
        start = _parse_iso(run.get("run_started_at"))
        end = _parse_iso(run.get("run_ended_at"))
        if start is None or end is None:
            continue
        lo, hi = start - timedelta(seconds=30), end + timedelta(minutes=2)
        hits = [e for e in events if lo <= e[0] <= hi]
        if not hits:
            continue
        _when, status, reason = min(hits, key=lambda e: abs((e[0] - end).total_seconds()))
        if status == "completed":
            run["outcome"] = "completed"
            run.pop("end_reason", None)
        else:
            run["outcome"] = "interrupted"
            run["end_reason"] = reason
    return runs


def _parse_iso(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.get("/sessions", dependencies=[Depends(_machine_dashboard)])
def list_sessions(request: Request, device_id: str | None = None):
    device_id = device_id.strip() if device_id and device_id.strip() else None
    if device_id:
        _device_access(device_id, request)
        ran = db.session_ids_that_ran(device_id)
        runs = _with_job_end_events(device_id, db.job_run_states(device_id))
        return [
            {
                **s,
                "ran": s["session_id"] in ran,
                **runs.get(s["session_id"], {}),
            }
            for s in db.list_sessions(device_id)
            if _is_machine_program(s.get("file_name"))
        ]
    allowed = current_user(request).allowed_device_ids()
    sessions = [s for s in db.list_sessions(None) if _is_machine_program(s.get("file_name"))]
    if allowed is None:
        return sessions
    permitted = set(allowed)
    return [s for s in sessions if s.get("device_id") in permitted]

@router.get("/sessions/{session_id}", dependencies=[Depends(_machine_dashboard), Depends(_session_access)])
def get_session(session_id: str):
    if not session_id or session_id.strip() == "":
        return {"error": "invalid session_id"}
    return db.get_session_by_id(session_id) or {"error": "not found"}

@router.get("/sessions/{session_id}/gcode-params", dependencies=[Depends(_machine_dashboard), Depends(_session_access)])
def get_session_gcode_params(session_id: str):
    """Job settings from the G-code header; ``sections`` is empty when the file had none."""
    session = db.get_session_by_id(session_id.strip())
    if not session:
        raise HTTPException(status_code=404, detail="session not found")
    try:
        sections = json.loads(session.get("gcode_params") or "[]")
    except (TypeError, ValueError):
        sections = []
    return {"session_id": session_id, "file_name": session.get("file_name"), "sections": sections}

@router.get("/sessions/{session_id}/replay", dependencies=[Depends(_machine_dashboard), Depends(_session_access)])
def get_session_replay(session_id: str):
    if not session_id or session_id.strip() == "":
        return {"error": "invalid session_id"}
    try:
        session, runtime, slices = db.get_session_replay_rows(session_id)
        device_id = session["device_id"] if session else None

        # Parse params_json from slices
        parsed_slices = []
        for s in slices:
            row_dict = dict(s)
            if row_dict.get('params_json'):
                try:
                    row_dict['params_json'] = json.loads(row_dict['params_json'])
                except:
                    pass
            parsed_slices.append(row_dict)

        runtime_list = [dict(r) for r in runtime]

        # Fallback: serve in-memory state if runtime_log is empty.
        live_parameters = state.get_parameters(device_id) if device_id else {}
        if not runtime_list and live_parameters:
            runtime_list = [live_parameters]
        live_snapshots = state.get_all_snapshots(device_id) if device_id else {}

        return {
            "runtime": runtime_list,
            "slices": parsed_slices if parsed_slices else list(live_snapshots.values())
        }
    except Exception as e:
        return {"error": str(e)}, 500


# ---------------------------------------------------------------------------
# Remote Machine Control API
# ---------------------------------------------------------------------------

@router.get("/api/rmc/config", dependencies=[Depends(_machine_dashboard)])
def get_rmc_config():
    return {"state_fresh_s": rmc_service.fresh_s}


@router.post("/api/devices/{device_id}/commands", dependencies=[Depends(_rmc), Depends(_device_access)])
def issue_rmc_command(
    device_id: str,
    request: Request,
    response: Response,
    body: dict = Body(...),
    client_id: str = Header(..., alias="X-Client-Id"),
    operator_name: str = Header(..., alias="X-Operator-Name"),
    username: str = Depends(require_auth),
    principal: Principal = Depends(_rmc_principal),
):
    require_role(principal, "operator", "admin")
    action = body.get("action") if isinstance(body, dict) else None
    control_session = get_control_session(request.cookies.get(CONTROL_COOKIE_NAME), username)
    if action in {"load", "start", "resume"}:
        control_session = require_control(request.cookies.get(CONTROL_COOKIE_NAME), username)
    base_url = str(request.base_url).rstrip("/")
    params = body.get("params") if isinstance(body, dict) else None
    file_id = params.get("file_id") if action == "load" and isinstance(params, dict) else None
    job_file = _visible_rmc_file(file_id, request) if isinstance(file_id, str) and file_id else None
    if file_id and job_file is None and params.get("source") == "server":
        raise HTTPException(
            status_code=404,
            detail={"reason_code": "FILE_NOT_FOUND", "message": f"Server file {file_id} not found"},
        )
    result = rmc_service.issue_command(device_id, body, principal.name, client_id, operator_name, request_base_url=base_url)
    if job_file:
        db.link_gcode_to_device(job_file["sha256"], device_id, job_file["display_name"])
    db.add_audit("machine_command", username=principal.name, target=device_id,
                 detail={"action": body.get("action"), "cmd_id": result.get("cmd_id"), "operator": operator_name},
                 client_ip=request.client.host if request.client else None)
    if control_session:
        result["control_expires_at"] = refresh_control_cookie(response, control_session, request)
    return result


@router.get("/api/devices/{device_id}/commands/{cmd_id}", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def get_rmc_command(device_id: str, cmd_id: str, principal: Principal = Depends(_rmc_principal)):
    command = db.get_rmc_command(cmd_id)
    if command is None or command["device_id"] != device_id:
        raise HTTPException(status_code=404, detail="Command not found")
    return command


@router.get("/api/devices/{device_id}/commands", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def list_rmc_commands(device_id: str, limit: int = 50, principal: Principal = Depends(_rmc_principal)):
    return db.list_rmc_commands(device_id, max(1, min(limit, 100)))


@router.post("/api/devices/{device_id}/lock", dependencies=[Depends(_rmc), Depends(_device_access)])
def acquire_rmc_lock(
    device_id: str,
    request: Request,
    response: Response,
    body: dict = Body(default={}),
    client_id: str = Header(..., alias="X-Client-Id"),
    operator_name: str = Header(..., alias="X-Operator-Name"),
    username: str = Depends(require_auth),
    principal: Principal = Depends(_rmc_principal),
):
    require_role(principal, "operator", "admin")
    control_session = require_control(request.cookies.get(CONTROL_COOKIE_NAME), username)
    override = bool(body.get("override", False))
    if override:
        require_role(principal, "admin")
    result = rmc_service.acquire_lock(device_id, principal.name, client_id, operator_name, admin_override=override)
    result["control_expires_at"] = refresh_control_cookie(response, control_session, request)
    return result


@router.delete("/api/devices/{device_id}/lock", dependencies=[Depends(_rmc), Depends(_device_access)])
def release_rmc_lock(device_id: str, override: bool = False, client_id: str = Header(..., alias="X-Client-Id"), principal: Principal = Depends(_rmc_principal)):
    require_role(principal, "operator", "admin")
    if override:
        require_role(principal, "admin")
    return rmc_service.release_lock(device_id, principal.name, client_id, admin_override=override)


@router.post("/api/devices/{device_id}/lock/request-release", dependencies=[Depends(_rmc), Depends(_device_access)])
def request_rmc_lock_release(
    device_id: str,
    operator_name: str = Header(..., alias="X-Operator-Name"),
    principal: Principal = Depends(_rmc_principal),
):
    require_role(principal, "operator", "admin")
    return rmc_service.request_release(device_id, principal.name, operator_name)


@router.post("/api/devices/{device_id}/lock/heartbeat", dependencies=[Depends(_rmc), Depends(_device_access)])
def touch_rmc_lock(
    device_id: str,
    request: Request,
    response: Response,
    client_id: str = Header(..., alias="X-Client-Id"),
    operator_name: str = Header(..., alias="X-Operator-Name"),
    username: str = Depends(require_auth),
    principal: Principal = Depends(_rmc_principal),
):
    require_role(principal, "operator", "admin")
    control_session = require_control(request.cookies.get(CONTROL_COOKIE_NAME), username)
    result = rmc_service.touch_lock(device_id, principal.name, client_id, operator_name)
    result["control_expires_at"] = refresh_control_cookie(response, control_session, request)
    return result


@router.get("/api/devices/{device_id}/lock", dependencies=[Depends(_machine_dashboard), Depends(_device_access)])
def get_rmc_lock(device_id: str, principal: Principal = Depends(_rmc_principal)):
    return rmc_service.get_lock(device_id) or {"device_id": device_id, "issued_by": None, "client_id": None, "operator_name": None}


# ---------------------------------------------------------------------------
# RMC Server File Registry & Transfer Endpoints (Phase 6A)
# ---------------------------------------------------------------------------

@router.post("/api/rmc/files", dependencies=[Depends(_rmc)])
async def upload_rmc_file(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    username: str = Depends(require_auth),
    principal: Principal = Depends(_rmc_principal),
):
    require_role(principal, "operator", "admin")
    control_session = require_control(request.cookies.get(CONTROL_COOKIE_NAME), username)
    result = await save_uploaded_file(file, principal.name, current_user(request).company_id)
    result["control_expires_at"] = refresh_control_cookie(response, control_session, request)
    return result


@router.get("/api/rmc/files", dependencies=[Depends(_rmc)])
def list_rmc_files(request: Request, principal: Principal = Depends(_rmc_principal)):
    user = current_user(request)
    if user.is_internal:
        return db.list_rmc_server_files()
    return db.list_rmc_server_files(user.company_id) if user.company_id is not None else []


def _visible_rmc_file(file_id: str, request: Request) -> dict | None:
    """The file record, or None if it is missing or belongs to another company."""
    record = db.get_rmc_server_file(file_id)
    user = current_user(request)
    if record is None or user.is_internal:
        return record
    return record if user.company_id is not None and record["company_id"] == user.company_id else None


@router.delete("/api/rmc/files/{file_id}", dependencies=[Depends(_rmc)])
def delete_rmc_file(file_id: str, request: Request, principal: Principal = Depends(_rmc_principal)):
    require_role(principal, "operator", "admin")
    file_record = _visible_rmc_file(file_id, request)
    if not file_record:
        raise HTTPException(
            status_code=404,
            detail={"reason_code": "FILE_NOT_FOUND", "message": "File not found"},
        )
    if principal.role != "admin" and principal.name != file_record["uploaded_by"]:
        raise HTTPException(
            status_code=403,
            detail={"reason_code": "TRANSFER_DENIED", "message": "Only admin or uploader may delete file"},
        )
    if db.is_rmc_file_in_flight(file_id):
        raise HTTPException(
            status_code=409,
            detail={"reason_code": "INVALID_STATE", "message": "File is referenced by an in-flight command"},
        )
    disk_path = db.RMC_FILES_DIR / file_record["stored_name"]
    disk_path.unlink(missing_ok=True)
    db.delete_rmc_server_file(file_id)
    return {"deleted": file_id}


@router.get("/api/rmc/files/{file_id}/download")
def download_rmc_file(
    file_id: str,
    token: str = Query(...),
    device_id: str | None = Query(default=None),
):
    require_transfer_ready()
    valid, tok_dev_or_reason = verify_download_token(file_id, token, device_id)
    if not valid:
        raise HTTPException(
            status_code=403,
            detail={"reason_code": "TRANSFER_DENIED", "message": tok_dev_or_reason},
        )
    file_record = db.get_rmc_server_file(file_id)
    if not file_record:
        raise HTTPException(
            status_code=404,
            detail={"reason_code": "FILE_NOT_FOUND", "message": "File not found"},
        )
    disk_path = db.RMC_FILES_DIR / file_record["stored_name"]
    if not disk_path.is_file():
        raise HTTPException(
            status_code=404,
            detail={"reason_code": "FILE_NOT_FOUND", "message": "Physical file missing from disk"},
        )
    if disk_path.stat().st_size != file_record["size"]:
        raise HTTPException(
            status_code=500,
            detail={"reason_code": "FILE_CHANGED", "message": "Physical file size mismatch"},
        )
    return FileResponse(
        path=disk_path,
        filename=file_record["display_name"],
        media_type="application/octet-stream",
    )


