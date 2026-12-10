"""Read the job settings block that UFAMeasy writes at the top of a G-code file.

The header looks like::

    % ====================================================================
    %  UFAMeasy DED Job Configuration
    % --------------------------------------------------------------------
    % --- Geometry & Slicing ---
    %  Spot Size (mm): 1.2
    %  Powder Feeder 1: 30% (ON)
    % ====================================================================
    G90

Lines before the section headings ("G-Code Flavor", "Bed Shape") go into a
"General" section. Parsing stops at the first non-comment line.
"""

from __future__ import annotations

import re
from pathlib import Path

MAX_HEADER_LINES = 300
_SECTION = re.compile(r"^-{2,}\s*(.+?)\s*-{2,}$")
_RULE = re.compile(r"^[=\-]{6,}$")


def parse_header_lines(lines) -> list[dict]:
    """Return ``[{"section": str, "params": [{"name", "value"}]}]``."""
    sections: list[dict] = []
    current = {"section": "General", "params": []}
    for count, raw in enumerate(lines):
        if count >= MAX_HEADER_LINES:
            break
        line = str(raw).strip()
        if not line:
            continue
        if not line.startswith(("%", ";")):
            break  # first real G-code line: header is over
        text = line[1:].strip()
        if not text or _RULE.match(text):
            continue
        match = _SECTION.match(text)
        if match:
            if current["params"]:
                sections.append(current)
            current = {"section": match.group(1), "params": []}
            continue
        if ":" not in text:
            continue  # title line such as "UFAMeasy DED Job Configuration"
        name, value = text.split(":", 1)
        name, value = name.strip().lstrip("-").strip(), value.strip()
        if name:
            current["params"].append({"name": name, "value": value})
    if current["params"]:
        sections.append(current)
    return sections


def parse_header_file(path: Path) -> list[dict]:
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        lines = []
        for line in handle:
            lines.append(line)
            if len(lines) >= MAX_HEADER_LINES:
                break
    return parse_header_lines(lines)
