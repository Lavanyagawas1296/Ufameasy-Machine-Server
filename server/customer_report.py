"""Usage report for the customer dashboard: how the machine was used in a period.

Everything is derived from what UFAMeasy already writes to its telemetry log:
execution_state changes, machine connection changes, PrintJobEvent rows and
RoleChangedEvent rows (UFAMeasy sign-ins). Nothing here writes data.
"""

from __future__ import annotations

import csv
import io
import json
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Iterator

from server import customer_config as config
from server import customer_stats as stats
from server.state_store import state

RUNNING, PAUSED, IDLE, OFF = "running", "paused", "idle", "off"
STATES = (RUNNING, PAUSED, IDLE, OFF)
_EXECUTION_STATES = {
    "running": RUNNING,
    "paused": PAUSED,
    "waiting": PAUSED,      # held at an M0 / M1 program pause
    "idle": IDLE,
    "stopped": IDLE,
    "completed": IDLE,
}
_EARLY_END = {"stopped", "aborted", "failed"}


class InvalidPeriod(ValueError):
    """The requested period is not a valid date range."""


def parse_period(from_value: str | None, to_value: str | None, *, today: date) -> tuple[date, date]:
    """Inclusive local dates. Defaults to this week (Monday to today)."""
    if not from_value and not to_value:
        return today - timedelta(days=today.weekday()), today
    try:
        start = date.fromisoformat(str(from_value))
        end = date.fromisoformat(str(to_value))
    except ValueError:
        raise InvalidPeriod("dates must be YYYY-MM-DD") from None
    if end < start:
        raise InvalidPeriod("the end date is before the start date")
    if (end - start).days + 1 > config.report_max_days():
        raise InvalidPeriod("the period is too long")
    if start.year < 2000 or end > today + timedelta(days=1):
        raise InvalidPeriod("the period is outside the available data")
    return start, end


def local_today(now: datetime | None = None) -> date:
    now_utc = stats._as_utc(now or datetime.now(timezone.utc))
    return now_utc.astimezone(stats._telemetry_timezone()).date()


# -- machine state timeline ---------------------------------------------------

def _effective_state(connection: str | None, execution: str | None) -> str:
    if connection is not None and connection != "connected":
        return OFF
    if execution in _EXECUTION_STATES:
        return _EXECUTION_STATES[execution]
    return IDLE if connection == "connected" else OFF


def state_intervals(
    start: datetime, end: datetime, gaps: list[stats.DataGap] | None = None,
) -> list[tuple[datetime, datetime, str]]:
    """Machine state from ``start`` to ``end`` (UTC) as merged (from, to, state) intervals.

    A state lasts until the next reported change. Time before the first report,
    and time while UFAMeasy is not connected to the machine, counts as off. So
    does time without machine data (*gaps*): the last state before it must not
    go on counting as run time, and is not known afterwards either.
    """
    changes: list[tuple[datetime, int, str, str]] = []
    for off, _on in gaps or ():
        changes.append((off, sys.maxsize, "no data", ""))
    for timestamp, event_id, value in stats._state_change_values("execution_state"):
        changes.append((timestamp, event_id, "execution", str(value or "").strip().lower()))
    for timestamp, event_id, value in stats._connection_state_values():
        changes.append((timestamp, event_id, "connection", value))
    changes.sort(key=lambda item: (item[0], item[1]))

    connection: str | None = None
    execution: str | None = None
    intervals: list[tuple[datetime, datetime, str]] = []
    cursor = start
    for timestamp, _event_id, kind, value in changes:
        if timestamp >= end:
            break
        if timestamp > cursor:
            intervals.append((cursor, timestamp, _effective_state(connection, execution)))
            cursor = timestamp
        if kind == "no data":
            connection = execution = None
        elif kind == "connection":
            connection = value
        else:
            execution = value
    if end > cursor:
        intervals.append((cursor, end, _effective_state(connection, execution)))

    merged: list[tuple[datetime, datetime, str]] = []
    for item in intervals:
        if merged and merged[-1][2] == item[2] and merged[-1][1] == item[0]:
            merged[-1] = (merged[-1][0], item[1], item[2])
        else:
            merged.append(item)
    return merged


def _clip(intervals, start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime, str]]:
    for left, right, name in intervals:
        lo, hi = max(left, start), min(right, end)
        if hi > lo:
            yield lo, hi, name


def _seconds_by_state(intervals, start: datetime, end: datetime) -> dict[str, float]:
    totals = {name: 0.0 for name in STATES}
    for lo, hi, name in _clip(intervals, start, end):
        totals[name] += (hi - lo).total_seconds()
    return totals


# -- report --------------------------------------------------------------------

def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _live_progress(device_id: str) -> float | None:
    try:
        value = state.get_parameters(device_id).get("progress_pct")
    except Exception:
        return None
    number = stats._number(value)
    return min(100.0, number) if number is not None else None


def _job_view(run: dict[str, Any], show_operator: bool, available: dict[str, bool]) -> dict[str, Any]:
    name = run["file_name"]
    display = stats._history_display_name(name)
    if name and name not in available:
        available[name] = stats._available_gcode_file(name) is not None
    view = {
        "started_at": stats.iso_utc(run["started_at"]),
        "ended_at": stats.iso_utc(run["ended_at"]),
        "run_seconds": run["run_seconds"],
        "file_name": name if display != "No file name" else "",
        "display_name": display,
        "result": run["status"],
        "reason": run["reason"],
        "available": bool(name) and available.get(name, False),
    }
    if show_operator:
        view["operator"] = run["operator"]
    return view


def _segment_operator(
    lo: datetime,
    hi: datetime,
    state_name: str,
    runs: list[dict[str, Any]],
    observed_end: datetime,
) -> str:
    """Operator of the job active during [lo, hi), or UNKNOWN_OPERATOR ('—')."""
    if state_name not in {RUNNING, PAUSED}:
        return stats.UNKNOWN_OPERATOR
    matching = [
        run for run in runs
        if run["started_at"] < hi and (run["ended_at"] or observed_end) > lo
    ]
    if not matching:
        return stats.UNKNOWN_OPERATOR
    latest = max(matching, key=lambda run: run["started_at"])
    return latest["operator"]


def _run_view(
    run: dict[str, Any],
    show_operator: bool,
    available: dict[str, bool],
    running_run: dict[str, Any] | None,
    current_state: str | None,
) -> dict[str, Any]:
    view = _job_view(run, show_operator, available)
    if run is running_run:
        # An open job remains active while the controller is paused. Keep
        # this row aligned with the live-state banner.
        view["result"] = current_state
    elif run["status"] == "open":
        view["result"] = "unrecorded"
    return view


def usage_report(device_id: str, start_day: date, end_day: date, *, now: datetime | None = None) -> dict[str, Any]:
    now_utc = stats._as_utc(now or datetime.now(timezone.utc))
    tz = stats._telemetry_timezone()
    shift_start, shift_end = config.shift_window()

    period_start = datetime.combine(start_day, dtime.min, tzinfo=tz).astimezone(timezone.utc)
    period_end = datetime.combine(end_day + timedelta(days=1), dtime.min, tzinfo=tz).astimezone(timezone.utc)
    observed_end = min(period_end, now_utc)
    gaps = stats.data_gaps()
    intervals = state_intervals(period_start, max(period_start, observed_end), gaps)

    runs = stats._job_runs()
    period_runs = [run for run in runs if period_start <= run["started_at"] < period_end]
    show_operator = config.show_operator() or any(
        run["operator"] != stats.UNKNOWN_OPERATOR for run in period_runs
    )
    open_runs = [run for run in runs if run["status"] == "open"]
    current_state = intervals[-1][2] if intervals and observed_end == now_utc else None
    running_run = None
    if open_runs and current_state in {RUNNING, PAUSED}:
        running_run = max(open_runs, key=lambda run: run["started_at"])

    # Days and the shift-hours timeline
    days: list[dict[str, Any]] = []
    shift_total = 0.0
    shift_run = 0.0
    failed_ends = [run["ended_at"] for run in runs if run["status"] == "failed" and run["ended_at"]]
    day = start_day
    while day <= end_day:
        day_start = datetime.combine(day, dtime.min, tzinfo=tz).astimezone(timezone.utc)
        day_end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=tz).astimezone(timezone.utc)
        s_start = day_start + timedelta(minutes=shift_start)
        s_end = day_start + timedelta(minutes=shift_end)
        s_len = (s_end - s_start).total_seconds()
        s_observed = min(s_end, now_utc)
        segments = []
        for lo, hi, name in _clip(intervals, s_start, s_observed):
            segments.append({
                "state": name,
                "left": round((lo - s_start).total_seconds() / s_len, 5),
                "width": round((hi - lo).total_seconds() / s_len, 5),
                "from": stats.iso_utc(lo),
                "to": stats.iso_utc(hi),
                "operator": _segment_operator(lo, hi, name, runs, observed_end),
            })
        faults = [
            round((ended - s_start).total_seconds() / s_len, 5)
            for ended in failed_ends
            if s_start <= ended < s_end
        ]
        totals = _seconds_by_state(intervals, day_start, min(day_end, now_utc))
        if s_observed > s_start:
            shift_total += (s_observed - s_start).total_seconds()
            shift_run += _seconds_by_state(intervals, s_start, s_observed)[RUNNING]
        days.append({
            "date": day.isoformat(),
            "is_today": day_start <= now_utc < day_end,
            "is_future": day_start > now_utc,
            "segments": segments,
            "faults": faults,
            **{f"{name}_seconds": round(totals[name]) for name in STATES},
        })
        day += timedelta(days=1)

    totals = _seconds_by_state(intervals, period_start, observed_end)

    # Job history is one row per file. Each row uses the newest attempt's
    # details and aggregates the selected period's frequency and completed run
    # time for that file.
    period_runs.sort(key=lambda run: run["started_at"], reverse=True)
    available: dict[str, bool] = {}
    job_groups: dict[str, dict[str, Any]] = {}
    for run in period_runs:
        display = stats._history_display_name(run["file_name"])
        group = job_groups.setdefault(display.casefold(), {
            "display_name": display,
            "file_name": run["file_name"] if display != "No file name" else "",
            "latest": run,
            "frequency": 0,
            "total_run_seconds": 0.0,
        })
        group["frequency"] += 1
        group["total_run_seconds"] += run["run_seconds"] or 0.0

    all_runs = [
        _run_view(run, show_operator, available, running_run, current_state)
        for run in period_runs
    ]

    jobs = []
    for group in list(job_groups.values())[: config.REPORT_MAX_JOBS]:
        run = group["latest"]
        view = _run_view(run, show_operator, available, running_run, current_state)
        view["frequency"] = group["frequency"]
        view["total_run_seconds"] = round(group["total_run_seconds"])
        jobs.append(view)

    closed = [run for run in period_runs if run["status"] in stats._JOB_END_STATUSES]
    summary = {
        "count": len(closed),
        "completed": sum(run["status"] == "completed" for run in closed),
        "stopped_early": sum(run["status"] in _EARLY_END for run in closed),
        "faults": sum(run["status"] == "failed" for run in closed),
        "not_closed": len(period_runs) - len(closed),
    }

    # Files: grouped by the reported file name (UFAMeasy does not report the folder yet)
    groups: dict[str, dict[str, Any]] = {}
    for run in period_runs:
        if run["status"] not in stats._JOB_END_STATUSES:
            continue
        display = stats._history_display_name(run["file_name"])
        group = groups.setdefault(display.casefold(), {
            "file_name": run["file_name"] if display != "No file name" else "",
            "display_name": display,
            "runs": 0, "done": 0, "stopped": 0, "total_seconds": 0.0, "last_run": run["started_at"],
        })
        group["runs"] += 1
        group["done"] += run["status"] == "completed"
        group["stopped"] += run["status"] in _EARLY_END
        group["total_seconds"] += run["run_seconds"] or 0.0
        group["last_run"] = max(group["last_run"], run["started_at"])
    files = []
    for group in sorted(groups.values(), key=lambda g: (-g["runs"], -g["total_seconds"], g["display_name"].casefold())):
        name = group["file_name"]
        if name and name not in available:
            available[name] = stats._available_gcode_file(name) is not None
        files.append({
            "file_name": name,
            "display_name": group["display_name"],
            "runs": group["runs"],
            "done": group["done"],
            "stopped": group["stopped"],
            "total_seconds": round(group["total_seconds"]),
            "avg_seconds": round(group["total_seconds"] / group["runs"]) if group["runs"] else None,
            "available": bool(name) and available.get(name, False),
        })

    running_now = None
    if running_run is not None:
        progress = _live_progress(device_id)
        total_lines = running_run["total_lines"]
        running_now = {
            "file_name": running_run["file_name"],
            "display_name": stats._history_display_name(running_run["file_name"]),
            "state": current_state,
            "started_at": stats.iso_utc(running_run["started_at"]),
            "seconds_so_far": round(max(0.0, (now_utc - running_run["started_at"]).total_seconds())),
            "progress_pct": progress,
            "total_lines": total_lines,
            "approx_line": round(progress * total_lines / 100) if progress is not None and total_lines else None,
            "operator": running_run["operator"],
        }

    return {
        "generated_at": stats.iso_utc(now_utc),
        "last_data_at": stats.iso_utc(stats.last_data_at()),
        "data_note": stats.data_note(gaps, period_start, observed_end, "Report"),
        "device_id": device_id,
        "machine_label": config.machine_label(device_id),
        "timezone": config.TELEMETRY_TZ,
        "period": {"from": start_day.isoformat(), "to": end_day.isoformat(), "days": len(days)},
        "max_period_days": config.report_max_days(),
        "shift": {"start": _hhmm(shift_start), "end": _hhmm(shift_end)},
        "operator_visible": show_operator,
        "running_now": running_now,
        "totals": {
            **{f"{name}_seconds": round(totals[name]) for name in STATES},
            "shift_run_seconds": round(shift_run),
            "shift_seconds": round(shift_total),
            "utilisation_pct": round(100 * shift_run / shift_total, 1) if shift_total else None,
        },
        "jobs_summary": summary,
        "days": days,
        "jobs": jobs,
        "runs": all_runs,
        "job_file_count": len(job_groups),
        "job_total_run_seconds": round(sum(group["total_run_seconds"] for group in job_groups.values())),
        "jobs_truncated": len(job_groups) > len(jobs),
        "files": files,
        "signins": ufameasy_signins(period_start, period_end, show_operator),
        "production": production_report(period_start, period_end, show_operator),
    }


_OPEN_STATUSES = {"started", "resumed"}


def _text(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, (str, int, float)) else ""


def production_report(start: datetime, end: datetime, show_operator: bool) -> dict[str, Any]:
    """Parts (hardening entries) per mould, exactly as UFAMeasy reports them.

    UFAMeasy puts a ``details.production`` block on every PrintJobEvent. It decides
    what one part is: all files of one part share a ``record_id``, and the one
    event that added +1 to the mould's count has ``counted: true``. We only show
    that; we never count parts ourselves. A part is in the period when its
    counted event is. Events without a production block (older UFAMeasy) are ignored.
    """
    events = stats._print_events()
    latest_event_id = events[-1][1] if events else None
    records: dict[str, dict[str, Any]] = {}
    file_changes = stats._state_change_values("current_file")
    file_index, current_file = 0, ""
    for timestamp, event_id, _session, payload in events:
        while file_index < len(file_changes) and file_changes[file_index][:2] <= (timestamp, event_id):
            value = file_changes[file_index][2]
            current_file = stats.file_basename(value) if isinstance(value, str) and value.strip() else ""
            file_index += 1
        details = payload.get("details")
        prod = details.get("production") if isinstance(details, dict) else None
        if not isinstance(prod, dict):
            continue
        record_id = _text(prod.get("record_id"))
        if not record_id:
            continue
        record = records.setdefault(record_id, {"mould": "", "counted": None, "runs": {}})
        record["mould"] = _text(prod.get("mould")) or record["mould"]
        if prod.get("counted") is True:
            record["counted"] = (timestamp, prod.get("count_number"), payload)
        elif str(payload.get("status") or "").lower() == "completed" and "first_completed" not in record:
            # Fallback when the event that carried counted=true never arrived
            # (e.g. sent by an older UFAMeasy): UFAMeasy counts an entry on its
            # first completed file, so use that.
            record["first_completed"] = (timestamp, None, payload)
        run_id = _text(prod.get("run_id")) or f"event:{event_id}"
        run = record["runs"].setdefault(run_id, {"events": [], "label": ""})
        face, edge = _text(prod.get("face")), _text(prod.get("edge"))
        label = " / ".join(part for part in (face, edge) if part)
        run["label"] = label or run["label"]
        run["face"] = face or run.get("face", "")
        run["edge"] = edge or run.get("edge", "")
        run["cavity"] = run.get("cavity") or any(
            "cavity" in _text(value).casefold() for value in (prod.get("cavity"), face, edge, prod.get("type")))
        run["file"] = run.get("file") or stats._real_file_name(current_file, payload)
        run["events"].append((event_id, str(payload.get("status") or "").lower(), payload, prod))

    moulds: dict[str, dict[str, Any]] = {}
    for record_id, record in records.items():
        if record["counted"] is None:
            record["counted"] = record.get("first_completed")
        if record["counted"] is None:
            continue
        counted_at, count_number, counted_payload = record["counted"]
        if not start <= counted_at < end:
            continue
        files = []
        for run in record["runs"].values():
            last_id, last_status, last_payload, last_prod = run["events"][-1]
            if last_status in _OPEN_STATUSES:
                result = "running" if last_id == latest_event_id else "open"
            else:
                result = last_status or "open"
            earlier = [
                {"status": status, "reason": _text(prod.get("machine_reason")) or None}
                for event_id, status, _payload, prod in run["events"]
                if status in ("failed", "stopped", "aborted") and event_id != last_id
            ]
            seconds = stats._number(last_payload.get("elapsed_seconds"))
            files.append({
                "face": run.get("face") or None,
                "edge": run.get("edge") or None,
                "cavity": bool(run.get("cavity")),
                "label": run["label"] or run["file"] or "No file name",
                "file_name": run["file"],
                "result": result,
                "reason": _text(last_prod.get("machine_reason")) or None,
                "run_seconds": round(seconds) if seconds is not None else None,
                "tries": max(1, sum(status == "started" for _id, status, _p, _pr in run["events"])),
                "earlier": earlier,
            })
        results = {file["result"] for file in files}
        if results == {"completed"}:
            state_name = "complete"
        elif results & {"running", "paused"}:
            state_name = "in_progress"
        else:
            state_name = "partial"
        mould_name = record["mould"] or "Unknown mould"
        operator = stats._job_operator(counted_payload) if show_operator else stats.UNKNOWN_OPERATOR
        mould = moulds.setdefault(mould_name.casefold(), {"mould": mould_name, "parts": 0, "entries": []})
        mould["parts"] += 1
        # What this entry hardened, from its completed files: a file with an
        # edge hardened that edge, one with only a face hardened that face.
        done = [f for f in files if f["result"] == "completed"]
        mould["entries"].append({
            "faces": len({f["face"].casefold() for f in done if f["face"] and not f["edge"] and not f["cavity"]}),
            "edges": len({(f["face"] or "").casefold() + "/" + f["edge"].casefold()
                          for f in done if f["edge"] and not f["cavity"]}),
            "cavity": sum(1 for f in done if f["cavity"]),
            "run_seconds": round(sum(f["run_seconds"] or 0 for f in files)),
            "record_id": record_id,
            "count_number": count_number if isinstance(count_number, int) else None,
            "counted_at": stats.iso_utc(counted_at),
            "operator": operator,
            "state": state_name,
            "files": files,
        })

    for mould in moulds.values():
        mould["entries"].sort(key=lambda entry: entry["counted_at"], reverse=True)
    ordered = sorted(moulds.values(), key=lambda m: (-m["parts"], m["mould"].casefold()))
    return {"parts": sum(m["parts"] for m in ordered), "moulds": ordered}


def ufameasy_signins(start: datetime, end: datetime, show_operator: bool, limit: int = 50) -> list[dict[str, Any]]:
    """UFAMeasy sign-ins from RoleChangedEvent rows, newest first.

    UFAMeasy writes this event only when the role changes, so a sign-in that keeps
    the same role (for example Operator after Operator) is not in the data.
    """
    rows = stats._read_rows(
        "SELECT id, timestamp, payload FROM telemetry_events WHERE event_type = ?",
        ("RoleChangedEvent",),
    )
    items: list[tuple[datetime, int, dict[str, Any]]] = []
    for row in rows:
        timestamp = stats.parse_telemetry_timestamp(row["timestamp"])
        if timestamp is None or not start <= timestamp < end:
            continue
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        item: dict[str, Any] = {
            "time": stats.iso_utc(timestamp),
            "role": stats.redact_message(payload.get("new_role"), "Unknown")[:40],
        }
        if show_operator:
            item["name"] = stats._legacy_user_name(payload.get("user")) or stats.UNKNOWN_OPERATOR
        items.append((timestamp, int(row["id"]), item))
    items.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [entry[2] for entry in items[:limit]]


def _format_local(value: str | None, fmt: str) -> str:
    parsed = stats.parse_server_timestamp(value)
    return parsed.astimezone(stats._telemetry_timezone()).strftime(fmt) if parsed else ""


_RESULT_LABELS = {
    "completed": "Completed",
    "stopped": "Stopped early",
    "aborted": "Stopped early",
    "failed": "Stopped by fault",
    "running": "Running",
    "paused": "Paused",
    "unrecorded": "No end recorded",
    "open": "No end recorded",
}


def jobs_csv(report: dict[str, Any]) -> Iterator[str]:
    """Every job run in the period as CSV rows (no cap; operator column when turned on)."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")

    def flush() -> str:
        value = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return value

    header = ["date", "start_ist", "end_ist", "run_minutes", "file", "result", "reason"]
    if report["operator_visible"]:
        header.insert(1, "operator")
    writer.writerow(header)
    yield flush()
    rows = report.get("runs")
    if rows is None:
        rows = report.get("jobs", ())
    for run in rows:
        run_seconds = run.get("run_seconds")
        if run_seconds is None:
            run_seconds = run.get("total_run_seconds")
        row = [
            _format_local(run["started_at"], "%Y-%m-%d"),
            _format_local(run["started_at"], "%H:%M"),
            _format_local(run["ended_at"], "%H:%M"),
            f"{run_seconds / 60:.1f}" if isinstance(run_seconds, (int, float)) else "",
            run["display_name"],
            _RESULT_LABELS.get(run["result"], run["result"]),
            run["reason"],
        ]
        if report["operator_visible"]:
            row.insert(1, run.get("operator") or stats.UNKNOWN_OPERATOR)
        writer.writerow([_csv_safe(value) for value in row])
        yield flush()
    if report.get("data_note"):
        writer.writerow([f"Note: {report['data_note']}"])
        yield flush()


def _csv_safe(value: object) -> str:
    """Stop spreadsheet formula injection from file names or reasons."""
    text = str(value)
    return "'" + text if text[:1] in {"=", "+", "-", "@", "\t", "\r"} else text
