"""The phone page is served whole, locked down, and needs no sign-in to load
(it signs in through /devices once it is running)."""

from __future__ import annotations

from k4cm.server import phone_page


async def test_the_page_is_served_with_a_strict_policy(api):
    response = await api.get("/m/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert '<script src="/m/app.js"' in response.text


async def test_the_bare_address_redirects_to_the_page(api):
    response = await api.get("/m", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == "/m/"


async def test_script_styles_and_manifest(api):
    js = await api.get("/m/app.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    css = await api.get("/m/app.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    manifest = await api.get("/m/manifest.webmanifest")
    assert manifest.json()["start_url"] == "/m/"


async def test_the_home_screen_icons_are_pngs(api):
    for size in (180, 512):
        response = await api.get(f"/m/icon-{size}.png")
        assert response.status_code == 200
        assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = int.from_bytes(response.content[16:20], "big"), int.from_bytes(response.content[20:24], "big")
        assert (width, height) == (size, size)
    assert (await api.get("/m/icon-64.png")).status_code == 404


def test_the_script_never_writes_markup_from_data():
    """Everything from the server goes in as text: no innerHTML anywhere."""
    assert "innerHTML" not in phone_page.JS
    assert "outerHTML" not in phone_page.JS
    assert "insertAdjacentHTML" not in phone_page.JS


def test_the_script_sends_the_page_header():
    assert '"X-K4CM-Page": "1"' in phone_page.JS


async def test_a_session_tells_the_page_how_long_it_has_to_connect(api, server):
    await api.post("/assignments", json={"radio": "k4a"}, headers=server.headers("W1AW"))
    state = (await api.get("/assignments/current", headers=server.headers("W1AW"))).json()
    assert state["assignment"]["connect_within_minutes"] == server.config.monitor.disconnect_grace_minutes
    assert state["assignment"]["ack_grace_minutes"] == server.config.session.ack_grace_minutes
