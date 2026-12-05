"""`k4cm admin usage` — who used which equipment, when, and the traffic it cost.

The window is typed in the admin's terms (the last N hours or days, or whole
local days with --from/--to, as `k4cm schedule list` takes them) and sent to
the server as UTC. The server caps a window at 31 days.

A dash in the traffic or connected columns means "not measured" (a radio not
relayed through the server), which is different from zero.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime, time, timedelta
from typing import Any

import typer

from ..schedule import ScheduleError, parse_until
from .api import ApiError
from .schedule_cli import local, zone_of

MAX_DAYS = 31


def usage(
    hours: float = typer.Option(None, "--hours", help="The last N hours"),
    days: int = typer.Option(None, "--days", help=f"The last N days (at most {MAX_DAYS})"),
    from_: str = typer.Option(None, "--from", help="First local day, YYYY-MM-DD"),
    to: str = typer.Option(None, "--to", help="Last local day, YYYY-MM-DD (default today)"),
    user: str = typer.Option(None, "--user", help="Only this member"),
    radio: str = typer.Option(None, "--radio", help="Only this radio (id or name)"),
    as_csv: bool = typer.Option(False, "--csv", help="Comma-separated output, for a spreadsheet"),
) -> None:
    """Who used which radio and when, with session time, connected time and traffic.

    Covers the last 24 hours unless told otherwise; at most 31 days.
    """
    from . import main

    api, cfg = main.get_api()
    tz = zone_of(cfg)
    try:
        start, end = _window(hours, days, from_, to, tz)
    except (ScheduleError, ValueError) as e:
        main.err(str(e))
        raise typer.Exit(code=2)
    try:
        report = api.usage(
            start.isoformat() if start else None,
            end.isoformat() if end else None,
            user,
            radio,
        )
    except ApiError as e:
        main.fail(e)
    if as_csv:
        _print_csv(report, cfg)
    else:
        _print_table(report, cfg)


def _window(
    hours: float | None, days: int | None, from_: str | None, to: str | None, tz
) -> tuple[datetime | None, datetime | None]:
    chosen = [name for name, value in (("--hours", hours), ("--days", days), ("--from", from_)) if value]
    if len(chosen) > 1:
        raise ValueError(f"use only one of {', '.join(chosen)}")
    if to and not from_:
        raise ValueError("--to needs --from")
    now = datetime.now(tz)
    if hours is not None:
        if hours <= 0 or hours > MAX_DAYS * 24:
            raise ValueError(f"--hours must be between 0 and {MAX_DAYS * 24}")
        return now - timedelta(hours=hours), now
    if days is not None:
        if not 1 <= days <= MAX_DAYS:
            raise ValueError(f"--days must be from 1 to {MAX_DAYS}")
        return now - timedelta(days=days), now
    if from_:
        first = parse_until(from_)
        last = parse_until(to) if to else now.date()
        if last < first:
            raise ValueError("--to is before --from")
        if (last - first).days + 1 > MAX_DAYS:
            raise ValueError(f"a usage report covers at most {MAX_DAYS} days")
        start = datetime.combine(first, time(), tz)
        end = min(datetime.combine(last + timedelta(days=1), time(), tz), now)
        return start, end
    return None, None  # the server's default: the last 24 hours


# -- formatting ----------------------------------------------------------------


def fmt_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m" if minutes else f"{seconds}s"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "-"
    for unit, size in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"


def _when(line: dict[str, Any], cfg) -> str:
    a = local(line["started_at"], cfg)
    head = f"{a:%a} {a.day} {a:%b} {a:%H:%M}"
    if line["ended_at"] is None:
        return f"{head}-now"
    b = local(line["ended_at"], cfg)
    tail = f"{b:%H:%M}" if a.date() == b.date() else f"{b:%a} {b.day} {b:%b} {b:%H:%M}"
    return f"{head}-{tail}"


def _what(line: dict[str, Any]) -> str:
    return line["device_name"] if line["device_kind"] == "radio" else f"{line['device_kind']} {line['device_name']}"


def _print_table(report: dict[str, Any], cfg) -> None:
    a, b = local(report["start"], cfg), local(report["end"], cfg)
    typer.echo(f"Usage from {a:%a} {a.day} {a:%b %Y %H:%M} to {b:%a} {b.day} {b:%b %Y %H:%M} ({cfg.local_timezone})")
    lines = report["sessions"]
    if not lines:
        typer.echo("Nobody used the site's equipment in that time.")
        return
    typer.echo("")
    who_w = max(8, *(len(line["callsign"]) for line in lines))
    what_w = max(10, *(len(_what(line)) for line in lines))
    typer.echo(
        f"{'WHEN':<29} {'WHO':<{who_w}} {'WHAT':<{what_w}} {'SESSION':>8} {'CONNECTED':>9} "
        f"{'DOWN':>9} {'UP':>9}  ENDED"
    )
    for line in lines:
        typer.echo(
            f"{_when(line, cfg):<29} {line['callsign']:<{who_w}} {_what(line):<{what_w}} "
            f"{fmt_seconds(line['session_seconds']):>8} {fmt_seconds(line['connected_seconds']):>9} "
            f"{fmt_bytes(line['bytes_down']):>9} {fmt_bytes(line['bytes_up']):>9}  {line['ended_how']}"
        )

    typer.echo("\nTotals by member (most traffic first)")
    for t in report["totals"]:
        sessions = f"{t['sessions']} session" + ("" if t["sessions"] == 1 else "s")
        typer.echo(
            f"  {t['callsign']:<{who_w}} {sessions:<12} held {fmt_seconds(t['session_seconds']):>7}  "
            f"connected {fmt_seconds(t['connected_seconds']):>7}  "
            f"down {fmt_bytes(t['bytes_down']):>9}  up {fmt_bytes(t['bytes_up']):>9}"
        )
    if any(line["bytes_down"] is None for line in lines):
        typer.echo("\n'-' = not measured: traffic is counted only for radios relayed through the server.")
    typer.echo(
        "DOWN is site -> member, UP is member -> site; both cross the site's internet link. "
        f"Records are kept for {report.get('retention_days', '?')} days."
    )


def _print_csv(report: dict[str, Any], cfg) -> None:
    out = csv.writer(sys.stdout)
    out.writerow([
        "start", "end", "callsign", "device_kind", "device_id", "device_name", "session_minutes",
        "connected_minutes", "connections", "bytes_down", "bytes_up", "ended",
    ])

    def minutes(seconds: int | None) -> str:
        return "" if seconds is None else f"{seconds / 60:.1f}"

    for line in report["sessions"]:
        out.writerow([
            local(line["started_at"], cfg).isoformat(timespec="seconds"),
            local(line["ended_at"], cfg).isoformat(timespec="seconds") if line["ended_at"] else "",
            line["callsign"],
            line["device_kind"],
            line["device_id"],
            line["device_name"],
            minutes(line["session_seconds"]),
            minutes(line["connected_seconds"]),
            "" if line["connections"] is None else line["connections"],
            "" if line["bytes_down"] is None else line["bytes_down"],
            "" if line["bytes_up"] is None else line["bytes_up"],
            line["ended_how"],
        ])
