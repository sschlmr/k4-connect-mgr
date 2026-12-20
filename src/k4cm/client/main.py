"""`k4cm` — the local client command line.

    k4cm config              set up server URL, callsign, API key, local radio
    k4cm request <radio>     ask for a specific K4 and connect your panel to it
    k4cm watch               watch sessions; connects auto-session bookings
    k4cm release             disconnect and hand the radio back
    k4cm status              what every K4 at the site is doing
    k4cm schedule ...        book radios ahead of time; see who has booked what
    k4cm calendar            the booking calendar in your browser
    k4cm phone               sign your iPhone or iPad in to the phone page
    k4cm admin ...           site administration: listed only to administrators
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import Any

import typer
from typer.core import TyperGroup

from .. import __version__
from ..schedule import ScheduleError, parse_duration
from . import docs as docs_cli
from . import phone_cli, probes_cli, schedule_cli, usage_cli
from . import radio as local_radio
from .admin_gate import AdminGroup
from .api import ApiError, ServerApi
from .completion import patch_typer_zsh
from .config import (
    ClientConfig,
    ConfigError,
    config_path,
    fetch_server_certificate,
    load_config,
    pinned_fingerprint,
    publicly_trusted,
    remove_pinned_certificate,
    save_config,
    save_pinned_certificate,
)

patch_typer_zsh()  # Typer's zsh script misses the first Tab of every shell

# `k4cm --help` groups the commands by what they are for, most used first.
# Typer shows panels in the order their first command is listed, so the group
# lists commands in this order rather than in the order they are defined.
CONTROL, MONITORING, INFO, ADMINISTRATION = "Control", "Monitoring", "Info", "Administration"
COMMAND_ORDER = [
    "request", "release", "queue", "schedule", "calendar", "phone",  # Control
    "status", "watch",                                       # Monitoring
    "docs", "config",                                        # Info
    "admin",                                                 # Administration
]


class _OrderedGroup(TyperGroup):
    def list_commands(self, ctx: Any) -> list[str]:
        names = super().list_commands(ctx)
        rank = {name: i for i, name in enumerate(COMMAND_ORDER)}
        return sorted(names, key=lambda name: rank.get(name, len(rank)))


app = typer.Typer(
    cls=_OrderedGroup, help="K4 Connect Manager — request and manage remote K4 sessions", no_args_is_help=True
)
# Members see that the admin group exists; only admins see what is in it.
admin_app = typer.Typer(cls=AdminGroup, help="Site administration (administrators only)", no_args_is_help=True)
app.add_typer(admin_app, name="admin", rich_help_panel=ADMINISTRATION)
app.add_typer(schedule_cli.schedule_app, name="schedule", rich_help_panel=CONTROL)
admin_app.command("service")(schedule_cli.service)
admin_app.command("usage")(usage_cli.usage)
admin_app.command("probes")(probes_cli.probes)
app.command("docs", rich_help_panel=INFO)(docs_cli.docs)
app.command("phone", rich_help_panel=CONTROL)(phone_cli.phone)


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


def _show_version(value: bool) -> None:
    """`k4cm --version`: this client's version, then the server's, which needs
    no login (GET /health), so it works with any key or none."""
    if not value:
        return
    typer.echo(f"k4cm {__version__} (client)")
    try:
        cfg = load_config()
        cfg.validate()
    except ConfigError:
        typer.echo("server: not configured; run 'k4cm config'")
        raise typer.Exit()
    try:
        server = ServerApi(cfg, timeout=5.0).health().get("version", "?")
    except ApiError as e:
        typer.echo(f"server: not reachable at {cfg.server_url} ({e})")
        raise typer.Exit()
    typer.echo(f"k4cm-server {server} at {cfg.server_url}")
    if server != "?" and _version_tuple(server) > _version_tuple(__version__):
        typer.echo("The server is newer than this client: install the latest client from "
                   "https://github.com/sschlmr/k4-connect-mgr/releases/latest")
    raise typer.Exit()


@app.callback()
def _main(
    version: bool = typer.Option(
        False, "--version", "-V", callback=_show_version, is_eager=True,
        help="Show this client's version and the server's, then exit",
    ),
) -> None:
    """K4 Connect Manager — request and manage remote K4 sessions"""

POLL_SECONDS = 30


# -- helpers ---------------------------------------------------------------


def err(message: str) -> None:
    typer.secho(message, fg=typer.colors.RED, err=True)


def ok(message: str) -> None:
    typer.secho(message, fg=typer.colors.GREEN)


def warn(message: str) -> None:
    typer.secho(message, fg=typer.colors.YELLOW)


def get_api() -> tuple[ServerApi, ClientConfig]:
    try:
        config = load_config()
        config.validate()
        return ServerApi(config), config
    except (ConfigError, ApiError) as e:
        err(str(e))
        raise typer.Exit(code=2)


def fail(e: ApiError) -> None:
    err(str(e))
    raise typer.Exit(code=1)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def minutes(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    if seconds < 0:
        return "overdue"
    if seconds < 90:
        return f"{seconds}s"
    return f"{seconds // 60}m"


# -- config ----------------------------------------------------------------


@app.command(rich_help_panel=INFO)
def config() -> None:
    """Set up this machine: server, callsign, API key, pinned certificate."""
    path = config_path()
    try:
        current = load_config(path)
    except ConfigError:
        current = ClientConfig(path=path)

    typer.echo(f"Writing {path}\n")
    server_url = typer.prompt("Server URL", default=current.server_url or "https://mh01.net:8443")
    callsign = typer.prompt("Your callsign", default=current.callsign or "").strip().upper()
    api_key = typer.prompt(
        "Your API key (from the station administrator)",
        default=current.api_key or "",
        hide_input=bool(current.api_key),
        show_default=False,
    ).strip()
    radio_host = typer.prompt(
        "CAT address of your local K4 / K4-0 (blank if none)",
        default=current.radio_host or "",
        show_default=bool(current.radio_host),
    ).strip()
    radio_port = current.radio_cat_port
    if radio_host:
        radio_port = int(typer.prompt("CAT port of your local radio", default=current.radio_cat_port))

    updated = ClientConfig(
        server_url=server_url.strip(),
        callsign=callsign,
        api_key=api_key,
        radio_host=radio_host,
        radio_cat_port=radio_port,
        path=path,
    )

    try:
        updated.validate()
    except ConfigError as e:
        err(str(e))
        raise typer.Exit(code=2)

    if updated.server_url.startswith("https://"):
        _pin_certificate(updated)

    save_config(updated, path)
    ok(f"\nSaved {path}")

    try:
        api = ServerApi(updated)
        health = api.health()
        ok(f"Server reachable: k4cm {health.get('version')} at {updated.server_url}")
    except ApiError as e:
        warn(f"Config saved, but the server could not be contacted yet: {e}")


def _pin_certificate(config: ClientConfig) -> None:
    typer.echo("\nChecking the server's TLS certificate…")
    if publicly_trusted(config.server_url):
        ok("The server's certificate is publicly issued for this server: nothing to confirm.")
        if remove_pinned_certificate(config):
            typer.echo("Removed the previously pinned certificate; it is no longer needed.")
        return
    try:
        pem, fingerprint = fetch_server_certificate(config.server_url)
    except ConfigError as e:
        warn(str(e))
        warn("Skipping certificate pinning for now — re-run 'k4cm config' when the server is up.")
        return

    existing = pinned_fingerprint(config)
    typer.echo("\nSHA-256 fingerprint presented by the server:")
    typer.secho(f"  {fingerprint}", bold=True)
    if existing and existing != fingerprint:
        warn(f"\nThis differs from the certificate already pinned here:\n  {existing}")
        warn("Only continue if the administrator rotated the certificate.")
    typer.echo("\nConfirm this matches the fingerprint published by your station administrator.")

    if interactive() and not typer.confirm("Trust this certificate?", default=False):
        err("Certificate not trusted — configuration aborted.")
        raise typer.Exit(code=2)

    path = save_pinned_certificate(config, pem)
    ok(f"Certificate pinned: {path}")


# -- request / release -----------------------------------------------------


@app.command(rich_help_panel=CONTROL)
def request(
    radio: str = typer.Argument(..., help="Which K4 to request (id or name)"),
    no_watch: bool = typer.Option(False, "--no-watch", help="Return to the shell instead of watching"),
    no_connect: bool = typer.Option(
        False, "--no-connect", help="Get the assignment but do not drive the local radio"
    ),
    queue: bool = typer.Option(False, "--queue", "-q", help="Join the queue if the radio is busy"),
    duration: str = typer.Option(
        None, "--duration", "-d", help="Ask for a shorter session than the default, e.g. 90m or 1h30m"
    ),
) -> None:
    """Request a specific K4 and connect your panel to it."""
    api, cfg = get_api()
    minutes_wanted = None
    if duration:
        try:
            minutes_wanted = parse_duration(duration)
        except ScheduleError as e:
            err(str(e))
            raise typer.Exit(code=2)

    try:
        assignment = api.request_assignment(radio, minutes_wanted)
    except ApiError as e:
        if e.status_code == 409 and e.payload.get("reclaiming"):
            warn(str(e))
            if no_watch:
                raise typer.Exit(code=1)
            _watch_loop(api, cfg)
            return
        if e.status_code == 409 and e.payload.get("can_queue"):
            err(str(e))
            _offer_queue(api, radio, queue)
            raise typer.Exit(code=1)
        fail(e)

    _report_assignment(assignment)
    for notice in assignment.get("notices") or []:
        warn(notice)

    if no_connect or not cfg.has_local_radio:
        if not cfg.has_local_radio:
            warn("No local radio is configured, so nothing was connected automatically.")
        _print_manual_details(assignment)
    else:
        try:
            detail = local_radio.connect(
                cfg,
                assignment["radio"]["connect_host"],
                assignment["radio"]["connect_port"],
                assignment["password"],
                _server_sees_panel(api),
            )
            ok(f"Local radio: {detail}")
        except local_radio.RadioError as e:
            err(f"Assignment succeeded but your local radio could not be connected: {e}")
            warn("Handing the K4 back so it is not left tied up…")
            try:
                api.release()
                warn("Released.")
            except ApiError as release_error:
                err(f"Could not release the assignment: {release_error}")
                _print_manual_details(assignment)
            raise typer.Exit(code=1)

    if not no_watch:
        _watch_loop(api, cfg, connected={assignment["id"]})


def _server_sees_panel(api: ServerApi) -> Callable[[], bool]:
    """Confirmation for local_radio.connect: does the central radio report a
    client attached? The panel's own CC is no evidence (see client/radio.py)."""

    def attached() -> bool:
        try:
            return bool(api.link_state().get("attached"))
        except ApiError:
            return False

    return attached


def _offer_queue(api: ServerApi, radio: str, auto_queue: bool) -> None:
    if not auto_queue and not (interactive() and typer.confirm("Join the queue for it?", default=True)):
        return
    try:
        result = api.join_queue(radio)
    except ApiError as e:
        err(str(e))
        return
    ok(f"Queued for {result['radio']['name']}. {_queue_detail(result)}")
    typer.echo("Run 'k4cm watch' to be told when it is offered to you.")


def _queue_detail(result: dict[str, Any]) -> str:
    if result.get("available_by"):
        cfg = load_config()
        return (
            f"You're #{result['position']}. Available by "
            f"{schedule_cli.fmt_when(result['available_by'], cfg, with_year=False)} at the latest."
        )
    return f"Position {result['position']}."


def _report_assignment(assignment: dict[str, Any]) -> None:
    info = assignment["radio"]
    try:
        until = schedule_cli.fmt_when(assignment["expires_at"], load_config())
    except ConfigError:
        until = assignment["expires_at"]
    ok(f"\n{info['name']} is yours until {until}.")
    if info.get("description"):
        typer.echo(f"  {info['description']}")
    typer.echo(f"  Time allowed: {minutes(assignment.get('seconds_remaining'))}")


def _print_manual_details(assignment: dict[str, Any]) -> None:
    info = assignment["radio"]
    typer.echo("\nConnect your panel manually with these details:")
    typer.echo(f"  Host:     {info['connect_host']}")
    typer.echo(f"  Port:     {info['connect_port']}")
    typer.echo(f"  Password: {assignment['password']}")


@app.command(rich_help_panel=CONTROL)
def release() -> None:
    """Disconnect your panel and hand the radio back."""
    api, cfg = get_api()
    radio_message = None
    if cfg.has_local_radio:
        try:
            radio_message = local_radio.disconnect(cfg)
        except local_radio.RadioError as e:
            warn(f"Could not disconnect your local radio: {e}")
            warn("Continuing to release the assignment on the server.")
    try:
        result = api.release()
    except ApiError as e:
        if radio_message:
            warn(radio_message)
        fail(e)
    if radio_message:
        ok(radio_message)
    ok(f"Released {result.get('released', 'the radio')}.")


# -- status ----------------------------------------------------------------


@app.command(rich_help_panel=MONITORING)
def status() -> None:
    """Show what every K4 at the site is doing."""
    api, cfg = get_api()
    try:
        payload = api.status()
        state = api.session_state()
    except ApiError as e:
        fail(e)

    schedule_cli.print_notices(state.get("notices"))
    typer.echo(f"{'RADIO':<12} {'STATE':<26} {'UNTIL':<10} {'QUEUE':<6} {'REACHABLE':<10} BOOKED")
    for row in payload["radios"]:
        if row["in_use"]:
            state_text = f"in use by {row['user']}"
            until = minutes(row.get("seconds_remaining"))
        elif row.get("held_for"):
            state_text = f"held for {row['held_for']}"
            until = "-"
        elif not row["enabled"]:
            state_text = "disabled"
            until = "-"
        else:
            state_text = "free"
            until = "-"
        reachable = {True: "yes", False: "NO", None: "?"}[row.get("reachable")]
        typer.echo(
            f"{row['id']:<12} {state_text:<26} {until:<10} {row['queue_depth']:<6} {reachable:<10} "
            f"{_booking_note(row, cfg)}"
        )

    typer.echo("")
    _print_session_summary(state)
    if cfg.has_local_radio:
        typer.echo(f"Your local radio: {local_radio.local_state(cfg)}")


def _booking_note(row: dict[str, Any], cfg: ClientConfig) -> str:
    """'now: W1AW to 21:00' or 'next: Being serviced Tue 20 Oct 09:00'."""
    current, upcoming = row.get("booking"), row.get("next_booking")
    if current:
        end = schedule_cli.local(current["end"], cfg)
        return f"now: {current['label']} to {end:%H:%M}"
    if upcoming:
        return f"next: {upcoming['label']} {schedule_cli.fmt_when(upcoming['start'], cfg, with_year=False)}"
    return "-"


def _print_session_summary(state: dict[str, Any]) -> None:
    assignment = state.get("assignment")
    offer = state.get("offer")
    queued = state.get("queued")
    if assignment:
        typer.echo(
            f"Your session: {assignment['radio']['name']}, "
            f"{minutes(assignment['seconds_remaining'])} remaining"
            + (" (expiring)" if assignment["expiring"] else "")
        )
    elif offer:
        typer.echo(
            f"{offer['radio']['name']} is being held for you for "
            f"{minutes(offer['seconds_remaining'])} — run 'k4cm watch' to accept."
        )
    elif queued:
        typer.echo(f"You are #{queued['position']} in the queue for {queued['radio']['name']}.")
    else:
        typer.echo("You have no session and are not queued.")


# -- calendar --------------------------------------------------------------


@app.command(rich_help_panel=CONTROL)
def calendar(
    port: int = typer.Option(0, "--port", help="Local port for the page (default: any free port)"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print the address instead of opening it"),
) -> None:
    """Open the booking calendar in your browser (runs until Ctrl-C)."""
    from .calendar import run_calendar

    api, cfg = get_api()
    try:
        api.me()
    except ApiError as e:
        fail(e)
    run_calendar(api, cfg, port, open_browser=not no_browser)


# -- watch -----------------------------------------------------------------


@app.command(rich_help_panel=MONITORING)
def watch() -> None:
    """Watch your sessions: expiry warnings, queue offers, auto-session bookings.

    Negotiates the end of a session, takes up a queued radio when it is
    offered, and connects your panel when an auto-session booking opens.
    Runs until Ctrl-C.
    """
    api, cfg = get_api()
    _watch_loop(api, cfg, wait=True)


def _watch_loop(
    api: ServerApi, cfg: ClientConfig, wait: bool = False, connected: set[int] | None = None
) -> None:
    """Poll the server and act on the session. With `wait`, keep going while
    there is no session and after one ends, so a standing `k4cm watch` is there
    when a booking opens a session. `connected` holds the ids of sessions whose
    panel link is already handled, so each is connected at most once."""
    typer.echo("\nWatching your session — Ctrl-C to stop (your session keeps running).")
    warned_expiring = False
    saw_session = False
    waiting_shown = False
    connected = set() if connected is None else connected
    try:
        while True:
            try:
                state = api.session_state()
            except ApiError as e:
                warn(f"Could not reach the server: {e}")
                time.sleep(POLL_SECONDS)
                continue

            schedule_cli.print_notices(state.get("notices"))
            assignment, offer, queued = state.get("assignment"), state.get("offer"), state.get("queued")

            if assignment:
                saw_session = True
                waiting_shown = False
                if assignment.get("opened_by_booking") and assignment["id"] not in connected:
                    connected.add(assignment["id"])
                    _connect_booked_session(api, cfg, assignment)
                if assignment["expiring"] and not assignment["acked"]:
                    if _negotiate_timeout(api, cfg, assignment):
                        return
                    warned_expiring = True
                elif assignment["expiring"] and not warned_expiring:
                    typer.echo(
                        f"Session ends in {minutes(assignment['seconds_remaining'])}."
                    )
                    warned_expiring = True
            elif offer:
                if _handle_offer(api, cfg, offer):
                    return
            elif queued:
                typer.echo(
                    f"Queued for {queued['radio']['name']}: position {queued['position']}."
                )
            elif wait and not saw_session:
                if not waiting_shown:
                    typer.echo("No session right now; waiting for one (an auto-session booking connects your panel).")
                    waiting_shown = True
            else:
                typer.echo("\a")
                warn("Your session has ended (released, reclaimed, expired, or force-released).")
                if cfg.has_local_radio:
                    typer.echo(f"Local radio: {_end_of_session_disconnect(cfg, saw_session)}")
                if not wait:
                    return
                saw_session = warned_expiring = False

            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        typer.echo("\nStopped watching. Your session is unaffected.")


def _connect_booked_session(api: ServerApi, cfg: ClientConfig, assignment: dict[str, Any]) -> None:
    """Connect the panel to a session an auto-session booking opened. Only this
    machine can reach the member's panel, so the server opens the session and
    a running watcher completes it."""
    typer.echo("\a")
    _report_assignment(assignment)
    if not cfg.has_local_radio:
        warn("No local radio is configured, so nothing was connected automatically.")
        _print_manual_details(assignment)
        return
    if _server_sees_panel(api)():
        ok("Local radio: already connected.")
        return
    try:
        detail = local_radio.connect(
            cfg,
            assignment["radio"]["connect_host"],
            assignment["radio"]["connect_port"],
            assignment["password"],
            _server_sees_panel(api),
        )
        ok(f"Local radio: {detail}")
    except local_radio.RadioError as e:
        err(f"Your booked session is open but your local radio could not be connected: {e}")
        warn(f"Run 'k4cm request {assignment['radio']['id']}' to try again.")


def _end_of_session_disconnect(cfg: ClientConfig, saw_session: bool) -> str:
    """Drop the panel's link once the session we were watching is over.

    A real K4 does not disconnect an attached client when the server locks it
    (RRC0; stops new connections only), so without this the member's panel
    would stay on a radio the server already considers free. Only done when
    this watch saw the session, so a panel linked elsewhere is left alone.
    """
    if not saw_session:
        return local_radio.local_state(cfg)
    try:
        return local_radio.disconnect(cfg)
    except local_radio.RadioError as e:
        return f"could not disconnect it ({e}) — press DISCONNECT on the panel"


def _negotiate_timeout(api: ServerApi, cfg: ClientConfig, assignment: dict[str, Any]) -> bool:
    """Warn the user and take their decision. Returns True when watching should stop."""
    typer.echo("\a")
    warn(
        f"\n{assignment['radio']['name']} session ends in "
        f"{minutes(assignment['seconds_remaining'])}."
    )
    if not assignment["can_extend"]:
        warn(f"{assignment['queue_depth']} user(s) are waiting, so it cannot be extended.")

    if not interactive():
        warn("Not an interactive terminal — run 'k4cm watch' to accept or extend.")
        return False

    choice = typer.prompt(
        "[A]ccept the end time, [E]xtend, or [R]elease now?", default="A"
    ).strip().lower()[:1]

    try:
        if choice == "e":
            result = api.extend()
            ok(f"Extended until {result['assignment']['expires_at']}.")
            return False
        if choice == "r":
            release()
            return True
        api.ack()
        ok("Acknowledged — the radio will be handed back at the deadline.")
        return False
    except ApiError as e:
        err(str(e))
        if e.status_code == 409:
            try:
                api.ack()
                warn("Acknowledged the end time instead.")
            except ApiError as ack_error:
                err(str(ack_error))
        return False


def _handle_offer(api: ServerApi, cfg: ClientConfig, offer: dict[str, Any]) -> bool:
    typer.echo("\a")
    ok(
        f"\n{offer['radio']['name']} is free and is being held for you for "
        f"{minutes(offer['seconds_remaining'])}."
    )
    if not interactive():
        warn("Not an interactive terminal — run 'k4cm watch' to accept it.")
        return False

    if not typer.confirm("Take it now?", default=True):
        try:
            api.decline_offer()
            typer.echo("Declined; it goes to the next person in the queue.")
        except ApiError as e:
            err(str(e))
        return True

    try:
        assignment = api.accept_offer()
    except ApiError as e:
        err(str(e))
        return False

    _report_assignment(assignment)
    if cfg.has_local_radio:
        try:
            detail = local_radio.connect(
                cfg,
                assignment["radio"]["connect_host"],
                assignment["radio"]["connect_port"],
                assignment["password"],
                _server_sees_panel(api),
            )
            ok(f"Local radio: {detail}")
        except local_radio.RadioError as e:
            err(f"Could not connect your local radio: {e}")
            _print_manual_details(assignment)
    else:
        _print_manual_details(assignment)
    return False


# -- queue -----------------------------------------------------------------


@app.command("queue", rich_help_panel=CONTROL)
def queue_command(
    radio: str = typer.Argument(None, help="Radio to queue for; omit to show your position"),
    leave: bool = typer.Option(False, "--leave", help="Leave the queue"),
) -> None:
    """Join, inspect, or leave the wait queue for a radio."""
    api, _ = get_api()
    try:
        if leave:
            result = api.leave_queue()
            ok(f"Left the queue for {result['left']}.")
        elif radio:
            result = api.join_queue(radio)
            ok(f"Queued for {result['radio']['name']}. {_queue_detail(result)}")
        else:
            _print_session_summary(api.session_state())
    except ApiError as e:
        fail(e)


# -- admin -----------------------------------------------------------------


@admin_app.command("users")
def admin_users(
    add: str = typer.Option(None, "--add", help="Create a user with this callsign"),
    make_admin: bool = typer.Option(False, "--admin", help="Give the new user admin rights"),
    delete: str = typer.Option(None, "--delete", help="Delete this user"),
    reset_key: str = typer.Option(None, "--reset-key", help="Issue a new API key for this user"),
) -> None:
    """List or manage user accounts."""
    api, _ = get_api()
    try:
        if add:
            result = api.create_user(add, make_admin)
            ok(f"Created {result['callsign']}.")
            typer.secho(f"API key (shown once): {result['api_key']}", bold=True)
        elif delete:
            api.delete_user(delete)
            ok(f"Deleted {delete.upper()}.")
        elif reset_key:
            result = api.reset_user_key(reset_key)
            ok(f"New key for {result['callsign']} (shown once):")
            typer.secho(result["api_key"], bold=True)
            if result.get("devices_signed_out"):
                typer.echo(f"Their {result['devices_signed_out']} phone sign-in(s) were signed out as well.")
        else:
            typer.echo(f"{'CALLSIGN':<12} {'ADMIN':<7} {'ENABLED':<8} PHONES")
            for user in api.list_users():
                typer.echo(
                    f"{user['callsign']:<12} {'yes' if user['is_admin'] else 'no':<7} "
                    f"{'yes' if user['enabled'] else 'no':<8} {user.get('devices', '-')}"
                )
    except ApiError as e:
        fail(e)


@admin_app.command("radios")
def admin_radios(
    reload: bool = typer.Option(False, "--reload", help="Re-read the radio inventory from the config file"),
    power: str = typer.Option(None, "--power", help="Radio id to act on with --action"),
    action: str = typer.Option(None, "--action", help="on, off or cycle"),
) -> None:
    """List radios, reload the inventory, or control radio power."""
    api, _ = get_api()
    try:
        if reload:
            result = api.reload_radios()
            ok(f"Reloaded {result['radios']} radio(s).")
            if result.get("orphaned_active_assignments"):
                warn(
                    "Active sessions reference radios no longer in the config: "
                    + ", ".join(result["orphaned_active_assignments"])
                )
        elif power:
            if not action:
                err("--power needs --action on|off|cycle")
                raise typer.Exit(code=2)
            result = api.radio_power(power, action)
            ok(result["detail"])
        else:
            typer.echo(f"{'ID':<12} {'NAME':<20} {'CAT':<22} {'POWER':<9} REACHABLE")
            for row in api.list_radios():
                reachable = {True: "yes", False: "NO", None: "?"}[row.get("reachable")]
                cat_address = f"{row['cat_host']}:{row['cat_port']}"
                typer.echo(
                    f"{row['id']:<12} {row['name']:<20} {cat_address:<22} "
                    f"{row['power_method']:<9} {reachable}"
                )
    except ApiError as e:
        fail(e)


@admin_app.command("sessions")
def admin_sessions(
    limit: int = typer.Option(20, "--limit", help="How many sessions to show"),
    force_release: int = typer.Option(None, "--force-release", help="Assignment id to force-release"),
) -> None:
    """List sessions or force-release one."""
    api, _ = get_api()
    try:
        if force_release is not None:
            result = api.force_release(force_release)
            ok(f"Force-released {result['forced']} (was {result['callsign']}).")
            return
        typer.echo(f"{'ID':<6} {'RADIO':<12} {'CALLSIGN':<10} {'STATE':<11} EXPIRES")
        for row in api.list_assignments(limit):
            typer.echo(
                f"{row['id']:<6} {row['radio']['id']:<12} {row['callsign']:<10} "
                f"{row['state']:<11} {row['expires_at']}"
            )
    except ApiError as e:
        fail(e)


@admin_app.command("audit")
def admin_audit(
    hours: float = typer.Option(None, "--hours", help="Only entries from the last N hours"),
    actor: str = typer.Option(None, "--user", help="Only entries for this callsign"),
    limit: int = typer.Option(50, "--limit", help="Maximum entries to show"),
) -> None:
    """Read the audit trail."""
    api, _ = get_api()
    try:
        entries = api.audit(hours=hours, actor=actor, limit=limit)
    except ApiError as e:
        fail(e)
    typer.echo(f"{'TIMESTAMP':<26} {'ACTOR':<12} {'ACTION':<20} DETAIL")
    for entry in entries:
        typer.echo(
            f"{entry['timestamp']:<26} {entry['actor']:<12} {entry['action']:<20} {entry['detail']}"
        )


if __name__ == "__main__":
    app()
