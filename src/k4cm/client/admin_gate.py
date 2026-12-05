"""Keep the details of the admin commands to admins.

Every member can see that `k4cm admin` exists, but only a member whose key is
an admin key sees what it contains: its commands, their help, and the
admin-only options of member commands (those whose help starts with "Admin:").
Anyone else is told the commands are for site administrators.

This is presentation, not security. The server checks the admin flag on every
admin endpoint (`auth.require_admin`) whatever the client shows. So the check
here fails closed and quietly: if the server can't be asked, the admin
commands stay hidden, with the reason given to whoever tries one.

Asking the server takes a round trip, so it happens only when the admin group
itself is touched (its help, its completion, or one of its commands) or an
admin-only option's help is shown, never for ordinary member commands.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import typer
from typer.core import TyperCommand, TyperGroup, TyperOption

ADMIN_PREFIX = "Admin:"
CHECK_TIMEOUT = 5.0


@dataclass(frozen=True)
class AdminStatus:
    is_admin: bool
    reason: str  # why not, for the message shown to a non-admin


# Per server and key, so one process (a test run) can act as several members.
_status: dict[tuple[str, str], AdminStatus] = {}


def admin_status() -> AdminStatus:
    """Ask the server, once per run, whether this machine's key is an admin's."""
    from .api import ApiError, ServerApi
    from .config import ConfigError, load_config

    try:
        config = load_config()
        config.validate()
    except ConfigError as e:
        return AdminStatus(False, f"Could not confirm admin rights: {e}")
    key = (config.server_url, config.api_key)
    if key not in _status:
        try:
            me = ServerApi(config, timeout=CHECK_TIMEOUT).me()
        except ApiError as e:
            return AdminStatus(False, f"Could not confirm admin rights with the server: {e}")
        if me.get("is_admin"):
            _status[key] = AdminStatus(True, "")
        else:
            _status[key] = AdminStatus(False, f"{me.get('callsign', 'Your key')} is not an administrator's key.")
    return _status[key]


def _restricted_text() -> str:
    return (
        "The 'k4cm admin' commands are for site administrators only. "
        + admin_status().reason
        + " Ask your station administrator if you need one of them."
    )


def _refusal(name: str) -> Any:
    """Stands in for any admin command a non-admin names, revealing nothing."""
    stub = typer.Typer(add_completion=False)

    @stub.command(
        name=name,
        help=_restricted_text(),
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
    def refuse(args: list[str] = typer.Argument(None, hidden=True)) -> None:
        typer.secho(_restricted_text(), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    return typer.main.get_command(stub)


class AdminGroup(TyperGroup):
    """The `k4cm admin` group: its contents are listed only to admins."""

    def list_commands(self, ctx: Any) -> list[str]:
        return super().list_commands(ctx) if admin_status().is_admin else []

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        if admin_status().is_admin:
            return super().get_command(ctx, cmd_name)
        return _refusal(cmd_name)

    def format_help(self, ctx: Any, formatter: Any) -> None:
        if admin_status().is_admin:
            return super().format_help(ctx, formatter)
        # Printed rather than written to `formatter`: Typer prints its own help
        # directly too, and drops the formatter's text for `k4cm admin` alone.
        typer.echo(_restricted_text())


class MemberCommand(TyperCommand):
    """A member command with admin-only options, hidden from non-admins' help."""

    def format_help(self, ctx: Any, formatter: Any) -> None:
        admin_only = [
            p for p in self.params
            if isinstance(p, TyperOption) and not p.hidden and (p.help or "").startswith(ADMIN_PREFIX)
        ]
        if not admin_only or admin_status().is_admin:
            return super().format_help(ctx, formatter)
        for param in admin_only:
            param.hidden = True
        try:
            return super().format_help(ctx, formatter)
        finally:
            for param in admin_only:
                param.hidden = False
