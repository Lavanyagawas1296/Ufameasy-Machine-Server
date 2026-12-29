"""One-page A4 portrait PDF of the customer usage report, with no third-party dependency.

The layout mirrors the print stylesheet in customer_ui/app.css (same sections,
sizes in millimetres and wording), so "Download PDF" and "Print" give the same
page: header, summary cards, timeline, job history, file frequency,
notes and a sign-off line. Text uses the PDF core fonts (Helvetica).
"""

from __future__ import annotations

import re
import zlib
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from server import customer_stats as stats

PAGE_W, PAGE_H = 210.0, 297.0
MARGIN = 12.0
LEFT, RIGHT = MARGIN, PAGE_W - MARGIN
CONTENT_W = RIGHT - LEFT
FREQ_ROW_HEIGHT = 5.5
MIN_FREQ_ROW_HEIGHT = 3.8
RUN_ROW_HEIGHT = 5.5
MIN_RUN_ROW_HEIGHT = 4.5
TIMELINE_ROW_DAYS = 7          # longer periods are drawn as one bar per day

_PT = 72 / 25.4                # points per millimetre

TEXT = "#1A2433"
MUTED = "#5F6B7C"
BORDER = "#CDD5E0"
RULE = "#E2E7EE"
NAVY = "#17388A"
TRACK_EDGE = "#CBD5E1"
STATE_FILL = {"running": "#16A34A", "paused": "#F59E0B", "idle": "#E2E8F0"}
FAULT = "#DC2626"
TONE = {"good": "#1E7F3E", "warn": "#B35F06", "bad": "#C62828"}
PILL = {
    "completed": ("#E8F6EC", "#1E7F3E"),
    "stopped": ("#FDF1E3", "#A55606"),
    "failed": ("#FCE9E9", "#C62828"),
    "running": ("#E8EEFB", NAVY),
    "paused": ("#FDF1E3", "#A55606"),
    "unrecorded": ("#EEF1F5", MUTED),
}

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Advance widths (1/1000 em) of the core fonts for ASCII 32..126, WinAnsi encoding.
_HELVETICA = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
    556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778,
    722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278,
    278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
)
_HELVETICA_BOLD = (
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
    556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778,
    722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333,
    278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
)
_OTHER_WIDTHS = {"–": 556, "—": 1000, "·": 278, "…": 1000, "÷": 584, "×": 584}

RESULT_VIEW = {
    "completed": ("Completed", "completed"),
    "stopped": ("Stopped early", "stopped"),
    "aborted": ("Stopped early", "stopped"),
    "failed": ("Machine fault", "failed"),
    "running": ("Running", "running"),
    "paused": ("Paused", "paused"),
    "unrecorded": ("No end recorded", "unrecorded"),
    "open": ("No end recorded", "unrecorded"),
}


# -- wording shared with customer_ui/app.js -------------------------------------

def fmt_date(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def fmt_weekday_date(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]} {fmt_date(day)}"


def fmt_period(period: dict[str, Any]) -> str:
    start, end = date.fromisoformat(period["from"]), date.fromisoformat(period["to"])
    return fmt_date(start) if start == end else f"{fmt_date(start)} to {fmt_date(end)}"


def fmt_duration(seconds: float | None) -> str:
    """"2 min", "1 h 10 min", "3 h"; "< 1 min" for a few seconds."""
    if seconds is None:
        return "—"
    total = max(0, int(float(seconds) + 0.5))
    if total == 0:
        return "0 min"
    if total < 60:
        return "< 1 min"
    hours, minutes = divmod(int(total / 60 + 0.5), 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h" if not minutes else f"{hours} h {minutes} min"


def tz_label(moment: datetime) -> str:
    name = moment.strftime("%Z")
    return "IST" if name in {"Asia/Kolkata", "IST", "UTC+05:30"} else name or "local time"


def operator_name(job: dict[str, Any]) -> str | None:
    name = job.get("operator")
    return name if isinstance(name, str) and name and name != stats.UNKNOWN_OPERATOR else None


def reason_text(job: dict[str, Any]) -> str | None:
    """Why a job ended; "" when nothing applies, None when not recorded."""
    result = job.get("result")
    if result in {"stopped", "aborted"}:
        return "Stopped by operator"
    if result == "failed":
        reported = job.get("reason") or ""
        if reported and "[redacted]" not in reported and not reported.startswith("Fault (reason not reported"):
            return reported
        return "Machine fault"
    if result in {"unrecorded", "open"}:
        return None
    return ""


def day_note(day: dict[str, Any]) -> str:
    if day.get("is_future"):
        return ""
    run, paused, idle = day["running_seconds"], day["paused_seconds"], day["idle_seconds"]
    if not (run or paused or idle):
        return "No activity"
    parts = [f"Run {fmt_duration(run)}"]
    if paused:
        parts.append(f"paused {fmt_duration(paused)}")
    parts.append(f"idle {fmt_duration(idle)}")
    return ", ".join(parts)


def job_counts(report: dict[str, Any]) -> dict[str, int]:
    """Jobs started = completed + stopped early + machine faults + not finished.

    ``jobs_summary.stopped_early`` counts every early end, faults included, so
    faults are taken out here to keep the four numbers adding up.
    """
    summary = report["jobs_summary"]
    source = report.get("runs") or report["jobs"]
    running = sum(job["result"] == "running" for job in source)
    paused = sum(job["result"] == "paused" for job in source)
    return {
        "started": summary["count"] + summary["not_closed"],
        "completed": summary["completed"],
        "stopped": max(0, summary["stopped_early"] - summary["faults"]),
        "faults": summary["faults"],
        "running": running,
        "paused": paused,
        "no_end": max(0, summary["not_closed"] - running - paused),
    }


def jobs_note(counts: dict[str, int]) -> str:
    parts = []
    if counts["running"]:
        parts.append(f"{counts['running']} still running")
    if counts["paused"]:
        parts.append(f"{counts['paused']} still paused")
    if counts["no_end"]:
        parts.append(f"{counts['no_end']} with no end recorded")
    return f"incl. {' and '.join(parts)}" if parts else ""


def about_lines(report: dict[str, Any], tz_name: str) -> tuple[str, str]:
    return "• Excludes paused time.", "• Timeline shows 09:00-18:00 shift. Notes cover full day."


def day_fractions(day: dict[str, Any]) -> dict[str, float]:
    fractions = {"running": 0.0, "paused": 0.0, "idle": 0.0}
    for segment in day["segments"]:
        if segment["state"] in fractions:
            fractions[segment["state"]] += segment["width"]
    return fractions


def bar_labels(days: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Day labels under the day-by-day bars, and the month line below them."""
    dates = [date.fromisoformat(day["date"]) for day in days]
    if len(dates) <= 31:
        months = [
            f"{_MONTHS[d.month - 1]} {d.year}" if i == 0 or d.day == 1 else ""
            for i, d in enumerate(dates)
        ]
        return [str(d.day) for d in dates], months
    weekly = [
        f"{d.day} {_MONTHS[d.month - 1]}" if i % 7 == 0 and i < len(dates) - 3 else ""   # none clipped at the right edge
        for i, d in enumerate(dates)
    ]
    return weekly, [""] * len(dates)


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def axis_ticks(shift: dict[str, str]) -> list[tuple[float, str]]:
    start, end = _minutes(shift["start"]), _minutes(shift["end"])
    span = end - start
    step = 120 if span > 12 * 60 else 60
    first = -(-start // 60) * 60
    return [
        ((t - start) / span, f"{(t // 60) % 24:02d}:{t % 60:02d}")
        for t in range(first, end + 1, step)
    ]


# -- drawing --------------------------------------------------------------------

def text_width(text: str, size: float, bold: bool = False) -> float:
    """Width of ``text`` in millimetres."""
    table = _HELVETICA_BOLD if bold else _HELVETICA
    units = 0
    for char in text:
        code = ord(char)
        units += table[code - 32] if 32 <= code < 127 else _OTHER_WIDTHS.get(char, 556)
    return units * size / 1000 / _PT


def fit(text: str, size: float, width: float, bold: bool = False) -> str:
    if text_width(text, size, bold) <= width:
        return text
    while text and text_width(text + "…", size, bold) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def wrap(text: str, size: float, width: float, max_lines: int, bold: bool = False) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and text_width(candidate, size, bold) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return [fit(line, size, width, bold) for line in lines]


def _pdf_text(value: str) -> bytes:
    clean = "".join(char for char in value if char >= " ")
    raw = clean.encode("cp1252", errors="replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _rgb(color: str) -> str:
    value = color.lstrip("#")
    return " ".join(f"{int(value[i:i + 2], 16) / 255:.3f}" for i in (0, 2, 4))


def _n(value: float) -> str:
    return f"{value:.2f}"


class _Canvas:
    """Top-left origin, millimetres; writes a PDF content stream."""

    def __init__(self) -> None:
        self.ops: list[bytes] = []

    def _op(self, text: str) -> None:
        self.ops.append(text.encode("ascii"))

    @staticmethod
    def _x(mm: float) -> float:
        return mm * _PT

    @staticmethod
    def _y(mm: float) -> float:
        return (PAGE_H - mm) * _PT

    def _paint(self, path: str, fill: str | None, stroke: str | None, width: float, dash: tuple[float, float] | None) -> None:
        ops = ["q"]
        if fill:
            ops.append(f"{_rgb(fill)} rg")
        if stroke:
            ops.append(f"{_rgb(stroke)} RG {_n(width)} w")
            if dash:
                ops.append(f"[{_n(dash[0] * _PT)} {_n(dash[1] * _PT)}] 0 d")
        ops.append(path)
        ops.append("B" if fill and stroke else "f" if fill else "S")
        ops.append("Q")
        self._op(" ".join(ops))

    def rect(self, x, y, w, h, fill=None, stroke=None, width=0.5, dash=None) -> None:
        path = f"{_n(self._x(x))} {_n(self._y(y + h))} {_n(w * _PT)} {_n(h * _PT)} re"
        self._paint(path, fill, stroke, width, dash)

    def round_rect(self, x, y, w, h, r, fill=None, stroke=None, width=0.5, dash=None) -> None:
        k = r * 0.5523
        x0, x1, y0, y1 = self._x(x), self._x(x + w), self._y(y + h), self._y(y)
        rr, kk = r * _PT, k * _PT
        path = " ".join([
            f"{_n(x0 + rr)} {_n(y0)} m",
            f"{_n(x1 - rr)} {_n(y0)} l",
            f"{_n(x1 - rr + kk)} {_n(y0)} {_n(x1)} {_n(y0 + rr - kk)} {_n(x1)} {_n(y0 + rr)} c",
            f"{_n(x1)} {_n(y1 - rr)} l",
            f"{_n(x1)} {_n(y1 - rr + kk)} {_n(x1 - rr + kk)} {_n(y1)} {_n(x1 - rr)} {_n(y1)} c",
            f"{_n(x0 + rr)} {_n(y1)} l",
            f"{_n(x0 + rr - kk)} {_n(y1)} {_n(x0)} {_n(y1 - rr + kk)} {_n(x0)} {_n(y1 - rr)} c",
            f"{_n(x0)} {_n(y0 + rr)} l",
            f"{_n(x0)} {_n(y0 + rr - kk)} {_n(x0 + rr - kk)} {_n(y0)} {_n(x0 + rr)} {_n(y0)} c h",
        ])
        self._paint(path, fill, stroke, width, dash)

    def line(self, x1, y1, x2, y2, color, width=0.5, dash=None) -> None:
        path = f"{_n(self._x(x1))} {_n(self._y(y1))} m {_n(self._x(x2))} {_n(self._y(y2))} l"
        self._paint(path, None, color, width, dash)

    def triangle_down(self, cx, top, size, color) -> None:
        half = size / 2
        path = (f"{_n(self._x(cx - half))} {_n(self._y(top))} m {_n(self._x(cx + half))} {_n(self._y(top))} l "
                f"{_n(self._x(cx))} {_n(self._y(top + size))} l h")
        self._paint(path, color, None, 0, None)

    def hatch(self, x, y, w, h, color, step=1.1, width=0.45) -> None:
        """Diagonal stripes inside a rectangle (paused time, so it reads in black and white)."""
        ops = ["q", f"{_n(self._x(x))} {_n(self._y(y + h))} {_n(w * _PT)} {_n(h * _PT)} re W n",
               f"{_rgb(color)} RG {_n(width)} w"]
        offset = -h
        while offset < w:
            ops.append(f"{_n(self._x(x + offset))} {_n(self._y(y + h))} m {_n(self._x(x + offset + h))} {_n(self._y(y))} l")
            offset += step
        ops.append("S Q")
        self._op(" ".join(ops))

    def text(self, x, baseline, value, size, *, bold=False, color=TEXT, align="left") -> None:
        if not value:
            return
        if align == "right":
            x -= text_width(value, size, bold)
        elif align == "center":
            x -= text_width(value, size, bold) / 2
        font = "F2" if bold else "F1"
        self.ops.append(
            f"BT {_rgb(color)} rg /{font} {_n(size)} Tf {_n(self._x(x))} {_n(self._y(baseline))} Td (".encode("ascii")
            + _pdf_text(value) + b") Tj ET"
        )

    def stream(self) -> bytes:
        return b"\n".join(self.ops)


def _document(content: bytes, title: str) -> bytes:
    stream = zlib.compress(content)
    logo = _logo()
    xobjects = b" /XObject << /Logo 8 0 R >>" if logo else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /ViewerPreferences << /PrintScaling /None >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595.28 841.89] /Rotate 0 "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >>" + xobjects + b" >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Title (" + _pdf_text(title) + b") /Producer (UFAMeasy) >>",
    ]
    if logo:
        width, height, rgb, alpha = logo
        for extra, data in ((b"/ColorSpace /DeviceRGB /SMask 9 0 R", rgb), (b"/ColorSpace /DeviceGray", alpha)):
            objects.append(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /BitsPerComponent 8 "
                           b"%s /Filter /FlateDecode /Length %d >>\nstream\n" % (width, height, extra, len(data))
                           + data + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 7 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


# -- sections -------------------------------------------------------------------

LOGO_PATH = Path(__file__).resolve().parent.parent / "customer_ui" / "Unnati.png"
LOGO_HEIGHT = 16.0             # mm, same as the print header


@lru_cache(maxsize=1)
def _logo() -> tuple[int, int, bytes, bytes] | None:
    """The company logo as (width, height, RGB stream, alpha stream), both deflated, or None.

    PDF keeps transparency in a separate image, so the RGBA PNG is unfiltered and
    split here. Only 8-bit, non-interlaced RGBA is handled.
    """
    try:
        data = LOGO_PATH.read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n" or data[24:29] != bytes((8, 6, 0, 0, 0)):
            return None
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        idat, pos = bytearray(), 8
        while pos < len(data):
            size = int.from_bytes(data[pos:pos + 4], "big")
            if data[pos + 4:pos + 8] == b"IDAT":
                idat += data[pos + 8:pos + 8 + size]
            pos += size + 12
        raw = zlib.decompress(bytes(idat))
    except (OSError, zlib.error):
        return None
    stride = width * 4
    if len(raw) != (stride + 1) * height:
        return None
    pixels, previous = bytearray(), bytearray(stride)
    for start in range(0, len(raw), stride + 1):
        kind, row = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            left = row[i - 4] if i >= 4 else 0
            up = previous[i]
            corner = previous[i - 4] if i >= 4 else 0
            if kind == 1:
                row[i] = (row[i] + left) & 255
            elif kind == 2:
                row[i] = (row[i] + up) & 255
            elif kind == 3:
                row[i] = (row[i] + (left + up) // 2) & 255
            elif kind == 4:                               # Paeth
                guess = left + up - corner
                nearest = min((left, up, corner), key=lambda value: abs(guess - value))
                row[i] = (row[i] + nearest) & 255
        pixels += row
        previous = row
    alpha = bytes(pixels[3::4])
    del pixels[3::4]
    return width, height, zlib.compress(bytes(pixels)), zlib.compress(alpha)


def _draw_logo(c: _Canvas, x: float, top: float) -> float:
    """Draw the logo with its top-left corner at (x, top); returns its width in mm."""
    logo = _logo()
    if logo is None:
        c.round_rect(x, top, LOGO_HEIGHT, LOGO_HEIGHT, 1.5, stroke=TRACK_EDGE, width=0.7, dash=(1.2, 0.9))
        return LOGO_HEIGHT
    width = LOGO_HEIGHT * logo[0] / logo[1]
    c.ops.append(f"q {_n(width * _PT)} 0 0 {_n(LOGO_HEIGHT * _PT)} {_n(c._x(x))} "
                 f"{_n(c._y(top + LOGO_HEIGHT))} cm /Logo Do Q".encode("ascii"))
    return width


def _header(c: _Canvas, report: dict[str, Any], generated: datetime) -> None:
    _draw_logo(c, LEFT, 12)
    c.text(LEFT + 20, 20.5, "Usage report", 20, bold=True)
    c.text(LEFT + 20, 27.0, "Run time, jobs and faults for the selected period.", 10, color=MUTED)
    rows = (
        ("Machine: ", fit(str(report.get("machine_label") or "Machine 01"), 10, 60, bold=True)),
        ("Period: ", fmt_period(report["period"])),
        ("Generated: ", f"{fmt_date(generated.date())}, {generated:%H:%M} {tz_label(generated)}"),
    )
    for index, (label, value) in enumerate(rows):
        baseline = 17.0 + index * 5.2
        value_w = text_width(value, 10, bold=True)
        c.text(RIGHT - value_w, baseline, value, 10, bold=True)
        c.text(RIGHT - value_w, baseline, label, 10, color=MUTED, align="right")
    c.line(LEFT, 31.5, RIGHT, 31.5, NAVY, 0.9)


def _data_note(c: _Canvas, report: dict[str, Any], top: float) -> float:
    """The note about missing machine data; returns where the next section starts."""
    note = report.get("data_note")
    if not note:
        return top
    lines = wrap(note, 9.0, CONTENT_W - 6, 3, bold=True)
    height = 3.0 + len(lines) * 4.0
    c.round_rect(LEFT, top, CONTENT_W, height, 1.5, fill="#FDF1E3", stroke="#F3D3A8", width=0.6)
    for index, line in enumerate(lines):
        c.text(LEFT + 3, top + 4.6 + index * 4.0, line, 9.0, bold=True, color="#7A4500")
    return top + height + 3.0


def _card(c: _Canvas, x, y, w, h, label, value, subs, tone=None, waiting=False) -> None:
    c.round_rect(x, y, w, h, 1.8, fill="#FAFBFC" if waiting else "#FFFFFF", stroke=BORDER, width=0.6,
                 dash=(1.4, 1.0) if waiting else None)
    c.text(x + 3, y + 6.0, label, 9.0, color=MUTED)
    c.text(x + 3, y + 14.5, value, 17, bold=True, color=TONE.get(tone, MUTED if waiting else TEXT))
    lines: list[str] = []
    for sub in subs:
        if sub:
            lines.extend(wrap(sub, 8.0, w - 6, 2 - len(lines)))
    for index, line in enumerate(lines[:2]):
        c.text(x + 3, y + 19.0 + index * 3.5, line, 8.0, color=MUTED)


def _kpis(c: _Canvas, report: dict[str, Any], top: float) -> float:
    totals = report["totals"]
    counts = job_counts(report)
    gap, h = 4.0, 24.0
    _card(c, LEFT, top, CONTENT_W, h, "Total run time", fmt_duration(totals["running_seconds"]),
          [f"Paused {fmt_duration(totals['paused_seconds'])} · Idle {fmt_duration(totals['idle_seconds'])}"], None, False)
    started = counts["started"]
    w4 = (CONTENT_W - 3 * gap) / 4
    second_row = (
        ("Jobs run", str(started), ["Jobs started", jobs_note(counts)], None),
        ("Completed", str(counts["completed"]),
         [f"{round(100 * counts['completed'] / started)}% of jobs started" if started else ""], "good"),
        ("Stopped early", str(counts["stopped"]), ["Stopped before the end"], "warn"),
        ("Machine faults", str(counts["faults"]), ["Emergency stop or lost connection"], "bad"),
    )
    row2 = top + h + gap
    for index, (label, value, subs, tone) in enumerate(second_row):
        _card(c, LEFT + index * (w4 + gap), row2, w4, h, label, value, subs, tone)
    return row2 + h


def _legend(c: _Canvas, top: float) -> float:
    x, baseline = LEFT, top + 3.0
    items = (("running", "Running"), ("paused", "Paused"), ("idle", "Idle"), ("off", "Off"), ("fault", "Machine faults"))
    for state, label in items:
        if state == "fault":
            c.rect(x + 1.1, top + 0.3, 0.9, 3.5, fill=FAULT)
        else:
            c.rect(x, top + 0.3, 3.8, 3.0, fill=STATE_FILL.get(state, "#FFFFFF"), stroke=TRACK_EDGE, width=0.4)
            if state == "paused":
                c.rect(x, top + 0.3, 3.8, 3.0, stroke=TRACK_EDGE, width=0.4)
        c.text(x + 5.0, baseline, label, 8.0, color=MUTED)
        x += 5.0 + text_width(label, 8.0) + 5
    return top + 4.0


def _timeline_rows(c: _Canvas, report: dict[str, Any], top: float) -> float:
    label_w, note_w, gap = 27.0, 48.0, 2.5
    track_x = LEFT + label_w + 1
    track_w = CONTENT_W - label_w - 1 - note_w - gap
    note_x = RIGHT - note_w
    pitch, track_h = 9.0, 5.5
    for index, day in enumerate(report["days"]):
        row = top + index * pitch
        ty = row + 1.5
        c.text(LEFT, row + 5.5, fmt_weekday_date(date.fromisoformat(day["date"])), 9.0)
        c.rect(track_x, ty, track_w, track_h, fill="#F8FAFC")
        if day["is_future"]:
            c.hatch(track_x, ty, track_w, track_h, "#DCE1E8", step=1.4, width=0.35)
        for segment in day["segments"]:
            fill = STATE_FILL.get(segment["state"])
            if not fill:
                continue
            sx, sw = track_x + segment["left"] * track_w, max(0.15, segment["width"] * track_w)
            c.rect(sx, ty, sw, track_h, fill=fill)
            if segment["state"] == "paused":
                        c.rect(track_x, ty, track_w, track_h, stroke=TRACK_EDGE, width=0.45)
        for at in day["faults"]:
            c.rect(track_x + at * track_w - 0.45, ty - 1.0, 0.9, track_h + 2.0, fill=FAULT)
        lines = wrap(day_note(day), 8.0, note_w, 2)
        first = row + 5.5 if len(lines) < 2 else row + 3.5
        for line_index, line in enumerate(lines):
            c.text(note_x, first + line_index * 3.3, line, 8.0, color=MUTED)
    axis_y = top + len(report["days"]) * pitch + 2.4
    ticks = axis_ticks(report["shift"])
    for index, (pos, label) in enumerate(ticks):
        align = "left" if pos <= 0.001 else "right" if pos >= 0.999 else "center"
        c.text(track_x + pos * track_w, axis_y, label, 8.0, color=MUTED, align=align)
    return _legend(c, axis_y + 2.6)


def _timeline_bars(c: _Canvas, report: dict[str, Any], top: float) -> float:
    days = report["days"]
    shift_seconds = (_minutes(report["shift"]["end"]) - _minutes(report["shift"]["start"])) * 60
    axis_w = 11.0
    plot_x, plot_w = LEFT + axis_w, CONTENT_W - axis_w
    chart_top, chart_h = top + 3.0, 30.0
    bottom = chart_top + chart_h
    c.text(plot_x - 1.5, chart_top + 2.2, fmt_duration(shift_seconds), 8.0, color=MUTED, align="right")
    c.text(plot_x - 1.5, bottom, "0 h", 8.0, color=MUTED, align="right")
    c.line(plot_x, bottom, RIGHT, bottom, TRACK_EDGE, 0.5)
    slot = plot_w / len(days)
    bar_w = max(0.8, slot * 0.7)
    labels, months = bar_labels(days)
    for index, day in enumerate(days):
        x = plot_x + index * slot + (slot - bar_w) / 2
        cx = x + bar_w / 2
        if day["is_future"]:
            c.rect(x, chart_top, bar_w, chart_h, stroke="#C9D0DA", width=0.35, dash=(0.8, 0.6))
        else:
            c.rect(x, chart_top, bar_w, chart_h, fill="#FFFFFF")
            y = bottom
            fractions = day_fractions(day)
            for state in ("running", "paused", "idle"):
                height = min(fractions[state], 1.0) * chart_h
                if height <= 0:
                    continue
                y -= height
                c.rect(x, y, bar_w, height, fill=STATE_FILL[state])
                if state == "paused":
                    c.hatch(x, y, bar_w, height, "#FFFFFF")
            c.rect(x, chart_top, bar_w, chart_h, stroke=TRACK_EDGE, width=0.4)
        if day["faults"]:
            c.triangle_down(cx, chart_top - 2.6, min(2.2, max(1.2, bar_w)), FAULT)
        c.text(cx, bottom + 3.5, labels[index], 7.5, color=MUTED, align="center")
        if months[index]:
            c.text(x, bottom + 6.5, months[index], 7.5, color=MUTED)
    end = bottom + (8.0 if any(months) else 4.5)
    return _legend(c, end + 1.5)


def _timeline(c: _Canvas, report: dict[str, Any], top: float) -> float:
    shift = f"{report['shift']['start']}–{report['shift']['end']}"
    c.text(LEFT, top + 4.5, "Timeline", 13, bold=True)
    c.text(LEFT + text_width("Timeline", 13, True) + 3, top + 4.5, f"Shift hours {shift}", 9.0, color=MUTED)
    body = top + 8.0
    if not any(day["running_seconds"] or day["paused_seconds"] or day["idle_seconds"] or day["faults"] for day in report["days"]):
        c.text(LEFT, body + 4.5, "No activity in this period.", 9.0, color=MUTED)
        return _legend(c, body + 8.5)
    if len(report["days"]) <= TIMELINE_ROW_DAYS:
        return _timeline_rows(c, report, body)
    return _timeline_bars(c, report, body)


# File frequency: one row per file; widths in millimetres (sum = CONTENT_W).
_FREQ_COLUMNS = (("File", 94), ("Runs", 20), ("Completed", 24), ("Stopped", 20), ("Total run time", 28))

# Job history: one row per run; widths in millimetres (sum = CONTENT_W).
_HISTORY_COLUMNS = (("Date", 18), ("Start", 14), ("End", 14), ("File", 34),
                    ("Operator", 22), ("Run time", 18), ("Result", 26), ("Reason", 40))


def _col_xs(columns: tuple[tuple[str, float], ...]) -> list[float]:
    xs = [LEFT]
    for _name, width in columns:
        xs.append(xs[-1] + width)
    return xs


def _draw_table_header(c: _Canvas, y: float, columns: tuple[tuple[str, float], ...]) -> tuple[list[float], float]:
    xs = _col_xs(columns)
    c.rect(LEFT, y, CONTENT_W, 6.0, fill="#F1F4F8")
    for index, (name, width) in enumerate(columns):
        c.text(xs[index] + 1.5, y + 4.2, fit(name, 8.5, width - 3), 8.5, color=MUTED)
    return xs, y + 6.0


def _frequency_section(
    c: _Canvas,
    files: list[dict[str, Any]],
    shown_files: list[dict[str, Any]],
    row_h: float,
    top: float,
) -> float:
    c.text(LEFT, top + 4.5, "File frequency", 13, bold=True)
    if files:
        c.text(LEFT + text_width("File frequency", 13, True) + 3, top + 4.5, "Sorted by runs", 9.0, color=MUTED)
    y = top + 7.5
    xs, y = _draw_table_header(c, y, _FREQ_COLUMNS)
    if not files:
        c.text(LEFT + 1.5, y + 4.6, "No files found. Try a different period.", 9.0, color=MUTED)
        return y + 7.0

    size = max(7.0, 8.5 * (row_h / FREQ_ROW_HEIGHT))
    for item in shown_files:
        c.line(LEFT, y, RIGHT, y, RULE, 0.5)
        file_name = item.get("display_name") if item.get("file_name") else None
        cells = (
            (file_name or "Not recorded", file_name is None),
            (str(item.get("runs", 0)), False),
            (str(item.get("done", 0)), False),
            (str(item.get("stopped", 0)), False),
            (fmt_duration(item.get("total_seconds")), False),
        )
        baseline = y + row_h * 0.72
        for index, (value, muted) in enumerate(cells):
            c.text(xs[index] + 1.5, baseline, fit(value, size, _FREQ_COLUMNS[index][1] - 3), size,
                   color=MUTED if muted else TEXT)
        y += row_h

    rem = len(files) - len(shown_files)
    if rem > 0:
        c.line(LEFT, y, RIGHT, y, RULE, 0.5)
        c.text(LEFT + 1.5, y + row_h * 0.72, f"+{rem} more {'file' if rem == 1 else 'files'}", size, color=MUTED)
        y += row_h

    total_runs = sum(item.get("runs") or 0 for item in files)
    total_done = sum(item.get("done") or 0 for item in files)
    total_stopped = sum(item.get("stopped") or 0 for item in files)
    total_seconds = sum(item.get("total_seconds") or 0 for item in files)
    c.line(LEFT, y, RIGHT, y, TEXT, 0.8)
    c.text(LEFT + 1.5, y + 4.5, f"Total: {len(files)} {'file' if len(files) == 1 else 'files'}", 8.5, bold=True)
    c.text(xs[1] + 1.5, y + 4.5, str(total_runs), 8.5, bold=True)
    c.text(xs[2] + 1.5, y + 4.5, str(total_done), 8.5, bold=True)
    c.text(xs[3] + 1.5, y + 4.5, str(total_stopped), 8.5, bold=True)
    c.text(xs[4] + 1.5, y + 4.5, fmt_duration(total_seconds), 8.5, bold=True)
    return y + 6.5


def _history_section(
    c: _Canvas,
    report: dict[str, Any],
    runs: list[dict[str, Any]],
    shown_runs: list[dict[str, Any]],
    row_h: float,
    top: float,
    tz,
) -> float:
    total_runs = len(runs)
    total_seconds = report.get("job_total_run_seconds")
    if not isinstance(total_seconds, (int, float)):
        total_seconds = sum((run.get("run_seconds") if run.get("run_seconds") is not None else run.get("total_run_seconds")) or 0 for run in runs)

    c.text(LEFT, top + 4.5, "Job history", 13, bold=True)
    if runs:
        hint = f"Newest {len(shown_runs)} of {total_runs} runs" if len(shown_runs) < total_runs else "Each run shown, newest first"
        c.text(LEFT + text_width("Job history", 13, True) + 3, top + 4.5, hint, 9.0, color=MUTED)
    y = top + 7.5
    xs, y = _draw_table_header(c, y, _HISTORY_COLUMNS)
    if not runs:
        c.text(LEFT + 1.5, y + 4.6, "No runs found. Try a different period.", 9.0, color=MUTED)
        return y + 7.0

    scale = row_h / RUN_ROW_HEIGHT
    size = max(7.4, 8.5 * scale)
    pill_size = max(6.8, 7.6 * scale)
    pill_h = max(3.0, 3.6 * scale)
    pill_y_off = (row_h - pill_h) / 2
    for run in shown_runs:
        c.line(LEFT, y, RIGHT, y, RULE, 0.5)
        started = stats.parse_server_timestamp(run["started_at"]).astimezone(tz)
        ended = stats.parse_server_timestamp(run["ended_at"]) if run.get("ended_at") else None
        label, key = RESULT_VIEW.get(run["result"], (str(run["result"]), "unrecorded"))
        operator = operator_name(run)
        reason = reason_text(run)
        file_name = run["display_name"] if run.get("file_name") else None
        run_secs = run.get("run_seconds")
        if run_secs is None:
            run_secs = run.get("total_run_seconds")
        cells = (
            (f"{started:%d %b}", False),
            (f"{started:%H:%M}", False),
            (f"{ended.astimezone(tz):%H:%M}" if ended else "—", ended is None),
            (file_name or "Not recorded", file_name is None),
            (operator or "—", operator is None),
            (fmt_duration(run_secs), False),
        )
        baseline = y + row_h * 0.72
        for index, (value, muted) in enumerate(cells):
            c.text(xs[index] + 1.5, baseline, fit(value, size, _HISTORY_COLUMNS[index][1] - 3), size,
                   color=MUTED if muted else TEXT)
        bg, fg = PILL[key]
        pill_w = text_width(label, pill_size, True) + 3.6 * scale
        pill_y = y + pill_y_off
        c.round_rect(xs[6] + 1.5, pill_y, pill_w, pill_h, pill_h / 2, fill=bg)
        c.text(xs[6] + 1.5 + 1.4 * scale, pill_y + pill_h * 0.72, label, pill_size, bold=True, color=fg)
        reason_value = "Not recorded" if reason is None else (reason or "—")
        c.text(xs[7] + 1.5, baseline, fit(reason_value, size, _HISTORY_COLUMNS[7][1] - 3), size,
               color=TEXT if reason else MUTED)
        y += row_h

    rem_runs = total_runs - len(shown_runs)
    if rem_runs > 0:
        c.line(LEFT, y, RIGHT, y, RULE, 0.5)
        c.text(LEFT + 1.5, y + row_h * 0.72,
               f"+{rem_runs} more {'run' if rem_runs == 1 else 'runs'} (see CSV)", size, color=MUTED)
        y += row_h

    c.line(LEFT, y, RIGHT, y, TEXT, 0.8)
    c.text(LEFT + 1.5, y + 4.5, f"Total: {total_runs} {'run' if total_runs == 1 else 'runs'}", 8.5, bold=True)
    c.text(xs[5] + 1.5, y + 4.5, fmt_duration(total_seconds), 8.5, bold=True)
    return y + 6.5


def _tables(c: _Canvas, report: dict[str, Any], top: float, tz) -> float:
    raw_files = report.get("files") or []
    files = sorted(
        raw_files,
        key=lambda item: (-int(item.get("runs") or 0), -(item.get("total_seconds") or 0), str(item.get("display_name") or "").casefold()),
    )
    runs = report.get("runs")
    if runs is None:
        runs = report.get("jobs", [])

    bottom_limit = PAGE_H - MARGIN - 14.5   # leave 2.5 mm gap + 12 mm about section
    freq_chrome = 20.0 if files else 20.5
    hist_chrome = 20.0 if runs else 20.5
    gap_between = 4.0
    rows_budget = max(0.0, bottom_limit - top - freq_chrome - gap_between - hist_chrome)

    if not files:
        freq_row_h = FREQ_ROW_HEIGHT
        shown_files: list[dict[str, Any]] = []
        freq_used_h = 0.0
    else:
        min_hist_h = min(len(runs), 2) * MIN_RUN_ROW_HEIGHT if runs else 0.0
        max_freq_h = max(MIN_FREQ_ROW_HEIGHT, rows_budget - min_hist_h)
        if len(files) * FREQ_ROW_HEIGHT <= max_freq_h and (
            len(files) * FREQ_ROW_HEIGHT + len(runs) * MIN_RUN_ROW_HEIGHT <= rows_budget
            or len(files) * FREQ_ROW_HEIGHT <= rows_budget * 0.55
        ):
            freq_row_h = FREQ_ROW_HEIGHT
            shown_files = files
        elif len(files) * MIN_FREQ_ROW_HEIGHT <= max_freq_h:
            target = max(
                len(files) * MIN_FREQ_ROW_HEIGHT,
                min(max_freq_h, rows_budget * 0.55 if runs else max_freq_h),
            )
            freq_row_h = max(MIN_FREQ_ROW_HEIGHT, min(FREQ_ROW_HEIGHT, target / len(files)))
            shown_files = files
        else:
            freq_row_h = MIN_FREQ_ROW_HEIGHT
            max_slots = max(2, int(max_freq_h // MIN_FREQ_ROW_HEIGHT))
            shown_files = files[: max_slots - 1]
        freq_used_h = (len(shown_files) + (1 if len(shown_files) < len(files) else 0)) * freq_row_h

    hist_avail_h = max(0.0, rows_budget - freq_used_h)
    if not runs:
        run_row_h = RUN_ROW_HEIGHT
        shown_runs: list[dict[str, Any]] = []
    elif len(runs) * RUN_ROW_HEIGHT <= hist_avail_h:
        run_row_h = RUN_ROW_HEIGHT
        shown_runs = runs
    elif len(runs) * MIN_RUN_ROW_HEIGHT <= hist_avail_h:
        run_row_h = hist_avail_h / len(runs)
        shown_runs = runs
    else:
        run_row_h = MIN_RUN_ROW_HEIGHT
        max_slots = max(2, int(hist_avail_h // MIN_RUN_ROW_HEIGHT))
        shown_runs = runs[: max_slots - 1]

    y = _history_section(c, report, runs, shown_runs, run_row_h, top, tz)
    return _frequency_section(c, files, shown_files, freq_row_h, y + gap_between)


def _about(c: _Canvas, report: dict[str, Any], top: float, tz_name: str) -> None:
    c.text(LEFT, top + 3.5, "About this report", 9.0, bold=True, color=MUTED)
    for index, line in enumerate(about_lines(report, tz_name)):
        c.text(LEFT, top + 7.5 + index * 3.2, line, 8.5, color=MUTED)


def render(report: dict[str, Any]) -> bytes:
    """The report as a one-page A4 portrait PDF."""
    tz = stats._telemetry_timezone()
    generated = stats.parse_server_timestamp(report["generated_at"]).astimezone(tz)
    tz_name = tz_label(generated)
    c = _Canvas()
    _header(c, report, generated)
    y = _kpis(c, report, _data_note(c, report, 34.0))
    y = _timeline(c, report, y + 5.0)
    y = _tables(c, report, y + 5.0, tz)
    _about(c, report, y + 2.5, tz_name)
    title = f"Usage report {fmt_period(report['period'])}"
    return _document(c.stream(), title)
