"""The probe record: who knocked on the site's open ports and was turned away.

The site forwards its API port and each radio's relay port to the internet, so
scanners find them within hours. Each refusal is counted here rather than
audited one by one: per source address, per hour, per target ('api',
'relay <radio>') and reason, with a sample of what was asked for. A scan of a
thousand attempts is one row, so the record stays small and an admin can see
at a glance who is probing and what they tried (`k4cm admin probes`).

What is counted:
  - the relay refusing a connection (no session on that radio, or not the
    session member's address);
  - the API refusing a key (none, unknown, or a disabled account). These are
    still audited as `auth.failed` too, as before;
  - a request for a path the API does not have (the scanner's
    /wp-login.php, /.env and the like).

What cannot be counted: a connection that never makes it to an HTTP request
(a bare TCP connect or a failed TLS handshake on the API port), since uvicorn
drops those before this server sees them.

A refusal from an address a member has used is marked as such in the report:
that is usually a member whose address changed, not a scanner.

This module must not import db.py (db.py uses `parse_auth_failure` to fill the
record from audit rows written before it existed).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..models import isoformat, parse_dt

API = "api"
UNKNOWN_PATH = "unknown path"
SAMPLE_MAX = 120


def relay_target(radio_id: str) -> str:
    return f"relay {radio_id}"


def hour_of(when: datetime) -> datetime:
    return when.replace(minute=0, second=0, microsecond=0)


_ATTEMPT = re.compile(r"\s*\(attempt \d+\)$")


def parse_auth_failure(detail: str) -> str:
    """The reason in an `auth.failed` audit detail, without its attempt count."""
    return _ATTEMPT.sub("", detail).strip() or "refused"


def build_probe_report(
    rows: list[dict[str, Any]],
    members: dict[str, list[str]],
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    """Turn `Database.probes_between` rows into one entry per source address,
    most attempts first. `members` maps an address to the members who have used
    it. Rows are hourly, so an hour overlapping the window counts whole. Rows
    must come oldest first."""
    sources: dict[str, dict[str, Any]] = {}
    by_target: dict[str, int] = {}
    for row in rows:
        entry = sources.setdefault(row["source"], {
            "source": row["source"],
            "attempts": 0,
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "members": members.get(row["source"], []),
            "hits": {},
        })
        entry["attempts"] += row["attempts"]
        entry["first_seen"] = min(entry["first_seen"], row["first_seen"], key=parse_dt)
        entry["last_seen"] = max(entry["last_seen"], row["last_seen"], key=parse_dt)
        hit = entry["hits"].setdefault((row["target"], row["reason"]), {
            "target": row["target"], "reason": row["reason"], "attempts": 0, "sample": None,
        })
        hit["attempts"] += row["attempts"]
        hit["sample"] = row["sample"] or hit["sample"]  # rows come oldest first: keep the latest
        by_target[row["target"]] = by_target.get(row["target"], 0) + row["attempts"]

    listed = []
    for entry in sources.values():
        hits = sorted(entry.pop("hits").values(), key=lambda h: (-h["attempts"], h["target"], h["reason"]))
        listed.append({**entry, "hits": hits})
    listed.sort(key=lambda e: (-e["attempts"], e["source"]))
    return {
        "start": isoformat(start),
        "end": isoformat(end),
        "sources": listed,
        "totals": {
            "attempts": sum(e["attempts"] for e in listed),
            "sources": len(listed),
            "by_target": dict(sorted(by_target.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
    }
