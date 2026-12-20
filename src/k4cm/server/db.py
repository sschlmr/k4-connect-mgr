"""SQLite storage: users, assignments, per-radio wait queues, bookings, audit
trail, and the usage record.

Radios are not stored here — they come from the server config file.

Allocation is race-free by construction: a request claims a radio by inserting
a PENDING row, and partial unique indexes let at most one PENDING-or-ACTIVE row
exist per radio and per callsign. Two simultaneous requests cannot both win,
whatever the interleaving — the loser's INSERT fails and becomes ClaimConflict.
Every later state change is conditional on the state it expects, so a session
that someone else has already ended is never ended (or extended) again.

There is no migration framework: the schema is CREATE ... IF NOT EXISTS, and
the few columns added since 0.1.0 are back-filled by `_add_missing_columns`.

The usage record (`usage_sessions`, `usage_links`) is kept apart from the audit
trail so it can be reported and pruned on its own terms. A radio session's row
is opened and closed by the same statements that activate and end the
assignment, so no path that ends a session can leave it open. When the tables
are first created they are filled from the assignments and the relay's
`relay.disconnect` audit rows, so the report covers history from day one.

The probe record (`probes`, see probes.py) counts refused connections per hour
and source rather than one row each, since scanners make thousands. It is
filled from the `auth.failed` audit rows when first created.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from ..models import (
    LIVE_STATES,
    Assignment,
    AssignmentState,
    AuditEntry,
    Booking,
    BookingException,
    BookingKind,
    BookingMode,
    Device,
    QueueEntry,
    User,
    isoformat,
    parse_dt,
    utcnow,
)
from .probes import SAMPLE_MAX, hour_of, parse_auth_failure
from .usage import parse_relay_disconnect

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    callsign     TEXT PRIMARY KEY,
    api_key_hash TEXT NOT NULL UNIQUE,
    is_admin     INTEGER NOT NULL DEFAULT 0,
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    radio_id    TEXT NOT NULL,
    callsign    TEXT NOT NULL,
    password    TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    state       TEXT NOT NULL,
    acked       INTEGER NOT NULL DEFAULT 0,
    ended_at    TEXT,
    end_reason  TEXT NOT NULL DEFAULT '',
    client_addr TEXT
);
CREATE INDEX IF NOT EXISTS idx_assignments_state ON assignments(state);
CREATE INDEX IF NOT EXISTS idx_assignments_radio ON assignments(radio_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_assignment_radio
    ON assignments(radio_id) WHERE state IN ('pending', 'active');
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_assignment_callsign
    ON assignments(callsign) WHERE state IN ('pending', 'active');

CREATE TABLE IF NOT EXISTS queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    radio_id     TEXT NOT NULL,
    callsign     TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    offered_at   TEXT,
    UNIQUE(radio_id, callsign)
);

CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit(timestamp);

CREATE TABLE IF NOT EXISTS bookings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    radio_id           TEXT NOT NULL,
    owner              TEXT NOT NULL,
    kind               TEXT NOT NULL,
    mode               TEXT NOT NULL,
    tz                 TEXT NOT NULL,
    start              TEXT NOT NULL,
    duration_minutes   INTEGER NOT NULL,
    rrule              TEXT,
    created_at         TEXT NOT NULL,
    ending_notice_sent INTEGER NOT NULL DEFAULT 0,
    reason             TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bookings_radio ON bookings(radio_id);

CREATE TABLE IF NOT EXISTS booking_exceptions (
    booking_id           INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    occ_date             TEXT NOT NULL,
    action               TEXT NOT NULL,
    reason               TEXT NOT NULL DEFAULT '',
    new_start            TEXT,
    new_duration_minutes INTEGER,
    blocked_by           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (booking_id, occ_date)
);

CREATE TABLE IF NOT EXISTS occurrence_state (
    booking_id      INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    occ_date        TEXT NOT NULL,
    auto_started_at TEXT,
    PRIMARY KEY (booking_id, occ_date)
);

CREATE TABLE IF NOT EXISTS notices (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    callsign   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    message    TEXT NOT NULL,
    read_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_notices_callsign ON notices(callsign, read_at);

-- Who used which piece of site equipment, and when. device_kind is 'radio'
-- today; antennas, amplifiers and tuners get their own kinds in the same table.
-- metered: whether traffic was measured (a radio relayed through this server).
CREATE TABLE IF NOT EXISTS usage_sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    device_kind   TEXT NOT NULL,
    device_id     TEXT NOT NULL,
    callsign      TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    ended_how     TEXT NOT NULL DEFAULT '',
    metered       INTEGER NOT NULL DEFAULT 0,
    assignment_id INTEGER UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_usage_sessions_time ON usage_sessions(started_at);

-- Each connection made during a session, with the bytes it carried each way:
-- up is member -> device, down is device -> member. last_seen_at is refreshed
-- while the link is open, so a server restart leaves a sensible end time.
CREATE TABLE IF NOT EXISTS usage_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    usage_id        INTEGER NOT NULL REFERENCES usage_sessions(id) ON DELETE CASCADE,
    connected_at    TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    disconnected_at TEXT,
    from_addr       TEXT,
    bytes_up        INTEGER NOT NULL DEFAULT 0,
    bytes_down      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_links_usage ON usage_links(usage_id);

-- Connections and requests turned away (scanners, mostly), counted per hour,
-- source address, target ('api' or 'relay <radio>') and reason. sample is the
-- latest example of what was asked for (a path, or whose session it was).
CREATE TABLE IF NOT EXISTS probes (
    hour       TEXT NOT NULL,
    source     TEXT NOT NULL,
    target     TEXT NOT NULL,
    reason     TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    sample     TEXT,
    PRIMARY KEY (hour, source, target, reason)
);
CREATE INDEX IF NOT EXISTS idx_probes_last_seen ON probes(last_seen);

-- One-time codes that sign a phone in (devices.py). Only the hash is kept;
-- a code is spent by setting used_at, in the same statement that checks it.
CREATE TABLE IF NOT EXISTS pairing_codes (
    code_hash  TEXT PRIMARY KEY,
    callsign   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT
);

-- Phones and tablets signed in to the phone page, each with its own token
-- (hashed) carried in a cookie. Revoked rows are kept for the record.
CREATE TABLE IF NOT EXISTS devices (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    callsign     TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_addr    TEXT,
    revoked_at   TEXT,
    revoked_how  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_devices_callsign ON devices(callsign);
"""

# Columns added after the first release: (table, column, declaration). Existing
# databases get them via ALTER TABLE on open; new ones already have them.
ADDED_COLUMNS = [
    ("assignments", "client_addr", "TEXT"),
    ("bookings", "reason", "TEXT NOT NULL DEFAULT ''"),
]


def _to_user(row: sqlite3.Row) -> User:
    return User(
        callsign=row["callsign"],
        api_key_hash=row["api_key_hash"],
        is_admin=bool(row["is_admin"]),
        enabled=bool(row["enabled"]),
    )


def _to_assignment(row: sqlite3.Row) -> Assignment:
    return Assignment(
        id=row["id"],
        radio_id=row["radio_id"],
        callsign=row["callsign"],
        password=row["password"],
        started_at=parse_dt(row["started_at"]),
        expires_at=parse_dt(row["expires_at"]),
        state=AssignmentState(row["state"]),
        acked=bool(row["acked"]),
        ended_at=parse_dt(row["ended_at"]) if row["ended_at"] else None,
        end_reason=row["end_reason"],
        client_addr=row["client_addr"],
    )


def _to_device(row: sqlite3.Row) -> Device:
    return Device(
        id=row["id"],
        callsign=row["callsign"],
        name=row["name"],
        created_at=parse_dt(row["created_at"]),
        last_seen_at=parse_dt(row["last_seen_at"]),
        last_addr=row["last_addr"],
        revoked_at=parse_dt(row["revoked_at"]) if row["revoked_at"] else None,
        revoked_how=row["revoked_how"],
    )


def _to_queue_entry(row: sqlite3.Row) -> QueueEntry:
    return QueueEntry(
        id=row["id"],
        radio_id=row["radio_id"],
        callsign=row["callsign"],
        requested_at=parse_dt(row["requested_at"]),
        offered_at=parse_dt(row["offered_at"]) if row["offered_at"] else None,
    )


def _local(value: str | None) -> datetime | None:
    """Booking times are naive local wall-clock times, stored without offset."""
    return datetime.fromisoformat(value) if value else None


def _local_text(value: datetime | None) -> str | None:
    return value.replace(tzinfo=None).isoformat(timespec="minutes") if value else None


def _to_booking(row: sqlite3.Row) -> Booking:
    return Booking(
        id=row["id"],
        radio_id=row["radio_id"],
        owner=row["owner"],
        kind=BookingKind(row["kind"]),
        mode=BookingMode(row["mode"]),
        tz=row["tz"],
        start=_local(row["start"]),
        duration_minutes=row["duration_minutes"],
        rrule=row["rrule"],
        created_at=parse_dt(row["created_at"]),
        ending_notice_sent=bool(row["ending_notice_sent"]),
        reason=row["reason"],
    )


def _to_exception(row: sqlite3.Row) -> BookingException:
    return BookingException(
        booking_id=row["booking_id"],
        occ_date=row["occ_date"],
        action=row["action"],
        reason=row["reason"],
        new_start=_local(row["new_start"]),
        new_duration_minutes=row["new_duration_minutes"],
        blocked_by=row["blocked_by"],
    )


_LIVE = tuple(s.value for s in LIVE_STATES)


class ClaimConflict(Exception):
    """The radio or the caller already has a live session; the claim was refused."""


class Database:
    """Thread-safe SQLite wrapper. Operations are short, so one connection
    guarded by a lock is simpler and fast enough for a club-sized site."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # Bumped on every booking write, so cached schedules know they are stale.
        self.bookings_rev = 0
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.initialize()

    def initialize(self) -> None:
        with self._lock:
            new_usage = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'usage_sessions'"
            ).fetchone() is None
            new_probes = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'probes'"
            ).fetchone() is None
            self._conn.executescript(SCHEMA)
            self._add_missing_columns()
            if new_usage:
                self._backfill_usage()
            if new_probes:
                self._backfill_probes()
            # Links still open belong to a server that stopped without closing
            # them: they ended no later than they were last seen.
            self._conn.execute(
                "UPDATE usage_links SET disconnected_at = last_seen_at WHERE disconnected_at IS NULL"
            )
            self._conn.commit()

    def _backfill_usage(self) -> None:
        """Fill the new usage tables from what was recorded before they existed."""
        rows = self._conn.execute(
            "SELECT * FROM assignments WHERE state NOT IN (?, ?) ORDER BY id",
            (AssignmentState.PENDING.value, AssignmentState.FAILED.value),
        ).fetchall()
        for row in rows:
            ended = row["state"] != AssignmentState.ACTIVE.value
            self._conn.execute(
                "INSERT INTO usage_sessions (device_kind, device_id, callsign, started_at, ended_at,"
                " ended_how, metered, assignment_id) VALUES ('radio', ?, ?, ?, ?, ?, 0, ?)",
                (
                    row["radio_id"],
                    row["callsign"],
                    row["started_at"],
                    row["ended_at"] if ended else None,
                    row["state"] if ended else "",
                    row["id"],
                ),
            )
        for audit in self._conn.execute(
            "SELECT * FROM audit WHERE action = 'relay.disconnect' ORDER BY id"
        ).fetchall():
            link = parse_relay_disconnect(audit["detail"])
            if link is None:
                continue
            ended_at = parse_dt(audit["timestamp"])
            connected_at = ended_at - timedelta(seconds=link.seconds)
            session = self._conn.execute(
                "SELECT id FROM usage_sessions WHERE device_id = ? AND callsign = ? AND started_at <= ?"
                " AND (ended_at IS NULL OR ended_at >= ?) ORDER BY started_at DESC LIMIT 1",
                (link.radio_id, audit["actor"], isoformat(ended_at), isoformat(connected_at)),
            ).fetchone()
            if session is None:
                continue
            self._conn.execute(
                "INSERT INTO usage_links (usage_id, connected_at, last_seen_at, disconnected_at,"
                " from_addr, bytes_up, bytes_down) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    session["id"],
                    isoformat(connected_at),
                    audit["timestamp"],
                    audit["timestamp"],
                    link.addr,
                    link.bytes_up,
                    link.bytes_down,
                ),
            )
            self._conn.execute("UPDATE usage_sessions SET metered = 1 WHERE id = ?", (session["id"],))

    def _backfill_probes(self) -> None:
        """Fill the probe record from the `auth.failed` audit rows. Relay
        refusals were only logged before, so they start now."""
        for audit in self._conn.execute(
            "SELECT * FROM audit WHERE action = 'auth.failed' ORDER BY id"
        ).fetchall():
            self._add_probe(audit["actor"], "api", parse_auth_failure(audit["detail"]), None,
                            parse_dt(audit["timestamp"]))

    def _add_missing_columns(self) -> None:
        for table, column, declaration in ADDED_COLUMNS:
            existing = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- users -------------------------------------------------------------

    def create_user(self, callsign: str, api_key_hash: str, is_admin: bool = False) -> User:
        callsign = callsign.strip().upper()
        with self._lock:
            self._conn.execute(
                "INSERT INTO users (callsign, api_key_hash, is_admin, enabled, created_at)"
                " VALUES (?, ?, ?, 1, ?)",
                (callsign, api_key_hash, int(is_admin), isoformat(utcnow())),
            )
            self._conn.commit()
        return User(callsign=callsign, api_key_hash=api_key_hash, is_admin=is_admin, enabled=True)

    def get_user(self, callsign: str) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE callsign = ?", (callsign.strip().upper(),)
            ).fetchone()
        return _to_user(row) if row else None

    def get_user_by_key_hash(self, api_key_hash: str) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE api_key_hash = ?", (api_key_hash,)
            ).fetchone()
        return _to_user(row) if row else None

    def list_users(self) -> list[User]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM users ORDER BY callsign").fetchall()
        return [_to_user(r) for r in rows]

    def delete_user(self, callsign: str) -> bool:
        """Remove a member, with their phone sign-ins and unused pairing codes."""
        callsign = callsign.strip().upper()
        with self._lock:
            cur = self._conn.execute("DELETE FROM users WHERE callsign = ?", (callsign,))
            self._conn.execute("DELETE FROM devices WHERE callsign = ?", (callsign,))
            self._conn.execute("DELETE FROM pairing_codes WHERE callsign = ?", (callsign,))
            self._conn.commit()
        return cur.rowcount > 0

    def set_user_key(self, callsign: str, api_key_hash: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET api_key_hash = ? WHERE callsign = ?",
                (api_key_hash, callsign.strip().upper()),
            )
            self._conn.commit()
        return cur.rowcount > 0

    def set_user_enabled(self, callsign: str, enabled: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET enabled = ? WHERE callsign = ?",
                (int(enabled), callsign.strip().upper()),
            )
            self._conn.commit()
        return cur.rowcount > 0

    def count_admins(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE is_admin = 1"
            ).fetchone()
        return int(row["n"])

    # -- assignments -------------------------------------------------------

    def claim_radio(
        self,
        radio_id: str,
        callsign: str,
        password: str,
        expires_at: datetime,
        client_addr: str | None = None,
    ) -> Assignment:
        """Atomically reserve a radio for a caller as a PENDING session.

        Raises ClaimConflict if the radio or the caller already has a pending
        or active session — the unique indexes decide, not a prior SELECT.
        """
        now = utcnow()
        with self._lock:
            try:
                cur = self._conn.execute(
                    "INSERT INTO assignments"
                    " (radio_id, callsign, password, started_at, expires_at, state, acked, client_addr)"
                    " VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        radio_id,
                        callsign,
                        password,
                        isoformat(now),
                        isoformat(expires_at),
                        AssignmentState.PENDING.value,
                        client_addr,
                    ),
                )
            except sqlite3.IntegrityError as e:
                self._conn.rollback()
                raise ClaimConflict(f"{radio_id} or {callsign} already has a live session") from e
            self._conn.commit()
            assignment_id = int(cur.lastrowid)
        return Assignment(
            id=assignment_id,
            radio_id=radio_id,
            callsign=callsign,
            password=password,
            started_at=now,
            expires_at=expires_at,
            state=AssignmentState.PENDING,
            client_addr=client_addr,
        )

    def activate(self, assignment_id: int, metered: bool = False) -> bool:
        """PENDING -> ACTIVE, opening the session's usage row. False if the
        claim was abandoned in the meantime. `metered`: the radio is relayed,
        so its traffic will be counted."""
        with self._lock:
            if not self._transition(assignment_id, AssignmentState.PENDING, AssignmentState.ACTIVE, commit=False):
                return False
            self._conn.execute(
                "INSERT INTO usage_sessions (device_kind, device_id, callsign, started_at, metered, assignment_id)"
                " SELECT 'radio', radio_id, callsign, started_at, ?, id FROM assignments WHERE id = ?",
                (int(metered), assignment_id),
            )
            self._conn.commit()
        return True

    def get_assignment(self, assignment_id: int) -> Assignment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE id = ?", (assignment_id,)
            ).fetchone()
        return _to_assignment(row) if row else None

    def live_assignment_for_callsign(self, callsign: str) -> Assignment | None:
        """The caller's pending or active session, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE callsign = ? AND state IN (?, ?)",
                (callsign, *_LIVE),
            ).fetchone()
        return _to_assignment(row) if row else None

    def live_assignment_for_radio(self, radio_id: str) -> Assignment | None:
        """The session occupying a radio (pending or active), if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM assignments WHERE radio_id = ? AND state IN (?, ?)",
                (radio_id, *_LIVE),
            ).fetchone()
        return _to_assignment(row) if row else None

    def active_assignments(self) -> list[Assignment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM assignments WHERE state = ? ORDER BY id",
                (AssignmentState.ACTIVE.value,),
            ).fetchall()
        return [_to_assignment(r) for r in rows]

    def pending_assignments(self, started_before: datetime) -> list[Assignment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM assignments WHERE state = ? AND started_at < ? ORDER BY id",
                (AssignmentState.PENDING.value, isoformat(started_before)),
            ).fetchall()
        return [_to_assignment(r) for r in rows]

    def list_assignments(self, limit: int = 100) -> list[Assignment]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM assignments ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_to_assignment(r) for r in rows]

    def _transition(
        self,
        assignment_id: int,
        from_state: AssignmentState,
        to_state: AssignmentState,
        reason: str = "",
        commit: bool = True,
    ) -> bool:
        ended = to_state not in LIVE_STATES
        ended_at = isoformat(utcnow()) if ended else None
        with self._lock:
            cur = self._conn.execute(
                "UPDATE assignments SET state = ?, ended_at = ?, end_reason = ?"
                " WHERE id = ? AND state = ?",
                (to_state.value, ended_at, reason, assignment_id, from_state.value),
            )
            if cur.rowcount == 1 and ended:
                self._conn.execute(
                    "UPDATE usage_sessions SET ended_at = ?, ended_how = ?"
                    " WHERE assignment_id = ? AND ended_at IS NULL",
                    (ended_at, to_state.value, assignment_id),
                )
            if commit:
                self._conn.commit()
        return cur.rowcount == 1

    def finish_assignment(
        self,
        assignment_id: int,
        state: AssignmentState,
        reason: str = "",
        from_state: AssignmentState = AssignmentState.ACTIVE,
    ) -> bool:
        """End a session. False if it was no longer in `from_state` — someone
        else ended it first — in which case nothing is changed."""
        return self._transition(assignment_id, from_state, state, reason)

    def set_acked(self, assignment_id: int, acked: bool = True) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE assignments SET acked = ? WHERE id = ?", (int(acked), assignment_id)
            )
            self._conn.commit()

    def set_expiry(self, assignment_id: int, expires_at: datetime) -> bool:
        """Move an active session's deadline. False if it has already ended."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE assignments SET expires_at = ?, acked = 0 WHERE id = ? AND state = ?",
                (isoformat(expires_at), assignment_id, AssignmentState.ACTIVE.value),
            )
            self._conn.commit()
        return cur.rowcount == 1

    def set_client_addr(self, assignment_id: int, client_addr: str) -> bool:
        """Record where a live session's member is calling from. False if the
        session has ended or the address is unchanged."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE assignments SET client_addr = ?"
                " WHERE id = ? AND state IN (?, ?) AND client_addr IS NOT ?",
                (client_addr, assignment_id, *_LIVE, client_addr),
            )
            self._conn.commit()
        return cur.rowcount == 1

    def set_password(self, assignment_id: int, password: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE assignments SET password = ? WHERE id = ?", (password, assignment_id)
            )
            self._conn.commit()

    # -- queue -------------------------------------------------------------

    def enqueue(self, radio_id: str, callsign: str) -> QueueEntry:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO queue (radio_id, callsign, requested_at)"
                " VALUES (?, ?, ?)",
                (radio_id, callsign, isoformat(utcnow())),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM queue WHERE radio_id = ? AND callsign = ?", (radio_id, callsign)
            ).fetchone()
        return _to_queue_entry(row)

    def dequeue(self, radio_id: str, callsign: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM queue WHERE radio_id = ? AND callsign = ?", (radio_id, callsign)
            )
            self._conn.commit()
        return cur.rowcount > 0

    def remove_queue_entry(self, entry_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM queue WHERE id = ?", (entry_id,))
            self._conn.commit()

    def queue_for_radio(self, radio_id: str) -> list[QueueEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM queue WHERE radio_id = ? ORDER BY id", (radio_id,)
            ).fetchall()
        return [_to_queue_entry(r) for r in rows]

    def queue_entry_for_callsign(self, callsign: str) -> QueueEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM queue WHERE callsign = ? ORDER BY id LIMIT 1", (callsign,)
            ).fetchone()
        return _to_queue_entry(row) if row else None

    def queue_position(self, radio_id: str, callsign: str) -> int | None:
        for index, entry in enumerate(self.queue_for_radio(radio_id), start=1):
            if entry.callsign == callsign:
                return index
        return None

    def queue_depth(self, radio_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE radio_id = ?", (radio_id,)
            ).fetchone()
        return int(row["n"])

    def set_offer(self, entry_id: int, offered_at: datetime | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE queue SET offered_at = ? WHERE id = ?",
                (isoformat(offered_at) if offered_at else None, entry_id),
            )
            self._conn.commit()

    def outstanding_offers(self) -> list[QueueEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM queue WHERE offered_at IS NOT NULL ORDER BY id"
            ).fetchall()
        return [_to_queue_entry(r) for r in rows]

    def offer_for_radio(self, radio_id: str) -> QueueEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM queue WHERE radio_id = ? AND offered_at IS NOT NULL LIMIT 1",
                (radio_id,),
            ).fetchone()
        return _to_queue_entry(row) if row else None

    # -- bookings ----------------------------------------------------------

    def create_booking(self, booking: Booking, exceptions: list[BookingException] = ()) -> Booking:
        """Insert a booking and its initial exceptions (dates skipped for
        conflicts) in one transaction. Returns it with its new id."""
        with self._lock:
            try:
                cur = self._conn.execute(
                    "INSERT INTO bookings (radio_id, owner, kind, mode, tz, start, duration_minutes,"
                    " rrule, created_at, ending_notice_sent, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        booking.radio_id,
                        booking.owner,
                        booking.kind.value,
                        booking.mode.value,
                        booking.tz,
                        _local_text(booking.start),
                        booking.duration_minutes,
                        booking.rrule,
                        isoformat(booking.created_at),
                        int(booking.ending_notice_sent),
                        booking.reason,
                    ),
                )
                booking_id = int(cur.lastrowid)
                for exc in exceptions:
                    self._put_exception(booking_id, exc)
            except sqlite3.Error:
                self._conn.rollback()
                raise
            self.bookings_rev += 1
            self._conn.commit()
        booking.id = booking_id
        return booking

    def update_booking(self, booking: Booking) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE bookings SET radio_id = ?, mode = ?, tz = ?, start = ?, duration_minutes = ?,"
                " rrule = ?, ending_notice_sent = ?, reason = ? WHERE id = ?",
                (
                    booking.radio_id,
                    booking.mode.value,
                    booking.tz,
                    _local_text(booking.start),
                    booking.duration_minutes,
                    booking.rrule,
                    int(booking.ending_notice_sent),
                    booking.reason,
                    booking.id,
                ),
            )
            self.bookings_rev += 1
            self._conn.commit()
        return cur.rowcount == 1

    def get_booking(self, booking_id: int) -> Booking | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        return _to_booking(row) if row else None

    def list_bookings(self, radio_id: str | None = None, owner: str | None = None) -> list[Booking]:
        clauses, params = [], []
        if radio_id:
            clauses.append("radio_id = ?")
            params.append(radio_id)
        if owner:
            clauses.append("owner = ?")
            params.append(owner.strip().upper())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM bookings{where} ORDER BY id", params).fetchall()
        return [_to_booking(r) for r in rows]

    def delete_booking(self, booking_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
            self.bookings_rev += 1
            self._conn.commit()
        return cur.rowcount == 1

    def _put_exception(self, booking_id: int, exc: BookingException) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO booking_exceptions (booking_id, occ_date, action, reason,"
            " new_start, new_duration_minutes, blocked_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                booking_id,
                exc.occ_date,
                exc.action,
                exc.reason,
                _local_text(exc.new_start),
                exc.new_duration_minutes,
                exc.blocked_by,
            ),
        )

    def put_exception(self, exc: BookingException) -> None:
        with self._lock:
            self._put_exception(exc.booking_id, exc)
            self.bookings_rev += 1
            self._conn.commit()

    def delete_exceptions(
        self, booking_id: int, reason: str | None = None, from_date: str | None = None
    ) -> None:
        clauses, params = ["booking_id = ?"], [booking_id]
        if reason is not None:
            clauses.append("reason = ?")
            params.append(reason)
        if from_date is not None:
            clauses.append("occ_date >= ?")
            params.append(from_date)
        with self._lock:
            self._conn.execute(f"DELETE FROM booking_exceptions WHERE {' AND '.join(clauses)}", params)
            self.bookings_rev += 1
            self._conn.commit()

    def exceptions_for(self, booking_id: int) -> list[BookingException]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM booking_exceptions WHERE booking_id = ? ORDER BY occ_date", (booking_id,)
            ).fetchall()
        return [_to_exception(r) for r in rows]

    def all_exceptions(self) -> dict[int, list[BookingException]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM booking_exceptions ORDER BY occ_date").fetchall()
        result: dict[int, list[BookingException]] = {}
        for row in rows:
            result.setdefault(row["booking_id"], []).append(_to_exception(row))
        return result

    def mark_auto_started(self, booking_id: int, occ_date: str) -> bool:
        """Record that an auto-session was opened for this occurrence. False if
        one already was, so the monitor never opens it twice."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO occurrence_state (booking_id, occ_date, auto_started_at)"
                " VALUES (?, ?, ?)",
                (booking_id, occ_date, isoformat(utcnow())),
            )
            self._conn.commit()
        return cur.rowcount == 1

    def auto_started(self, booking_id: int, occ_date: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM occurrence_state WHERE booking_id = ? AND occ_date = ?",
                (booking_id, occ_date),
            ).fetchone()
        return row is not None

    # -- notices -----------------------------------------------------------

    def add_notice(self, callsign: str, message: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO notices (callsign, created_at, message) VALUES (?, ?, ?)",
                (callsign.strip().upper(), isoformat(utcnow()), message),
            )
            self._conn.commit()

    def take_notices(self, callsign: str) -> list[dict]:
        """Unread notices for a member, marked read as they are returned."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notices WHERE callsign = ? AND read_at IS NULL ORDER BY id",
                (callsign.strip().upper(),),
            ).fetchall()
            if rows:
                self._conn.execute(
                    "UPDATE notices SET read_at = ? WHERE callsign = ? AND read_at IS NULL",
                    (isoformat(utcnow()), callsign.strip().upper()),
                )
                self._conn.commit()
        return [{"created_at": r["created_at"], "message": r["message"]} for r in rows]

    def recent_notices(self, callsign: str, since: datetime) -> list[dict]:
        """Notices since `since`, read or not, without marking them read: for
        the phone page, so the CLI watcher still receives them (take_notices)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notices WHERE callsign = ? AND created_at >= ? ORDER BY id",
                (callsign.strip().upper(), isoformat(since)),
            ).fetchall()
        return [{"id": r["id"], "created_at": r["created_at"], "message": r["message"]} for r in rows]

    # -- phone sign-ins ----------------------------------------------------

    def create_pairing_code(self, code_hash: str, callsign: str, expires_at: datetime) -> None:
        now = utcnow()
        with self._lock:
            # Codes are short-lived; anything a day past its expiry is clutter.
            self._conn.execute(
                "DELETE FROM pairing_codes WHERE expires_at < ?", (isoformat(now - timedelta(days=1)),)
            )
            self._conn.execute(
                "INSERT INTO pairing_codes (code_hash, callsign, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (code_hash, callsign.strip().upper(), isoformat(now), isoformat(expires_at)),
            )
            self._conn.commit()

    def spend_pairing_code(self, code_hash: str, now: datetime | None = None) -> str | None:
        """Mark a valid, unused, unexpired code as used and return its callsign.
        The check and the marking are one statement, so a code works once."""
        now = now or utcnow()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE pairing_codes SET used_at = ?"
                " WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (isoformat(now), code_hash, isoformat(now)),
            )
            if cur.rowcount != 1:
                self._conn.commit()
                return None
            row = self._conn.execute(
                "SELECT callsign FROM pairing_codes WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            self._conn.commit()
        return row["callsign"]

    def create_device(self, callsign: str, token_hash: str, name: str, addr: str | None) -> Device:
        now = isoformat(utcnow())
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO devices (callsign, token_hash, name, created_at, last_seen_at, last_addr)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (callsign.strip().upper(), token_hash, name, now, now, addr),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM devices WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _to_device(row)

    def device_by_token_hash(self, token_hash: str) -> Device | None:
        """The live (unrevoked) device holding this token, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM devices WHERE token_hash = ? AND revoked_at IS NULL", (token_hash,)
            ).fetchone()
        return _to_device(row) if row else None

    def get_device(self, device_id: int) -> Device | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
        return _to_device(row) if row else None

    def touch_device(self, device_id: int, addr: str | None, at: datetime | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE devices SET last_seen_at = ?, last_addr = COALESCE(?, last_addr) WHERE id = ?",
                (isoformat(at or utcnow()), addr, device_id),
            )
            self._conn.commit()

    def list_devices(self, callsign: str | None = None, include_revoked: bool = False) -> list[Device]:
        clauses, params = [], []
        if callsign:
            clauses.append("callsign = ?")
            params.append(callsign.strip().upper())
        if not include_revoked:
            clauses.append("revoked_at IS NULL")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM devices{where} ORDER BY id", params).fetchall()
        return [_to_device(r) for r in rows]

    def revoke_device(self, device_id: int, how: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE devices SET revoked_at = ?, revoked_how = ? WHERE id = ? AND revoked_at IS NULL",
                (isoformat(utcnow()), how, device_id),
            )
            self._conn.commit()
        return cur.rowcount == 1

    def revoke_devices_for(self, callsign: str, how: str) -> int:
        """Sign out every phone of a member, and void their unused codes."""
        callsign = callsign.strip().upper()
        now = isoformat(utcnow())
        with self._lock:
            cur = self._conn.execute(
                "UPDATE devices SET revoked_at = ?, revoked_how = ? WHERE callsign = ? AND revoked_at IS NULL",
                (now, how, callsign),
            )
            self._conn.execute(
                "UPDATE pairing_codes SET used_at = ? WHERE callsign = ? AND used_at IS NULL", (now, callsign)
            )
            self._conn.commit()
        return cur.rowcount

    # -- audit -------------------------------------------------------------

    def audit(self, actor: str, action: str, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit (timestamp, actor, action, detail) VALUES (?, ?, ?, ?)",
                (isoformat(utcnow()), actor, action, detail),
            )
            self._conn.commit()

    def list_audit(
        self, since: datetime | None = None, actor: str | None = None, limit: int = 200
    ) -> list[AuditEntry]:
        clauses, params = [], []
        if since is not None:
            clauses.append("timestamp >= ?")
            params.append(isoformat(since))
        if actor:
            clauses.append("actor = ?")
            params.append(actor.strip().upper())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM audit{where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [
            AuditEntry(
                id=r["id"],
                timestamp=parse_dt(r["timestamp"]),
                actor=r["actor"],
                action=r["action"],
                detail=r["detail"],
            )
            for r in rows
        ]

    def purge_audit_older_than(self, age: timedelta) -> int:
        cutoff = utcnow() - age
        with self._lock:
            cur = self._conn.execute("DELETE FROM audit WHERE timestamp < ?", (isoformat(cutoff),))
            self._conn.commit()
        return cur.rowcount

    # -- usage record ------------------------------------------------------

    def open_usage_link(self, assignment_id: int, from_addr: str | None) -> int | None:
        """Record a connection starting during a session. None if the session
        has no usage row (it ended first)."""
        now = isoformat(utcnow())
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM usage_sessions WHERE assignment_id = ?", (assignment_id,)
            ).fetchone()
            if row is None:
                return None
            cur = self._conn.execute(
                "INSERT INTO usage_links (usage_id, connected_at, last_seen_at, from_addr)"
                " VALUES (?, ?, ?, ?)",
                (row["id"], now, now, from_addr),
            )
            self._conn.commit()
        return int(cur.lastrowid)

    def update_usage_link(self, link_id: int, bytes_up: int, bytes_down: int, closed: bool = False) -> None:
        """Store a connection's running byte counts; `closed` ends it now."""
        now = isoformat(utcnow())
        with self._lock:
            self._conn.execute(
                "UPDATE usage_links SET bytes_up = ?, bytes_down = ?, last_seen_at = ?,"
                " disconnected_at = CASE WHEN ? THEN ? ELSE disconnected_at END WHERE id = ?",
                (bytes_up, bytes_down, now, int(closed), now, link_id),
            )
            self._conn.commit()

    def usage_between(
        self,
        start: datetime,
        end: datetime,
        callsign: str | None = None,
        device_id: str | None = None,
        device_kind: str | None = None,
    ) -> list[dict]:
        """Usage sessions overlapping [start, end] (times are stored to the second), oldest first, each with its
        connections under "links"."""
        clauses = ["started_at <= ?", "(ended_at IS NULL OR ended_at > ?)"]
        params: list = [isoformat(end), isoformat(start)]
        if callsign:
            clauses.append("callsign = ?")
            params.append(callsign.strip().upper())
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)
        if device_kind:
            clauses.append("device_kind = ?")
            params.append(device_kind)
        with self._lock:
            sessions = [
                dict(r) for r in self._conn.execute(
                    f"SELECT * FROM usage_sessions WHERE {' AND '.join(clauses)} ORDER BY started_at, id",
                    params,
                ).fetchall()
            ]
            for session in sessions:
                session["links"] = [
                    dict(r) for r in self._conn.execute(
                        "SELECT * FROM usage_links WHERE usage_id = ? ORDER BY id", (session["id"],)
                    ).fetchall()
                ]
        return sessions

    def prune_usage(self, before: datetime) -> int:
        """Delete usage sessions that ended before `before` (their links go too)."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM usage_sessions WHERE ended_at IS NOT NULL AND ended_at < ?",
                (isoformat(before),),
            )
            self._conn.commit()
        return cur.rowcount

    # -- probe record ------------------------------------------------------

    def record_probe(
        self, source: str | None, target: str, reason: str, sample: str | None = None,
        at: datetime | None = None,
    ) -> None:
        """Count one refused connection or request from `source`."""
        with self._lock:
            self._add_probe(source or "unknown", target, reason, sample, at or utcnow())
            self._conn.commit()

    def _add_probe(self, source: str, target: str, reason: str, sample: str | None, at: datetime) -> None:
        when = isoformat(at)
        self._conn.execute(
            "INSERT INTO probes (hour, source, target, reason, attempts, first_seen, last_seen, sample)"
            " VALUES (?, ?, ?, ?, 1, ?, ?, ?)"
            " ON CONFLICT (hour, source, target, reason) DO UPDATE SET attempts = attempts + 1,"
            " last_seen = excluded.last_seen, sample = COALESCE(excluded.sample, sample)",
            (isoformat(hour_of(at)), source, target, reason, when, when,
             sample[:SAMPLE_MAX] if sample else None),
        )

    def probes_between(self, start: datetime, end: datetime, source: str | None = None) -> list[dict]:
        """Probe rows seen in [start, end], hour by hour."""
        clauses = ["last_seen >= ?", "first_seen <= ?"]
        params: list = [isoformat(start), isoformat(end)]
        if source:
            clauses.append("source = ?")
            params.append(source.strip())
        with self._lock:
            return [
                dict(r) for r in self._conn.execute(
                    f"SELECT * FROM probes WHERE {' AND '.join(clauses)} ORDER BY hour, source", params
                ).fetchall()
            ]

    def member_addresses(self, addresses: list[str]) -> dict[str, list[str]]:
        """Which members have used each of `addresses` (to reach the API or a
        relayed radio), so their refusals are not mistaken for a scanner's."""
        if not addresses:
            return {}
        found: dict[str, set[str]] = {}
        marks = ",".join("?" * len(addresses))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT client_addr AS addr, callsign FROM assignments WHERE client_addr IN ({marks})"
                f" UNION SELECT DISTINCT l.from_addr, s.callsign FROM usage_links l"
                f" JOIN usage_sessions s ON s.id = l.usage_id WHERE l.from_addr IN ({marks})",
                [*addresses, *addresses],
            ).fetchall()
        for row in rows:
            found.setdefault(row["addr"], set()).add(row["callsign"])
        return {addr: sorted(calls) for addr, calls in found.items()}

    def prune_probes(self, before: datetime) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM probes WHERE last_seen < ?", (isoformat(before),))
            self._conn.commit()
        return cur.rowcount

    # -- backup ------------------------------------------------------------

    def backup_to(self, destination: Path) -> Path:
        """Online snapshot via SQLite's backup API — safe while the server runs."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(destination)
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return destination
