"""The probe record: refused relay connections, refused API keys and requests
for unknown paths, counted per source and hour, and the report built on it."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from test_relay import (  # noqa: F401
    ELSEWHERE,
    MEMBER,
    panel_connect,
    relay_port,
    relayed,
    wait_until,
)

from k4cm.models import isoformat, utcnow
from k4cm.server.db import Database
from k4cm.server.probes import parse_auth_failure


def by_source(report, source):
    return next(s for s in report["sources"] if s["source"] == source)


async def test_a_relay_connection_with_no_session_is_counted(relayed):  # noqa: F811
    for _ in range(3):
        assert not await panel_connect(relayed, relay_port(relayed), "guess")
    assert await wait_until(lambda: relayed.manager.probe_report()["totals"]["attempts"] >= 3)

    report = relayed.manager.probe_report()
    entry = by_source(report, MEMBER)
    assert entry["attempts"] == 3
    assert [(h["target"], h["reason"]) for h in entry["hits"]] == [("relay k4a", "no active session")]
    assert report["totals"]["by_target"] == {"relay k4a": 3}


async def test_a_relay_connection_from_the_wrong_address_names_the_session(relayed):  # noqa: F811
    result = await relayed.manager.request_assignment("W1AW", "k4a", ELSEWHERE)
    assert not await panel_connect(relayed, relay_port(relayed), result["password"])
    assert await wait_until(lambda: relayed.manager.probe_report()["sources"])

    hit = by_source(relayed.manager.probe_report(), MEMBER)["hits"][0]
    assert hit["reason"] == "not the session member's address"
    assert hit["sample"] == "W1AW's session"


async def test_refused_keys_and_unknown_paths_are_counted(server, api):
    await api.get("/me")
    await api.get("/me", headers={"Authorization": "Bearer wrong"})
    await api.get("/wp-login.php")
    await api.get("/.env")
    # A real route's 404 is not a probe.
    missing = await api.delete("/users/NOBODY", headers=server.headers("ADMIN"))
    assert missing.status_code == 404

    entry = server.manager.probe_report()["sources"][0]
    assert entry["attempts"] == 4
    hits = {(h["reason"], h["attempts"]) for h in entry["hits"]}
    assert hits == {("no bearer credentials", 1), ("unknown API key", 1), ("unknown path", 2)}
    path_hit = next(h for h in entry["hits"] if h["reason"] == "unknown path")
    assert path_hit["sample"] == "/.env"  # the latest


async def test_attempts_are_one_row_per_hour(server):
    for _ in range(50):
        server.db.record_probe("198.51.100.9", "api", "unknown path", "/x")
    rows = server.db.probes_between(utcnow() - timedelta(hours=1), utcnow())
    assert len(rows) == 1 and rows[0]["attempts"] == 50


async def test_an_address_a_member_used_is_marked(server):
    await server.manager.request_assignment("W1AW", "k4a", "192.0.2.44")
    server.db.record_probe("192.0.2.44", "relay k4a", "no active session")
    server.db.record_probe("198.51.100.9", "api", "unknown path")
    report = server.manager.probe_report()
    assert by_source(report, "192.0.2.44")["members"] == ["W1AW"]
    assert by_source(report, "198.51.100.9")["members"] == []


async def test_the_window_and_source_filter(server):
    old = utcnow() - timedelta(days=3)
    server.db.record_probe("198.51.100.9", "api", "unknown path", at=old)
    server.db.record_probe("198.51.100.10", "api", "unknown path")
    assert [s["source"] for s in server.manager.probe_report()["sources"]] == ["198.51.100.10"]
    week = server.manager.probe_report(start=utcnow() - timedelta(days=7))
    assert {s["source"] for s in week["sources"]} == {"198.51.100.9", "198.51.100.10"}
    only = server.manager.probe_report(start=utcnow() - timedelta(days=7), source="198.51.100.9")
    assert [s["source"] for s in only["sources"]] == ["198.51.100.9"]


async def test_api_is_admin_only(server, api):
    assert (await api.get("/probes", headers=server.headers("W1AW"))).status_code == 403
    ok = await api.get("/probes", headers=server.headers("ADMIN"))
    assert ok.status_code == 200 and ok.json()["retention_days"] == 365
    start = isoformat(utcnow() - timedelta(days=40))
    too_long = await api.get("/probes", params={"start": start}, headers=server.headers("ADMIN"))
    assert too_long.status_code == 400


async def test_old_probe_counts_are_pruned(server):
    server.db.record_probe("198.51.100.9", "api", "unknown path", at=utcnow() - timedelta(days=400))
    server.db.record_probe("198.51.100.10", "api", "unknown path")
    server.manager.prune_usage(force=True)
    rows = server.db.probes_between(utcnow() - timedelta(days=500), utcnow())
    assert [r["source"] for r in rows] == ["198.51.100.10"]


def test_parse_auth_failure():
    assert parse_auth_failure("unknown API key (attempt 12)") == "unknown API key"
    assert parse_auth_failure("disabled account K6YU (attempt 1)") == "disabled account K6YU"


def test_refused_keys_already_audited_are_filled_in(tmp_path):
    path = tmp_path / "old.db"
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE probes")
    when = utcnow() - timedelta(hours=5)
    for n in (1, 2):
        conn.execute(
            "INSERT INTO audit (timestamp, actor, action, detail) VALUES (?, '198.51.100.9', 'auth.failed', ?)",
            (isoformat(when), f"unknown API key (attempt {n})"),
        )
    conn.commit()
    conn.close()

    db = Database(path)
    rows = db.probes_between(when - timedelta(hours=1), utcnow())
    assert [(r["source"], r["reason"], r["attempts"]) for r in rows] == [("198.51.100.9", "unknown API key", 2)]
    db.close()
    again = Database(path)  # not filled in twice
    assert again.probes_between(when - timedelta(hours=1), utcnow())[0]["attempts"] == 2
    again.close()
