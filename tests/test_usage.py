"""The usage record: sessions, connections and traffic, the report, retention,
and filling the record from history the first time it is created."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest
from test_relay import (  # noqa: F401
    MEMBER,
    panel_connect,
    relay_port,
    relayed,
    wait_until,
)

from k4cm.models import isoformat, utcnow
from k4cm.server.db import Database
from k4cm.server.manager import ManagerError
from k4cm.server.usage import parse_relay_disconnect, report_window


def only_line(report):
    assert len(report["sessions"]) == 1, report
    return report["sessions"][0]


async def test_a_session_is_recorded_from_start_to_release(server):
    await server.manager.request_assignment("W1AW", "k4a", MEMBER)
    line = only_line(server.manager.usage_report())
    assert (line["callsign"], line["device_kind"], line["device_id"]) == ("W1AW", "radio", "k4a")
    assert line["device_name"] == "K4 Alpha"
    assert line["ended_at"] is None and line["ended_how"] == "in use"

    await server.manager.release("W1AW")
    line = only_line(server.manager.usage_report())
    assert line["ended_at"] is not None and line["ended_how"] == "released"


async def test_traffic_is_not_measured_for_a_radio_that_is_not_relayed(server):
    await server.manager.request_assignment("W1AW", "k4a", MEMBER)
    line = only_line(server.manager.usage_report())
    assert line["connected_seconds"] is None and line["bytes_down"] is None


async def test_a_session_that_never_started_is_not_usage(server):
    with pytest.raises(ManagerError):
        await server.manager.request_assignment("W1AW", "k4dead", MEMBER)
    assert server.manager.usage_report()["sessions"] == []


async def test_a_relayed_connection_is_recorded_with_its_traffic(relayed):  # noqa: F811
    result = await relayed.manager.request_assignment("W1AW", "k4a", MEMBER)
    line = only_line(relayed.manager.usage_report())
    assert line["connected_seconds"] == 0 and line["connections"] == 0  # metered, nothing yet

    assert await panel_connect(relayed, relay_port(relayed), result["password"])
    assert await wait_until(lambda: relayed.radio_a.client_count == 1)
    link = relayed.manager.relay._links["k4a"].copy().pop()
    link.sent["member"] += 1000  # stand-ins for a real stream's bytes
    link.sent["radio"] += 250_000

    live = only_line(relayed.manager.usage_report())
    assert live["connections"] == 1
    assert live["bytes_down"] >= 250_000 and live["bytes_up"] >= 1000

    await relayed.manager.release("W1AW")
    assert await wait_until(lambda: relayed.manager.relay.link_count("k4a") == 0)
    links = relayed.db.usage_between(utcnow() - timedelta(hours=1), utcnow())[0]["links"]
    assert links[0]["disconnected_at"] is not None
    assert links[0]["from_addr"] == MEMBER
    assert links[0]["bytes_down"] >= 250_000


async def test_the_monitor_stores_live_traffic(relayed):  # noqa: F811
    result = await relayed.manager.request_assignment("W1AW", "k4a", MEMBER)
    assert await panel_connect(relayed, relay_port(relayed), result["password"])
    assert await wait_until(lambda: relayed.manager.relay.link_count("k4a") == 1)
    link = relayed.manager.relay._links["k4a"].copy().pop()
    link.sent["radio"] += 5_000_000

    await relayed.monitor.tick()

    stored = relayed.db.usage_between(utcnow() - timedelta(hours=1), utcnow())[0]["links"][0]
    assert stored["bytes_down"] >= 5_000_000 and stored["disconnected_at"] is None


async def test_report_filters_and_totals(server):
    server.add_user("K6YU")
    await server.manager.request_assignment("W1AW", "k4a", MEMBER)
    await server.manager.request_assignment("K6YU", "k4b", MEMBER)

    assert {line["callsign"] for line in server.manager.usage_report()["sessions"]} == {"W1AW", "K6YU"}
    assert only_line(server.manager.usage_report(callsign="k6yu"))["device_id"] == "k4b"
    assert only_line(server.manager.usage_report(device="K4 Alpha"))["callsign"] == "W1AW"
    totals = server.manager.usage_report()["totals"]
    assert {t["callsign"] for t in totals} == {"W1AW", "K6YU"}
    assert all(t["sessions"] == 1 for t in totals)
    assert all(t["bytes_down"] is None for t in totals)  # not relayed: unmeasured, not zero


async def test_a_session_overlapping_the_window_is_included(server):
    await server.manager.request_assignment("W1AW", "k4a", MEMBER)
    later = utcnow() + timedelta(hours=2)
    assert len(server.manager.usage_report(start=utcnow() + timedelta(hours=1), end=later)["sessions"]) == 1
    await server.manager.release("W1AW")
    assert server.manager.usage_report(start=utcnow() + timedelta(hours=1), end=later)["sessions"] == []


def test_window_defaults_to_the_last_day_and_is_capped():
    now = utcnow()
    assert report_window(None, None, now) == (now - timedelta(hours=24), now)
    report_window(now - timedelta(days=31), now, now)
    with pytest.raises(ValueError, match="at most 31 days"):
        report_window(now - timedelta(days=33), now, now)
    with pytest.raises(ValueError, match="end after"):
        report_window(now, now - timedelta(hours=1), now)


async def test_api_is_admin_only_and_refuses_long_windows(server, api):
    member = await api.get("/usage", headers=server.headers("W1AW"))
    assert member.status_code == 403

    ok = await api.get("/usage", headers=server.headers("ADMIN"))
    assert ok.status_code == 200 and ok.json()["retention_days"] == 365

    start = isoformat(utcnow() - timedelta(days=40))
    too_long = await api.get("/usage", params={"start": start}, headers=server.headers("ADMIN"))
    assert too_long.status_code == 400 and "31 days" in too_long.json()["detail"]


async def test_old_records_are_pruned_after_the_retention_period(server):
    await server.manager.request_assignment("W1AW", "k4a", MEMBER)
    await server.manager.release("W1AW")
    with server.db._lock:
        server.db._conn.execute(
            "UPDATE usage_sessions SET started_at = ?, ended_at = ?",
            (isoformat(utcnow() - timedelta(days=400)), isoformat(utcnow() - timedelta(days=399))),
        )
        server.db._conn.commit()

    server.config.usage.retention_days = 0  # 0 keeps everything
    assert server.manager.prune_usage(force=True) == 0
    server.config.usage.retention_days = 365
    assert server.manager.prune_usage(force=True) == 1
    assert server.manager.prune_usage() == 0  # hourly at most


def test_parse_relay_disconnect():
    detail = (
        "k4a from 203.0.113.5 after 1h05m: session ended; member sent 12.5 MB (last 0.1s before), "
        "radio sent 1.5 KB (last 0.0s before)"
    )
    record = parse_relay_disconnect(detail)
    assert record.radio_id == "k4a" and record.addr == "203.0.113.5"
    assert record.seconds == 3900
    assert record.bytes_up == int(12.5 * 1024 * 1024) and record.bytes_down == 1536
    assert parse_relay_disconnect("k4a: cannot reach 10.0.0.11:9204") is None


def test_history_is_filled_in_when_the_record_is_first_created(tmp_path):
    """A database from before the usage record gets it from the assignments
    and the relay's audit rows."""
    path = tmp_path / "old.db"
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.executescript("DROP TABLE usage_links; DROP TABLE usage_sessions;")
    start = utcnow() - timedelta(days=2)
    end = start + timedelta(hours=2)
    rows = [
        ("k4a", "W1AW", start, end, "released"),
        ("k4b", "K6YU", start, end, "failed"),  # never became a session
    ]
    for radio, call, a, b, state in rows:
        conn.execute(
            "INSERT INTO assignments (radio_id, callsign, password, started_at, expires_at, state, ended_at)"
            " VALUES (?, ?, 'x', ?, ?, ?, ?)",
            (radio, call, isoformat(a), isoformat(b), state, isoformat(b)),
        )
    conn.execute(
        "INSERT INTO audit (timestamp, actor, action, detail) VALUES (?, 'W1AW', 'relay.disconnect', ?)",
        (
            isoformat(start + timedelta(hours=1)),
            (
                "k4a from 203.0.113.5 after 30m00s: member closed the link; "
                "member sent 2.0 MB (last 0.1s before), radio sent 100.0 MB (last 0.1s before)"
            ),
        ),
    )
    conn.commit()
    conn.close()

    db = Database(path)
    sessions = db.usage_between(start - timedelta(hours=1), end + timedelta(hours=1))
    assert [(s["callsign"], s["ended_how"]) for s in sessions] == [("W1AW", "released")]
    link = sessions[0]["links"][0]
    assert link["bytes_down"] == 100 * 1024 * 1024
    assert link["connected_at"] == isoformat(start + timedelta(minutes=30))

    db.close()
    again = Database(path)  # not filled in twice
    assert len(again.usage_between(start - timedelta(hours=1), end + timedelta(hours=1))[0]["links"]) == 1
    again.close()


def test_a_link_left_open_by_a_stopped_server_is_closed_on_restart(tmp_path):
    db = Database(tmp_path / "k4cm.db")
    claim = db.claim_radio("k4a", "W1AW", "pw", utcnow() + timedelta(hours=1))
    assert db.activate(claim.id, metered=True)
    link_id = db.open_usage_link(claim.id, MEMBER)
    db.update_usage_link(link_id, 10, 20)
    db.close()

    db = Database(tmp_path / "k4cm.db")
    link = db.usage_between(utcnow() - timedelta(hours=1), utcnow())[0]["links"][0]
    assert link["disconnected_at"] == link["last_seen_at"]
    db.close()
