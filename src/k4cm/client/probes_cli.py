"""`k4cm admin probes` — who was turned away at the site's open ports.

A companion to `k4cm admin usage`, with the same window options. The server
counts refusals per source address and hour (server/probes.py), so the report
is a list of addresses, most attempts first, with what each one tried.

An address that a member has also used is marked with their callsign: a
refusal from there is usually that member, after their address changed, and
not a scanner.
"""

from __future__ import annotations

import csv
import sys
from typing import Any

import typer

from ..schedule import ScheduleError
from .api import ApiError
from .schedule_cli import local, zone_of
from .usage_cli import _window

DEFAULT_SHOWN = 30


def probes(
    hours: float = typer.Option(None, "--hours", help="The last N hours"),
    days: int = typer.Option(None, "--days", help="The last N days (at most 31)"),
    from_: str = typer.Option(None, "--from", help="First local day, YYYY-MM-DD"),
    to: str = typer.Option(None, "--to", help="Last local day, YYYY-MM-DD (default today)"),
    source: str = typer.Option(None, "--source", help="Only this address"),
    show_all: bool = typer.Option(False, "--all", help=f"Every address, not just the top {DEFAULT_SHOWN}"),
    as_csv: bool = typer.Option(False, "--csv", help="Comma-separated output, one line per address and target"),
) -> None:
    """Connections and requests turned away (scanners, mostly), by address.

    Covers the last 24 hours unless told otherwise; at most 31 days. Counted by
    the hour, so the first and last hour of a window count whole.
    """
    from . import main

    api, cfg = main.get_api()
    try:
        start, end = _window(hours, days, from_, to, zone_of(cfg))
    except (ScheduleError, ValueError) as e:
        main.err(str(e))
        raise typer.Exit(code=2)
    try:
        report = api.probes(start.isoformat() if start else None, end.isoformat() if end else None, source)
    except ApiError as e:
        main.fail(e)
    if as_csv:
        _print_csv(report, cfg)
    else:
        _print_table(report, cfg, None if show_all else DEFAULT_SHOWN)


def _stamp(iso: str, cfg) -> str:
    t = local(iso, cfg)
    return f"{t:%a} {t.day} {t:%b} {t:%H:%M}"


def _hit(hit: dict[str, Any]) -> str:
    text = f"{hit['target']}: {hit['reason']} x{hit['attempts']}"
    return f"{text} ({hit['sample']})" if hit["sample"] else text


def _print_table(report: dict[str, Any], cfg, limit: int | None) -> None:
    a, b = local(report["start"], cfg), local(report["end"], cfg)
    typer.echo(
        f"Probes from {a:%a} {a.day} {a:%b %Y %H:%M} to {b:%a} {b.day} {b:%b %Y %H:%M} "
        f"({cfg.local_timezone}), counted by the hour"
    )
    sources = report["sources"]
    if not sources:
        typer.echo("Nothing was turned away in that time.")
        return
    totals = report["totals"]
    targets = ", ".join(f"{target} {n}" for target, n in totals["by_target"].items())
    typer.echo(
        f"{totals['attempts']} attempt" + ("" if totals["attempts"] == 1 else "s")
        + f" from {totals['sources']} address" + ("" if totals["sources"] == 1 else "es")
        + f": {targets}\n"
    )
    shown = sources if limit is None else sources[:limit]
    src_w = max(15, *(len(s["source"]) for s in shown))
    typer.echo(f"{'SOURCE':<{src_w}} {'TRIES':>6}  {'FIRST SEEN':<16} {'LAST SEEN':<16} WHAT")
    for s in shown:
        hits = s["hits"]
        typer.echo(
            f"{s['source']:<{src_w}} {s['attempts']:>6}  {_stamp(s['first_seen'], cfg):<16} "
            f"{_stamp(s['last_seen'], cfg):<16} {_hit(hits[0])}"
        )
        pad = " " * (src_w + 1 + 6 + 2 + 16 + 1 + 16 + 1)
        for hit in hits[1:]:
            typer.echo(f"{pad}{_hit(hit)}")
        if s["members"]:
            typer.echo(f"{pad}also used by member {', '.join(s['members'])}: probably not a scanner")
    if len(shown) < len(sources):
        typer.echo(f"\n... and {len(sources) - len(shown)} more address(es); --all lists them, --csv too.")
    typer.echo(
        "\nCounted: relay connections refused, API keys refused, and requests for paths the "
        "API does not have. Connections dropped before an HTTP request are not seen. "
        f"Records are kept for {report.get('retention_days', '?')} days."
    )


def _print_csv(report: dict[str, Any], cfg) -> None:
    out = csv.writer(sys.stdout)
    out.writerow(["source", "members", "target", "reason", "attempts", "sample", "first_seen", "last_seen"])
    for s in report["sources"]:
        for hit in s["hits"]:
            out.writerow([
                s["source"],
                " ".join(s["members"]),
                hit["target"],
                hit["reason"],
                hit["attempts"],
                hit["sample"] or "",
                local(s["first_seen"], cfg).isoformat(timespec="seconds"),
                local(s["last_seen"], cfg).isoformat(timespec="seconds"),
            ])
