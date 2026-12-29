"""Authenticated, read-only customer API routes."""

from __future__ import annotations

import csv
import functools
import gzip
import hashlib
import io
import json
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from server import customer_config as config
from server import customer_report, customer_report_pdf, customer_stats
from server import db, security
from server.security import VIEW_CUSTOMER_DASHBOARD, CurrentUser, user_from_request


router = APIRouter(prefix="/api/customer", tags=["customer"])
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_RATE_LOCK = Lock()
_FILE_NAME_RE = re.compile(r"^[\w.\- ]{1,120}$")
_MAX_GCODE_VIEW_LINES = 500
_MAX_LOG_DOWNLOAD_ROWS = 50_000


def reset_rate_limits() -> None:
    """Clear in-memory buckets for tests."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def _generic_error(status_code: int, code: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=code)


def _customer_user(request: Request) -> CurrentUser:
    user = user_from_request(request)
    if user is None:
        raise _generic_error(401, "authentication_required")
    if not user.has(VIEW_CUSTOMER_DASHBOARD):
        raise _generic_error(403, "not_authorized")
    return user


def customer_dashboard_company_ids() -> list[int]:
    """Organisations whose users have the PGP dashboard (alone or with the main one)."""
    return [c["company_id"] for c in db.list_companies()
            if security.company_dashboards(c["name"], c.get("dashboards")) in ("customer", "both")]


def _visible_device_ids(user: CurrentUser) -> list[str] | None:
    """Machines this account can pick, never a disabled or suspended one.

    Staff get every machine, the most recently reporting first (None: no
    machine is registered yet). Customers get their organisation's.
    """
    hidden = db.hidden_device_ids()
    allowed = user.allowed_device_ids()
    if allowed is None:
        rows = [r for r in db.list_company_devices(None) if r["device_id"] not in hidden]
        rows.sort(key=lambda r: r.get("last_seen") or "", reverse=True)
        return [r["device_id"] for r in rows] or None
    return [d for d in allowed if d not in hidden]


def resolve_customer_device(user: CurrentUser, requested: str | None = None) -> str | None:
    """The machine a customer-dashboard request is about.

    Customers only ever get a machine of their own company, and staff one of the
    dashboard company's (default: UFAM_CUSTOMER_DEVICE_ID, else the first).
    """
    allowed = _visible_device_ids(user)
    requested = (requested or "").strip() or None
    if requested:
        if allowed is not None and requested not in allowed:
            raise _generic_error(404, "not_found")
        if allowed is None and not db.device_exists(requested) and requested != config.CUSTOMER_DEVICE_ID:
            raise _generic_error(404, "not_found")
        return requested
    if allowed is not None:
        if config.CUSTOMER_DEVICE_ID in allowed and user.is_internal:
            return config.CUSTOMER_DEVICE_ID
        return allowed[0] if allowed else None
    if config.CUSTOMER_DEVICE_ID:
        return config.CUSTOMER_DEVICE_ID
    devices = db.list_devices()
    return devices[0]["device_id"] if devices else None


def _rate_limit(request: Request) -> None:
    client_ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[client_ip]
        while bucket and now - bucket[0] >= 60:
            bucket.popleft()
        if len(bucket) >= config.RATE_LIMIT_PER_MIN:
            raise HTTPException(status_code=429, detail="rate_limited", headers={"Retry-After": "60"})
        bucket.append(now)


def _require_access(
    request: Request,
    user: CurrentUser = Depends(_customer_user),
) -> str:
    _rate_limit(request)
    device_id = resolve_customer_device(user, request.query_params.get("device_id"))
    if not device_id:
        raise _generic_error(503, "customer_device_not_configured")
    return device_id


def _scoped(func):
    """Run a customer endpoint with telemetry limited to its machine."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with customer_stats.device_scope(kwargs.get("customer_device_id")):
            return func(*args, **kwargs)

    return wrapper


def _security_headers() -> dict[str, str]:
    return {
        "Cache-Control": "private, max-age=0",
        "Content-Security-Policy": "default-src 'none'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def _matches_etag(value: str | None, etag: str) -> bool:
    if not value:
        return False
    return value.strip() == "*" or etag in {item.strip() for item in value.split(",")}


def _json_response(
    payload: Any,
    request: Request,
    if_none_match: str | None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> Response:
    content = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    etag = '"' + hashlib.sha256(content).hexdigest() + '"'
    headers = _security_headers()
    headers["ETag"] = etag
    if extra_headers:
        headers.update(extra_headers)
    if _matches_etag(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    if len(content) > config.GZIP_MIN_SIZE and "gzip" in request.headers.get("accept-encoding", "").lower():
        content = gzip.compress(content)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
    return Response(content=content, media_type="application/json", headers=headers)


def _invalid() -> HTTPException:
    return _generic_error(400, "invalid_request")


def _normalized_log_severity(value: str | None) -> str | tuple[str, str] | None:
    """Accept the UI's combined warning/error filter without widening access."""
    if value is None or not value.strip():
        return None
    normalized = value.upper()
    if normalized == "WARNINGS_ERRORS":
        return ("WARNING", "ERROR")
    if normalized not in config.LOG_SEVERITIES:
        raise _invalid()
    return normalized


def _file_not_available() -> HTTPException:
    return _generic_error(404, "file_not_available")


def _validated_file_name(value: str | None) -> str:
    if not isinstance(value, str) or not _FILE_NAME_RE.fullmatch(value) or value in {".", ".."}:
        raise _invalid()
    return value


def _attachment_headers(file_name: str) -> dict[str, str]:
    headers = _security_headers()
    headers["Cache-Control"] = "no-store"
    headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(file_name, safe='')}"
    return headers


def _parse_iso_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise _invalid() from None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _logs_range(start_value: str | None, end_value: str | None) -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)
    retention_start = now - timedelta(days=config.LOG_RETENTION_DAYS)
    start = _parse_iso_date(start_value) or retention_start
    end = _parse_iso_date(end_value) or now
    start = max(start, retention_start)
    end = min(end, now)
    if start > end:
        raise _invalid()
    return start, end


@router.get("/machines")
def list_machines(
    request: Request,
    user: CurrentUser = Depends(_customer_user),
) -> Response:
    """Machines this account may view, for the dashboard's machine picker.

    Customers get their own company's machines; internal staff get the
    dashboard company's. A machine that has never reported is returned with
    ``status: "provisioned"`` so the dashboard can show it as waiting instead of
    hiding it.
    """
    _rate_limit(request)
    allowed = _visible_device_ids(user)
    rows = db.list_company_devices(None if user.is_internal else user.company_id)
    if allowed is not None:
        permitted = set(allowed)
        rows = [r for r in rows if r["device_id"] in permitted]
    selected = resolve_customer_device(user, request.query_params.get("device_id"))
    machines = [
        {
            "device_id": r["device_id"],
            "name": r.get("name") or r["device_id"],
            "last_seen": r.get("last_seen"),
            "status": "active" if r.get("last_seen") else "provisioned",
        }
        for r in rows
    ]
    return _json_response({"machines": machines, "selected": selected}, request, None)


@router.get("/overview")
@_scoped
def get_overview(
    request: Request,
    window: str = config.DEFAULT_WINDOW,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    customer_device_id: str = Depends(_require_access),
):
    if window not in config.WINDOWS:
        raise _invalid()
    try:
        data = customer_stats.overview(customer_device_id, window)
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    return _json_response(data, request, if_none_match)


def _log_data_state(device_id: str, start: datetime, end: datetime) -> tuple[str | None, str | None]:
    """(note about missing machine data, time of the last machine data) for the Logs page."""
    try:
        gaps, last_data = customer_stats.cached_query(
            device_id, "data_state", (), lambda: (customer_stats.data_gaps(), customer_stats.last_data_at()),
        )
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    note = customer_stats.data_note(gaps, start, min(end, datetime.now(timezone.utc)), "This list")
    return note, customer_stats.iso_utc(last_data)


@router.get("/logs")
@_scoped
def get_logs(
    request: Request,
    severity: str | None = None,
    from_value: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    _customer_device_id: str = Depends(_require_access),
):
    normalized_severity = _normalized_log_severity(severity)
    try:
        page_limit = config.LOG_PAGE_DEFAULT if limit is None else int(limit)
    except (TypeError, ValueError):
        raise _invalid() from None
    if not 1 <= page_limit <= config.LOG_PAGE_MAX:
        raise _invalid()
    cursor_value = None
    if cursor is not None:
        cursor_value = customer_stats.decode_cursor(cursor)
        if cursor_value is None:
            raise _invalid()
    start, end = _logs_range(from_value, to)
    from_norm = customer_stats.iso_utc(_parse_iso_date(from_value)) if from_value is not None else None
    to_norm = customer_stats.iso_utc(_parse_iso_date(to)) if to is not None else None
    cursor_norm = (
        (customer_stats.iso_utc(cursor_value[0]), cursor_value[1]) if cursor_value is not None else None
    )
    try:
        records, next_cursor = customer_stats.cached_query(
            _customer_device_id,
            "logs",
            (normalized_severity, from_norm, to_norm, cursor_norm, page_limit),
            lambda: customer_stats.customer_logs(
                severity=normalized_severity,
                start=start,
                end=end,
                cursor=cursor_value,
                limit=page_limit,
            ),
        )
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    note, last_data = _log_data_state(_customer_device_id, start, end)
    # Always sent, also empty: a 304 answer must be able to clear an old note.
    headers = {"X-Data-Note": note or "", "X-Last-Data": last_data or ""}
    if next_cursor:
        headers["X-Next-Cursor"] = next_cursor
    return _json_response(records, request, if_none_match, extra_headers=headers)


@router.get("/history")
@_scoped
def get_history(
    request: Request,
    window: str = config.DEFAULT_WINDOW,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    customer_device_id: str = Depends(_require_access),
):
    if window not in {*config.WINDOWS, "all"}:
        raise _invalid()
    try:
        history = customer_stats.cached_query(
            customer_device_id,
            "history",
            (window,),
            lambda: customer_stats.customer_history(customer_device_id, window),
        )
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    return _json_response(history, request, if_none_match)


def _usage_report(customer_device_id: str, from_value: str | None, to_value: str | None) -> dict[str, Any]:
    try:
        start, end = customer_report.parse_period(
            from_value, to_value, today=customer_report.local_today()
        )
        return customer_stats.cached_query(
            customer_device_id,
            "report",
            (start.isoformat(), end.isoformat()),
            lambda: customer_report.usage_report(customer_device_id, start, end),
        )
    except customer_report.InvalidPeriod:
        raise _invalid() from None
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None


@router.get("/report")
@_scoped
def get_report(
    request: Request,
    from_value: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    customer_device_id: str = Depends(_require_access),
):
    report = _usage_report(customer_device_id, from_value, to)
    return _json_response(report, request, if_none_match)


@router.get("/report/jobs.csv")
@_scoped
def download_report_jobs(
    from_value: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    customer_device_id: str = Depends(_require_access),
):
    report = _usage_report(customer_device_id, from_value, to)
    period = report["period"]
    return StreamingResponse(
        customer_report.jobs_csv(report),
        media_type="text/csv; charset=utf-8",
        headers=_attachment_headers(f"usage_jobs_{period['from']}_{period['to']}.csv"),
    )


@router.get("/report/usage.pdf")
@_scoped
def download_report_pdf(
    from_value: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    customer_device_id: str = Depends(_require_access),
):
    """The one-page A4 report as a file (same layout as the page's print view)."""
    report = _usage_report(customer_device_id, from_value, to)
    period = report["period"]
    return Response(
        content=customer_report_pdf.render(report),
        media_type="application/pdf",
        headers=_attachment_headers(f"usage_report_{period['from']}_{period['to']}.pdf"),
    )


@router.get("/files/view")
@_scoped
def view_file(
    request: Request,
    name: str | None = None,
    lines: str | None = None,
    _customer_device_id: str = Depends(_require_access),
):
    file_name = _validated_file_name(name)
    try:
        line_limit = _MAX_GCODE_VIEW_LINES if lines is None else int(lines)
    except (TypeError, ValueError):
        raise _invalid() from None
    if not 1 <= line_limit <= _MAX_GCODE_VIEW_LINES:
        raise _invalid()
    try:
        preview = customer_stats.gcode_preview(file_name, line_limit)
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    if preview is None:
        raise _file_not_available()
    return _json_response(preview, request, None)


@router.get("/files/download")
@_scoped
def download_file(
    name: str | None = None,
    _customer_device_id: str = Depends(_require_access),
):
    file_name = _validated_file_name(name)
    try:
        file_record = customer_stats.customer_gcode_file(file_name)
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    if file_record is None:
        raise _file_not_available()
    display_name, path = file_record
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers=_attachment_headers(display_name),
    )


def _csv_stream(records: list[dict[str, str]], note: str | None = None):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(("time_ist", "severity", "message"))
    yield buffer.getvalue()
    for record in records:
        buffer.seek(0)
        buffer.truncate(0)
        timestamp = customer_stats.parse_server_timestamp(record["time"])
        display_time = record["time"]
        if timestamp is not None:
            display_time = timestamp.astimezone(customer_stats._telemetry_timezone()).strftime(
                "%d %b %Y, %H:%M:%S IST"
            )
        writer.writerow((display_time, record["severity"], record["message"]))
        yield buffer.getvalue()
    if note:
        buffer.seek(0)
        buffer.truncate(0)
        writer.writerow((f"Note: {note}",))
        yield buffer.getvalue()


@router.get("/logs/download")
@_scoped
def download_logs(
    severity: str | None = None,
    from_value: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    _customer_device_id: str = Depends(_require_access),
):
    normalized_severity = _normalized_log_severity(severity)
    start, end = _logs_range(from_value, to)
    try:
        records, _next_cursor = customer_stats.customer_logs(
            severity=normalized_severity,
            start=start,
            end=end,
            cursor=None,
            limit=_MAX_LOG_DOWNLOAD_ROWS,
        )
    except customer_stats.CustomerDataError:
        raise _generic_error(503, "service_unavailable") from None
    records = records[:_MAX_LOG_DOWNLOAD_ROWS]
    filename = "logs_{}_{}.csv".format(
        start.strftime("%Y%m%dT%H%M%SZ"), end.strftime("%Y%m%dT%H%M%SZ")
    )
    return StreamingResponse(
        _csv_stream(records, _log_data_state(_customer_device_id, start, end)[0]),
        media_type="text/csv; charset=utf-8",
        headers=_attachment_headers(filename),
    )
