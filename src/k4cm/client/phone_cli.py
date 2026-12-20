"""`k4cm phone` — sign an iPhone or iPad in to the phone page.

The member runs it here, where their API key already is; the key never goes
to the phone. The server issues a one-time code (valid ten minutes) and this
shows it as a QR code for the camera and as eight characters to type. The
code travels in the link's fragment (`/m/#pair=...`), which browsers do not
send to servers, so it stays out of logs. See server/devices.py.

The QR code is drawn with explicit black-on-white colours rather than the
terminal's own: on a dark theme, "use the text colour" would invert it, and
phone cameras do not reliably read inverted codes.
"""

from __future__ import annotations

import typer

from .api import ApiError
from .schedule_cli import fmt_when

# ANSI: bright white and black, foreground (top half) and background (bottom half).
_FG = {True: "30", False: "97"}
_BG = {True: "40", False: "107"}
_RESET = "\033[0m"


def qr_lines(text: str, border: int = 2) -> list[str]:
    """A QR code for `text` as terminal lines, two modules per character row."""
    import segno

    matrix = [list(map(bool, row)) for row in segno.make(text, error="m", boost_error=False).matrix]
    size = len(matrix)
    light = [False] * (size + 2 * border)
    rows = [light] * border + [[False] * border + row + [False] * border for row in matrix] + [light] * border
    if len(rows) % 2:
        rows.append(light)
    lines = []
    for top, bottom in zip(rows[0::2], rows[1::2], strict=True):
        cells = "".join(f"\033[{_FG[t]};{_BG[b]}m\u2580" for t, b in zip(top, bottom, strict=True))
        lines.append(cells + _RESET)
    return lines


def phone(
    list_: bool = typer.Option(False, "--list", help="Show the devices signed in as you"),
    revoke: int = typer.Option(None, "--revoke", metavar="ID", help="Sign out one device (its id from --list)"),
    no_qr: bool = typer.Option(False, "--no-qr", help="Show only the link and the code, no QR code"),
) -> None:
    """Sign your iPhone or iPad in to the phone page (scan the QR code it shows).

    The phone gets a sign-in of its own; your API key stays here. Each device
    can be signed out on its own with --revoke.
    """
    from . import main

    api, cfg = main.get_api()
    try:
        if list_:
            _show_devices(api.devices(), cfg)
            return
        if revoke is not None:
            result = api.revoke_device(revoke)
            typer.secho(f"Signed out #{result['revoked']} {result['name']}.", fg=typer.colors.GREEN)
            return
        pairing = api.pair_device()
    except ApiError as e:
        main.fail(e)

    link = f"{cfg.server_url.rstrip('/')}/m/#pair={pairing['code']}"
    minutes = pairing["valid_seconds"] // 60
    if no_qr:
        typer.echo("On the iPhone or iPad:\n")
        typer.echo(f"  open     {link}")
    else:
        typer.echo("Scan this with the iPhone or iPad camera, then open the link it offers:\n")
        for line in qr_lines(link):
            typer.echo("  " + line)
        typer.echo("")
        typer.echo(f"  or open  {link}")
    typer.echo(f"  or type  {pairing['display']}  on the page's sign-in screen\n")
    typer.echo(
        f"Valid once, for {minutes} minutes (until {fmt_when(pairing['expires_at'], cfg, with_year=False)}). "
        "Add the page to the Home Screen with Share → Add to Home Screen."
    )


def _show_devices(devices: list[dict], cfg) -> None:
    if not devices:
        typer.echo("No devices are signed in as you. Run 'k4cm phone' to sign one in.")
        return
    typer.echo(f"{'ID':>4}  {'DEVICE':<24} {'SIGNED IN':<18} {'LAST USED':<18} FROM")
    for d in devices:
        typer.echo(
            f"{d['id']:>4}  {d['name'][:24]:<24} {fmt_when(d['created_at'], cfg, with_year=False):<18} "
            f"{fmt_when(d['last_seen_at'], cfg, with_year=False):<18} {d.get('last_addr') or '-'}"
        )
    typer.echo("\nSign one out with 'k4cm phone --revoke ID'.")
