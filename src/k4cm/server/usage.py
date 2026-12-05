"""The usage report: who used which piece of site equipment, when, for how
long, and how much network traffic it cost.

It answers a different question from the audit trail. The audit trail records
every state change for diagnosis; this is a short record per *use*, for an
admin who wants to know who had the radios and where the site's (metered)
internet data went. So it is stored separately (`usage_sessions`,
`usage_links` in db.py), kept for `[usage] retention_days`, and a report is
built per window rather than read line by line.

Session time and connected time differ on purpose: a member can hold a radio
with no panel attached. Traffic is only known where this server carries it,
which is a radio relayed through it; for any other the report says so (None)
rather than showing zero.

Devices are named by kind and id, so antennas, amplifiers and tuners can be
added to the same record later without changing the report.

This module must not import db.py: db.py uses `parse_relay_disconnect` to fill
the record from audit rows written before it existed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..models import Radio, isoformat, parse_dt

DEFAULT_WINDOW = timedelta(hours=24)
MAX_WINDOW = timedelta(days=31)
# A window of whole local days can be an hour longer across a DST change.
_WINDOW_SLACK = timedelta(hours=1)


class UsageError(ValueError):
    """A report window the server will not produce."""


def report_window(
    start: datetime | None, end: datetime | None, now: datetime
) -> tuple[datetime, datetime]:
    """Resolve and check a report window: by default the 24 hours to now, and
    never longer than 31 days."""
    end = end or now
    start = start or end - DEFAULT_WINDOW
    if start >= end:
        raise UsageError("the report window must end after it starts")
    if end - start > MAX_WINDOW + _WINDOW_SLACK:
        raise UsageError("a usage report covers at most 31 days; ask for a shorter window")
    return start, end


def build_report(
    sessions: list[dict[str, Any]],
    radios: dict[str, Radio],
    start: datetime,
    end: datetime,
    now: datetime,
) -> dict[str, Any]:
    """Turn `Database.usage_between` rows into the report: one line per
    session, then totals per member. Sessions overlapping the window are shown
    whole, so a session that began yesterday evening is not cut in two."""
    lines = []
    for session in sessions:
        started = parse_dt(session["started_at"])
        ended = parse_dt(session["ended_at"]) if session["ended_at"] else None
        links = session["links"]
        metered = bool(session["metered"]) or bool(links)
        connected = sum(
            ((parse_dt(link["disconnected_at"]) if link["disconnected_at"] else now)
             - parse_dt(link["connected_at"])).total_seconds()
            for link in links
        )
        radio = radios.get(session["device_id"]) if session["device_kind"] == "radio" else None
        lines.append({
            "callsign": session["callsign"],
            "device_kind": session["device_kind"],
            "device_id": session["device_id"],
            "device_name": radio.name if radio else session["device_id"],
            "started_at": isoformat(started),
            "ended_at": isoformat(ended) if ended else None,
            "ended_how": session["ended_how"] if ended else "in use",
            "session_seconds": int(((ended or now) - started).total_seconds()),
            # None: not measured, which is not the same as nothing.
            "connected_seconds": int(connected) if metered else None,
            "connections": len(links) if metered else None,
            "bytes_down": sum(link["bytes_down"] for link in links) if metered else None,
            "bytes_up": sum(link["bytes_up"] for link in links) if metered else None,
        })

    totals: dict[str, dict[str, Any]] = {}
    for line in lines:
        t = totals.setdefault(line["callsign"], {
            "callsign": line["callsign"], "sessions": 0, "session_seconds": 0,
            "connected_seconds": 0, "bytes_down": 0, "bytes_up": 0,
        })
        t["sessions"] += 1
        t["session_seconds"] += line["session_seconds"]
        if line["bytes_down"] is not None:
            t["measured"] = True
            for key in ("connected_seconds", "bytes_down", "bytes_up"):
                t[key] += line[key]
    for t in totals.values():
        if not t.pop("measured", False):  # none of their use was measured
            t["connected_seconds"] = t["bytes_down"] = t["bytes_up"] = None
    by_member = sorted(
        totals.values(), key=lambda t: (-((t["bytes_down"] or 0) + (t["bytes_up"] or 0)), t["callsign"])
    )
    return {
        "start": isoformat(start),
        "end": isoformat(end),
        "sessions": lines,
        "totals": by_member,
    }


# -- reading the relay's older audit rows ------------------------------------------

@dataclass
class RelayLinkRecord:
    radio_id: str
    addr: str | None
    seconds: float
    bytes_up: int
    bytes_down: int


_DISCONNECT = re.compile(
    r"^(?P<radio>\S+) from (?P<addr>\S+) after (?P<dur>\S+): .*?; "
    r"member sent (?P<up>[\d.]+ (?:B|KB|MB)) \(.*?\), "
    r"radio sent (?P<down>[\d.]+ (?:B|KB|MB))"
)
_UNITS = {"B": 1, "KB": 1024, "MB": 1024 * 1024}


def _bytes(text: str) -> int:
    number, unit = text.split()
    return int(float(number) * _UNITS[unit])


def _seconds(text: str) -> float | None:
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", text)
    if not match or not any(match.groups()):
        return None
    hours, minutes, secs = match.groups()
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(secs or 0)


def parse_relay_disconnect(detail: str) -> RelayLinkRecord | None:
    """Read a `relay.disconnect` audit detail (the format relay.py has written
    since 2026-10-16). Sizes there are rounded, so traffic filled in from them
    is approximate. None if the text is not in that format."""
    match = _DISCONNECT.match(detail)
    if not match:
        return None
    seconds = _seconds(match["dur"])
    if seconds is None:
        return None
    return RelayLinkRecord(
        radio_id=match["radio"],
        addr=None if match["addr"] == "None" else match["addr"],
        seconds=seconds,
        bytes_up=_bytes(match["up"]),
        bytes_down=_bytes(match["down"]),
    )
