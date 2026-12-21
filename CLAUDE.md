# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`k4-connect-mgr` shares a set of Elecraft K4 transceivers at a central site (live at
mh01.net) among members: callsigns the site admin has registered, each with an API key.
A member operates a radio remotely with any of:

- their own **K4 or K4/0 panel**, which the client drives over CAT (connect, disconnect);
- **QK4**, a software K4/0 on a computer, entering the session's host, port and password
  by hand (`k4cm request --no-connect`);
- **QK4 on an iPhone or iPad**, taking and releasing the radio from the server's phone
  page (`/m/`), signed in once with `k4cm phone`. This works away from home, cellular
  included (field-tested 0.4.0).

One Python package, `k4cm`, ships two entry points:

- `k4cm-server` (`k4cm.server.main:app`) — FastAPI service on the Windows PC at the K4
  site, SQLite-backed. It also relays each radio's remote link and serves the phone page.
- `k4cm` (`k4cm.client.main:app`) — Typer CLI on each member's Windows, macOS or Linux
  machine.

`README.md` is the user-facing manual (installation, Let's Encrypt certificates, session
policy, CAT protocol table); `docs/k4cm-guide.md` is the four-part guide (admin, user,
calendar, internals) that every client installer ships; `docs/design/` holds design
notes; `packaging/README.md` covers building installers and antivirus false positives.
All are current — read them before changing behaviour they describe.

## Commands

```bash
python -m venv .venv && .venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest --ignore=tests/hardware -q   # full suite (~40s, no hardware)
K4CM_HARDWARE=1 .venv/bin/python -m pytest tests/hardware -v -s   # real radios: only when asked
.venv/bin/python -m pytest tests/test_manager.py -k queue_offer   # one test / pattern
.venv/bin/python -m ruff check .                 # lint (E402 + bugbear config in pyproject)
```

Always pass `--ignore=tests/hardware`: the hardware tests drop a live session at the site
(see Testing).

Tags matching `v*` trigger `.github/workflows/build-packages.yml`, which runs the suite,
builds four installers on their native runners (PyInstaller cannot cross-compile), and
publishes a GitHub Release; a tag with a suffix (`v0.4.0-rc1`) becomes a pre-release.

### Driving the system by hand

`K4CM_SERVER_DIR` and `K4CM_CLIENT_DIR` override the platform data directories
(`k4cm.paths`), which is what makes side-by-side manual runs possible. `tests/fake_k4.py`
runs standalone as a radio simulator — see the "Development" section of `README.md` for
the full sequence.

## Architecture

### The security model is the assignment model

There is no per-radio ACL anywhere. Access is enforced *by the radios themselves*:
`AssignmentManager._apply_password` sets a fresh `secrets`-generated password on the K4
(`RRP<pw>;` + `RRC1;`) when a session starts, and `_lock_radio` sets another fresh one and
sends `RRC0;` on every ending — release, reclaim, expiry, force-release. A stale password
therefore never opens a session. Passwords are never derived from a previous value and
there is deliberately no configurable seed. Any new code path that ends a session must go
through `AssignmentManager.end_assignment` so the lockout happens.

**The lockout does not drop an attached client** (hardware-verified 2026-10-09): `RRP<new>;` +
`RRC0;` only stop *new* connections, and the Programmer's Reference (D12) has no
server-side disconnect. Enforcement therefore comes from `relay.py`: for a radio with
`relay_port`, members' panels connect to the server, which pumps bytes to
`host:remote_port` and `end_assignment` calls `relay.cut()` before the lockout. The K4
drops a silent client within seconds. The relay admits only an ACTIVE session's member,
from `assignments.client_addr`, which `note_client_addr` refreshes on every session call
(`/assignments/current`, `/link`, ack, extend), whether from the CLI watcher or the phone
page.
The remote link is plain TCP (no UDP; verified with a live K4/0). The client watcher also
sends `RRN;` at session end (`_end_of_session_disconnect`), but that is only cooperative.
The fake K4 matches the hardware: `RRC0;` leaves its clients attached.

Radios are requested by name — there is no pool of interchangeable radios — so each radio
has its own wait queue, and "free" is a per-radio question.

### Race-free allocation

Allocation is two-phase. `request_assignment` first *claims* the radio with
`db.claim_radio` — an INSERT of a `pending` row — and partial unique indexes allow at most
one `pending`/`active` row per radio and per callsign, so simultaneous requests cannot both
win (the loser gets `ClaimConflict`). Only then does it set the password and `activate` the
claim. Every CAT sequence that changes a radio's password runs under
`manager.radio_lock(radio_id)`, so a lockout and a new session's setup never interleave.
State changes are conditional on the expected prior state (`finish_assignment`,
`set_expiry`); `end_assignment` re-reads the row under the lock and takes a `still_due`
predicate, because callers (the monitor especially) act on snapshots that go stale across
awaits. Orphaned `pending` claims are failed by `abandon_stale_claims` after
`claim_timeout`. Use `live_assignment_for_*` for "is this radio/user occupied".

### Bookings

`k4cm/schedule.py` (shared with the client) turns friendly repeat options into
RRULEs and expands them **in the owner's local zone** (`bookings.tz`, naive
`start`), then converts to UTC, so a weekly 19:00 survives DST. Each
occurrence is keyed by the local date it would have had (`occ_date`);
`booking_exceptions` skip or move a date under that key. Occurrences are never
stored: `server/bookings.py` (`BookingService`) recomputes them and caches
them against `db.bookings_rev`, which every booking write bumps.

Runtime rules live in the manager: `request_assignment` refuses during a
maintenance block or another owner's hold window, gives an owner a session to
the booking's end, reclaims a borrowed radio for its owner (borrower's
deadline → now, owner to the front of the queue), and caps everything else at
the next booking. `Monitor.tick` calls `manager.enforce_bookings`, which moves
deadlines to fit the calendar (`session_deadline`), opens auto-sessions once
(`occurrence_state`), and promotes queues once a hold ends. A booking owner is
not reclaimed for "no client attached" inside the hold window.

`k4cm calendar` (`client/calendar.py`) is a 127.0.0.1 server passing calls
through `ServerApi`; API calls need the per-run page token and our own Host
header. The page is a string in `calendar_page.py` so installers need no data
files.

### Usage record

`k4cm admin usage` reads `usage_sessions` (one row per use of a device, keyed
by `device_kind`/`device_id` so non-radio equipment can join later) and
`usage_links` (each relayed connection, bytes up = member→device, down =
device→member). A radio's row is opened in `db.activate` and closed in
`db._transition`, in the same statements as the assignment change, so no
ending path can miss it. The relay opens a link row on connect, the monitor
stores live byte counts each tick (`relay.record_traffic`), and `Database`
closes links left open by a stopped server at `last_seen_at`. First creation
of the tables backfills from `assignments` and `relay.disconnect` audit rows
(`usage.parse_relay_disconnect` — keep that audit format or keep the parser).
Report windows are capped at 31 days; `[usage] retention_days` prunes.

`k4cm admin probes` reads `probes`: refusals counted per (hour, source,
target, reason) by an upsert, never a row per attempt, because forwarded ports
draw scanners. Recorded in `relay._handle` (refused links), `auth.require_user`
(refused keys, still also audited as `auth.failed`) and an HTTP middleware in
`create_app` (404s with no `endpoint` in the scope, i.e. no route matched).
Pruned with the usage record.

The client's `admin_gate.py` hides the admin group's contents, and options
whose help starts with "Admin:" (on `MemberCommand` commands), from non-admins
by asking `/me`. That is presentation only; `require_admin` is the control.

### Phone sign-ins (`server/devices.py`)

A phone never holds an API key. `POST /devices/pair` (key only) issues a one-time
8-character code; `POST /devices/claim` spends it and sets an HttpOnly,
SameSite=Strict device cookie whose token is stored hashed in `devices`.
`auth.require_user` accepts a key or that cookie; `require_key_user` (and so
`require_admin`) refuses devices, so a lost phone cannot pair more devices or use
admin functions. Writes from a device need the `X-K4CM-Page: 1` header (CSRF).
Key reset and user deletion sign the member's devices out. The page reads notices
with `peek` (`db.recent_notices`), leaving `take_notices` to the CLI watcher.

The page itself (`server/phone_page.py`, served at `/m/`) is HTML/CSS/JS strings plus a
generated PNG icon, like `calendar_page.py`. It is served with a strict CSP (own script
and styles only) and builds its DOM with `textContent`; `test_phone_page.py` fails on any
`innerHTML`. A page request with no credentials gets a quiet 401 (not audited or
throttled), so a signed-out visit is not mistaken for a scanner.

### Addresses per radio

`host`/`cat_port` is the LAN CAT address, used only by the server and never sent to
members. `host`/`remote_port` is the radio's own remote-link port. `relay_port` (optional,
recommended) is where the server listens and relays to it. `public_host`/`public_port`
(required / defaults to `relay_port`, else `remote_port`) is what members' panels dial,
exposed by `Radio.public()` as `connect_host`/`connect_port`.

### Where state lives

- **Radios** come from `server.toml` (`[[radios]]`), not the database. `k4cm admin radios
  --reload` re-reads only that section at runtime via `ServerConfig.reload_radios()`.
- **Everything else** (users, assignments, per-radio queue, audit) is SQLite —
  `k4cm.server.db.Database`, one connection guarded by an `RLock`, WAL mode. Schema is
  `CREATE TABLE IF NOT EXISTS` executed on every open; there is no migration framework.
- **Reachability** is in-memory only: `manager.reachability` / `manager.disconnected_since`,
  filled in by the monitor. `None` means "not probed yet" and is rendered as unknown.

### Server layout (`src/k4cm/server/`)

`app.py` is thin — routes authenticate via `auth.require_user` / `require_admin` and
delegate straight to `AssignmentManager`. Business logic and the only place radios are
touched is `manager.py`. `ManagerError(status, message, **extra)` is translated to a JSON
response by an exception handler in `create_app`, so managers raise it rather than
`HTTPException`.

`monitor.py` runs one `tick()` per poll interval: it expires queue offers, fails stale
claims, applies bookings (`enforce_bookings`), enforces session deadlines (an *acked*
session ends at its deadline; an unacked one gets `ack_grace` more), reclaims radios whose
panel has been disconnected past `disconnect_grace`, probes idle radios, records relay
traffic and prunes the usage record. It also calls `relay.sync()`, which retries a relay
port that could not be opened (audited once as `relay.failed`, then `relay.listening`). `tick()` is a
plain coroutine specifically so tests can drive it directly with shortened timers —
keep it that way.

`instance.py`: `k4cm-server run` takes an OS file lock in the data directory before
anything else and exits 3 if another server holds it. uvicorn runs the lifespan (relay,
monitor, audit rows) *before* binding the API port, so without the lock a duplicate
launch writes misleading rows and briefly runs a second monitor before dying. The lock
object must stay referenced for the life of `run`, or its file closes and frees it.

`create_app(..., background=False)` suppresses the monitor and backup loops; the test
fixtures rely on this. The relay is started by the app's lifespan regardless (it isn't a
loop, and relayed radios are unreachable without it). `tests/test_relay.py` drives
`manager.relay.sync()` directly.

`tls.py`: `k4cm-server run` builds uvicorn's `Config` and calls `load()` itself so
`CertificateReloader` can attach to the listening `SSLContext`. Renewed files go into a
*fresh* context handed to each handshake by the listening context's `sni_callback`, never
loaded into the live one (OpenSSL keeps one cert per key type, so an ECDSA renewal over RSA
would leave the old cert served). Started from the lifespan via `app.state.tls_reloader`.

`power.py`: powering *off* is CAT (`PS0;`), but powering *on* cannot be done in software —
a K4 accepts no commands while off and has no Wake-on-LAN — so it is delegated to a shell
command or an HTTP call against a PDU/relay under `[radios.power]`.

### Client layout (`src/k4cm/client/`)

`main.py` is Typer commands plus the **session watcher** (`_watch_loop`), which polls
`/assignments/current` and handles the two interactive negotiations: the expiry warning
(accept / extend / release) and a queued radio being offered. `request` runs the watcher
inline unless `--no-watch`.

Trust is the **public CA set plus a pinned certificate** (`config.trust_context`):
certifi's CAs, plus the cert `k4cm config` saved next to `config.toml` after the user
confirmed its fingerprint, hostname always checked. Both at once lets a site move from
self-signed to Let's Encrypt without breaking existing pins; `k4cm config` skips pinning
(and deletes an old pin) when `publicly_trusted` says the server needs none. Tests stand in
a local CA by monkeypatching `config.public_ca_file`. `_is_certificate_error` walks the exception chain because
httpx buries `ssl.SSLError` inside `ConnectError` — a mismatch must produce the
"certificate does not match" message, not a generic connectivity error. `check_transport`
refuses plain `http://` to anything but localhost.

`k4cm --help` groups commands into panels (Control, Monitoring, Info,
Administration) via `rich_help_panel`; `_OrderedGroup` fixes the listing order
in `COMMAND_ORDER`, which is also the panel order, so a new command needs an
entry there. `k4cm docs --open` renders the installed Markdown guide to HTML
(`guide_html.py`, the `markdown` package, collected as hidden imports in the
client specs) rather than opening the .md, which shows as broken plain text.

`radio.py` drives the user's own K4/K4-0: `RRT<host>:<port>?<password>;` to connect,
`RRN;` to disconnect. The panel's own `CC;` is **no evidence**: a real K4/0 reads `CC-1`
for ~10 s after any `RRT`, even to a dead port, and refuses a wrong password silently
(no `RRT!`). So `_connect` takes an `attached` callable, in practice
`GET /assignments/current/link`, which reads the *central* radio's client count, and a
link not confirmed by `CONNECT_TIMEOUT` is a failure. `RRT!;` is still honoured as an
early refusal (hence `CatClient.request`'s `error_prefix`). The fake models both quirks
with `silent_refusal` and `refused_cc_window`.

`phone_cli.py` is `k4cm phone`: it gets a pairing code and shows it as a QR code, both
drawn in the terminal and opened as a PNG, because terminal drawings did not scan in
macOS Terminal.

### CAT layer (`src/k4cm/cat.py`)

ASCII commands terminated by `;` over TCP. `CatClient.request` skips responses with other
prefixes (async status broadcasts) while waiting for the one it wants. `send_commands`
PINGs afterwards to confirm the radio consumed the commands; `power_off` deliberately does
not, because the radio stops answering.

## Testing

`tests/conftest.py` builds a whole site per test: three `FakeK4` instances (two central
radios, one standing in for the user's panel) on ephemeral ports, a generated `server.toml`,
a real `Database` in `tmp_path`, manager, monitor, and the app. `server.add_user()` /
`server.headers()` handle API keys. The `api` fixture wraps the app in an
`httpx.ASGITransport` with `ADMIN` and `W1AW` already created.

`tests/fake_k4.py` implements the CAT commands used here (`RRP`, `RRC`, `RRT`, `RRN`, `CC`,
`PING`, `PS0`) **including a real TCP link between two fakes**, so the entire
request → connect → release flow is testable without hardware. Extend the fake rather than
mocking `cat` when adding radio behaviour. The fake follows the K4 Programmer's Reference
(rev. D12) where it is specific — e.g. `CC;` is -1 on a radio connected as a client — and
`tests/hardware/` checks those assumptions against real radios. They are skipped unless
`K4CM_HARDWARE=1` is set as well as `hardware.toml` existing, because they send `RRN;` to a
real panel and dial the central radio, which drops a live session. Even when enabled, the
session fixture `claim` must first get the radio through the tester's own k4cm login, or
every test is skipped. Never run them unless asked; they belong to the final stage of
release testing (README, "Testing against real radios").

`test_e2e.py` goes further: uvicorn in a background thread and CLI invocations pushed to
worker threads (`asyncio.to_thread`) so the test's event loop stays free to serve the fake
radios. `pytest-asyncio` is in `asyncio_mode = "auto"` — async tests need no marker.

## Conventions worth keeping

- Datetimes are UTC-aware everywhere; use `models.utcnow()` / `isoformat()` / `parse_dt()`,
  and store ISO strings in SQLite.
- Every state change writes an audit row (`db.audit(actor, action, detail)`) with a
  dotted action name (`session.expired`, `queue.offer_lapsed`, `power.failed`, `auth.failed`).
- User-facing errors say what to do next ("Run 'k4cm config'", "force-release the session
  first"), and API keys are echoed exactly once at creation.
- Module docstrings carry the *why* — the non-obvious constraint behind the code. Keep that
  habit when adding modules.
- `write_default_config` and the installers never overwrite existing site data; reinstalls
  must preserve `server.toml`, the database, and pinned certificates.
