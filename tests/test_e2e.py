"""End-to-end: the real CLI against a live HTTP server and fake K4s.

The server runs in its own thread; CLI invocations run in worker threads so the
test's event loop stays free to serve the fake radios.
"""

from __future__ import annotations

import asyncio
import re
import threading

import pytest
import pytest_asyncio
import uvicorn
from typer.testing import CliRunner

from k4cm.client.config import ClientConfig, save_config
from k4cm.client.main import app as cli


class LiveServer:
    def __init__(self, fixture, base_url: str):
        self.fixture = fixture
        self.base_url = base_url


@pytest_asyncio.fixture
async def live(server, tmp_path, monkeypatch):
    """Serve the app over localhost HTTP and point a configured CLI at it."""
    server.add_user("ADMIN", is_admin=True)
    server.add_user("W1AW")

    config = uvicorn.Config(server.app, host="127.0.0.1", port=0, log_level="error", lifespan="on")
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()

    for _ in range(200):
        if uvicorn_server.started:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("uvicorn did not start")

    port = uvicorn_server.servers[0].sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    client_dir = tmp_path / "client"
    client_dir.mkdir()
    monkeypatch.setenv("K4CM_CLIENT_DIR", str(client_dir))
    save_config(
        ClientConfig(
            server_url=base_url,
            callsign="W1AW",
            api_key=server.keys["W1AW"],
            radio_host="127.0.0.1",
            radio_cat_port=server.local_radio.cat_port,
        ),
        client_dir / "config.toml",
    )

    try:
        yield LiveServer(server, base_url)
    finally:
        uvicorn_server.should_exit = True
        await asyncio.to_thread(thread.join, 10)


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class _Plain:
    """A CLI result whose output has no colour codes. CI forces colour, and
    Rich styles '--' and the option name separately in help text."""

    def __init__(self, result):
        self.exit_code = result.exit_code
        self.output = _ANSI.sub("", result.output)


async def run_cli(*args: str) -> _Plain:
    """Invoke the CLI off the event loop so the fake radios keep serving."""
    return _Plain(await asyncio.to_thread(CliRunner().invoke, cli, list(args)))


async def test_status_lists_the_sites_radios(live):
    result = await run_cli("status")
    assert result.exit_code == 0, result.output
    assert "k4a" in result.output
    assert "free" in result.output


async def test_request_connects_the_local_panel_then_release_frees_it(live):
    fixture = live.fixture

    result = await run_cli("request", "k4a", "--no-watch")
    assert result.exit_code == 0, result.output
    assert "K4 Alpha is yours" in result.output
    assert "connected" in result.output

    # The central radio holds the issued password and one attached client.
    assert fixture.radio_a.client_count == 1
    assert fixture.db.live_assignment_for_radio("k4a").callsign == "W1AW"

    status = await run_cli("status")
    assert "in use by W1AW" in status.output

    released = await run_cli("release")
    assert released.exit_code == 0, released.output
    assert fixture.radio_a.client_count == 0
    assert fixture.radio_a.rrc == 0
    assert fixture.db.live_assignment_for_radio("k4a") is None


async def test_requesting_an_unreachable_radio_reports_the_failure(live):
    result = await run_cli("request", "k4dead", "--no-watch")
    assert result.exit_code == 1
    assert "not reachable" in result.output
    assert live.fixture.db.live_assignment_for_radio("k4dead") is None


async def test_busy_radio_offers_the_queue(live):
    fixture = live.fixture
    await run_cli("request", "k4a", "--no-watch")  # W1AW takes it

    # A second user, configured in a separate client directory.
    import os

    second_dir = fixture.config.data_dir / "client2"
    second_dir.mkdir(parents=True, exist_ok=True)
    fixture.add_user("K2ABC")
    save_config(
        ClientConfig(
            server_url=live.base_url,
            callsign="K2ABC",
            api_key=fixture.keys["K2ABC"],
            radio_host="127.0.0.1",
            radio_cat_port=fixture.local_radio.cat_port,
        ),
        second_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(second_dir)

    result = await run_cli("request", "k4a", "--no-watch", "--queue")

    assert result.exit_code == 1
    assert "in use by W1AW" in result.output
    assert "Queued for K4 Alpha. You're #1." in result.output
    assert fixture.db.queue_depth("k4a") == 1


async def test_version_shows_the_client_and_the_server(live):
    from k4cm import __version__

    result = await run_cli("--version")
    assert result.exit_code == 0, result.output
    assert f"k4cm {__version__} (client)" in result.output
    assert f"k4cm-server {__version__} at {live.base_url}" in result.output
    assert "newer than this client" not in result.output


async def test_version_still_shows_the_client_without_a_server(tmp_path, monkeypatch):
    from k4cm import __version__

    monkeypatch.setenv("K4CM_CLIENT_DIR", str(tmp_path / "unconfigured"))
    result = await run_cli("--version")
    assert result.exit_code == 0, result.output
    assert f"k4cm {__version__} (client)" in result.output
    assert "not configured" in result.output


async def test_member_cannot_run_admin_commands(live):
    result = await run_cli("admin", "users")
    assert result.exit_code == 1
    assert "for site administrators only" in result.output
    assert "W1AW is not an administrator's key" in result.output


async def test_member_is_told_admin_exists_but_not_what_it_holds(live):
    top = await run_cli("--help")
    assert "admin" in top.output and "administrators only" in top.output

    for args in (("admin",), ("admin", "--help"), ("admin", "usage", "--help")):
        result = await run_cli(*args)
        assert "for site administrators only" in result.output, args
        for command in ("users", "radios", "sessions", "audit", "service", "probes", "--force-release", "--days"):
            assert command not in result.output, (args, command)

    add_help = await run_cli("schedule", "add", "--help")
    assert add_help.exit_code == 0, add_help.output
    assert "--start" in add_help.output and "--override" not in add_help.output


async def test_admin_sees_the_admin_commands_and_options(live, tmp_path):
    import os

    admin_dir = tmp_path / "admin-help"
    admin_dir.mkdir()
    save_config(
        ClientConfig(server_url=live.base_url, callsign="ADMIN", api_key=live.fixture.keys["ADMIN"]),
        admin_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(admin_dir)

    listing = await run_cli("admin", "--help")
    for command in ("users", "radios", "sessions", "audit", "service", "usage", "probes"):
        assert command in listing.output, command
    assert "--override" in (await run_cli("schedule", "add", "--help")).output


async def test_the_server_refuses_a_member_whatever_the_client_shows(live):
    import httpx

    async with httpx.AsyncClient(base_url=live.base_url) as client:
        for path in ("/users", "/usage", "/probes", "/audit"):
            response = await client.get(path, headers=live.fixture.headers("W1AW"))
            assert response.status_code == 403, path


async def test_admin_usage_reports_who_used_what(live, tmp_path):
    import os

    fixture = live.fixture
    await run_cli("request", "k4a", "--no-watch")
    await run_cli("release")

    admin_dir = tmp_path / "admin-usage"
    admin_dir.mkdir()
    save_config(
        ClientConfig(server_url=live.base_url, callsign="ADMIN", api_key=fixture.keys["ADMIN"]),
        admin_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(admin_dir)

    report = await run_cli("admin", "usage")
    assert report.exit_code == 0, report.output
    assert "W1AW" in report.output and "K4 Alpha" in report.output and "released" in report.output
    assert "Totals by member" in report.output

    as_csv = await run_cli("admin", "usage", "--days", "7", "--csv")
    assert as_csv.exit_code == 0, as_csv.output
    header, row = as_csv.output.strip().splitlines()[:2]
    assert header.startswith("start,end,callsign,device_kind")
    assert ",W1AW,radio,k4a,K4 Alpha," in row

    too_long = await run_cli("admin", "usage", "--days", "40")
    assert too_long.exit_code == 2 and "from 1 to 31" in too_long.output


async def test_admin_probes_lists_who_was_turned_away(live, tmp_path):
    import os

    import httpx

    async with httpx.AsyncClient(base_url=live.base_url) as client:
        await client.get("/wp-login.php")
        await client.get("/me", headers={"Authorization": "Bearer wrong"})

    admin_dir = tmp_path / "admin-probes"
    admin_dir.mkdir()
    save_config(
        ClientConfig(server_url=live.base_url, callsign="ADMIN", api_key=live.fixture.keys["ADMIN"]),
        admin_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(admin_dir)

    report = await run_cli("admin", "probes")
    assert report.exit_code == 0, report.output
    assert "2 attempts from 1 address" in report.output
    assert "api: unknown path x1 (/wp-login.php)" in report.output
    assert "api: unknown API key x1" in report.output
    # The test client is on 127.0.0.1, where W1AW's CLI calls come from too.

    as_csv = await run_cli("admin", "probes", "--csv")
    assert as_csv.exit_code == 0, as_csv.output
    assert as_csv.output.splitlines()[0].startswith("source,members,target,reason,attempts")


async def test_admin_commands_with_an_admin_key(live, tmp_path):
    import os

    fixture = live.fixture
    admin_dir = tmp_path / "admin"
    admin_dir.mkdir()
    save_config(
        ClientConfig(
            server_url=live.base_url, callsign="ADMIN", api_key=fixture.keys["ADMIN"]
        ),
        admin_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(admin_dir)

    users = await run_cli("admin", "users")
    assert users.exit_code == 0, users.output
    assert "W1AW" in users.output

    radios = await run_cli("admin", "radios")
    assert radios.exit_code == 0, radios.output
    assert "K4 Alpha" in radios.output

    created = await run_cli("admin", "users", "--add", "n0new")
    assert created.exit_code == 0, created.output
    assert "API key (shown once)" in created.output
    assert fixture.db.get_user("N0NEW") is not None


async def test_admin_force_release_and_audit(live, tmp_path):
    import os

    fixture = live.fixture
    await run_cli("request", "k4a", "--no-watch")
    assignment_id = fixture.db.live_assignment_for_radio("k4a").id

    admin_dir = tmp_path / "admin2"
    admin_dir.mkdir()
    save_config(
        ClientConfig(server_url=live.base_url, callsign="ADMIN", api_key=fixture.keys["ADMIN"]),
        admin_dir / "config.toml",
    )
    os.environ["K4CM_CLIENT_DIR"] = str(admin_dir)

    forced = await run_cli("admin", "sessions", "--force-release", str(assignment_id))
    assert forced.exit_code == 0, forced.output
    assert fixture.db.live_assignment_for_radio("k4a") is None

    audit = await run_cli("admin", "audit")
    assert audit.exit_code == 0, audit.output
    assert "session.forced" in audit.output


async def test_phone_pairs_a_device_that_then_acts_for_the_member(live):
    import httpx

    from k4cm.server import devices

    result = await run_cli("phone", "--no-qr")
    assert result.exit_code == 0, result.output
    match = re.search(r"/m/#pair=([A-Z0-9]{8})", result.output)
    assert match, result.output
    code = match.group(1)
    assert f"{code[:4]}-{code[4:]}" in result.output

    async with httpx.AsyncClient(base_url=live.base_url) as phone:
        claimed = await phone.post(
            "/devices/claim", json={"code": code, "name": "iPad"}, headers={devices.PAGE_HEADER: "1"}
        )
        assert claimed.status_code == 201, claimed.text
        assert (await phone.get("/me")).json()["callsign"] == "W1AW"

        listed = await run_cli("phone", "--list")
        assert listed.exit_code == 0, listed.output
        assert "iPad" in listed.output
        device_id = live.fixture.db.list_devices("W1AW")[0].id

        revoked = await run_cli("phone", "--revoke", str(device_id))
        assert revoked.exit_code == 0, revoked.output
        assert "Signed out" in revoked.output
        assert (await phone.get("/me")).status_code == 401


async def test_phone_draws_a_qr_code_by_default(live):
    result = await run_cli("phone")
    assert result.exit_code == 0, result.output
    assert "\u2580" in result.output


async def test_admin_user_list_counts_phones(live, tmp_path, monkeypatch):
    admin_dir = tmp_path / "admin-client"
    admin_dir.mkdir()
    save_config(
        ClientConfig(server_url=live.base_url, callsign="ADMIN", api_key=live.fixture.keys["ADMIN"]),
        admin_dir / "config.toml",
    )
    monkeypatch.setenv("K4CM_CLIENT_DIR", str(admin_dir))
    result = await run_cli("admin", "users")
    assert result.exit_code == 0, result.output
    assert "PHONES" in result.output
