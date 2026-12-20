"""Phone sign-ins: pairing codes, the device cookie, and what a device may do."""

from __future__ import annotations

from datetime import timedelta

from k4cm.models import utcnow
from k4cm.server import devices

PAGE = {devices.PAGE_HEADER: "1"}


async def pair(api, server, callsign: str = "W1AW") -> dict:
    response = await api.post("/devices/pair", headers=server.headers(callsign))
    assert response.status_code == 201, response.text
    return response.json()


async def claim(api, code: str, name: str = "iPad", headers: dict | None = None):
    response = await api.post(
        "/devices/claim", json={"code": code, "name": name}, headers=PAGE if headers is None else headers
    )
    api.cookies.clear()  # every test passes the cookie explicitly
    return response


async def sign_in(api, server, callsign: str = "W1AW", name: str = "iPad") -> dict[str, str]:
    """Pair and claim; the headers that act as the signed-in device."""
    code = (await pair(api, server, callsign))["code"]
    response = await claim(api, code, name)
    assert response.status_code == 201, response.text
    return {"Cookie": f"{devices.COOKIE}={response.cookies[devices.COOKIE]}"}


def actions(server, prefix: str) -> list[str]:
    return [e.action for e in reversed(server.db.list_audit()) if e.action.startswith(prefix)]


# -- pairing ---------------------------------------------------------------


async def test_a_pairing_code_signs_a_device_in_once(api, server):
    code = (await pair(api, server))["code"]
    assert len(code) == devices.CODE_LENGTH
    assert set(code) <= set(devices.CODE_ALPHABET)

    first = await claim(api, code)
    assert first.status_code == 201
    assert first.json()["callsign"] == "W1AW"
    cookie = first.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")

    again = await claim(api, code)
    assert again.status_code == 400
    assert "k4cm phone" in again.json()["detail"]
    assert actions(server, "device.") == ["device.pair", "device.claim"]


async def test_a_typed_code_may_have_a_dash_spaces_and_lower_case(api, server):
    code = (await pair(api, server))["code"]
    typed = f" {code[:4].lower()}-{code[4:].lower()} "
    assert (await claim(api, typed)).status_code == 201


async def test_an_expired_code_is_refused(api, server):
    code = (await pair(api, server))["code"]
    server.db._conn.execute(
        "UPDATE pairing_codes SET expires_at = ?", ((utcnow() - timedelta(seconds=1)).isoformat(),)
    )
    assert (await claim(api, code)).status_code == 400


async def test_a_wrong_code_is_audited_and_counted_as_a_probe(api, server):
    assert (await claim(api, "ABCDEFGH")).status_code == 400
    assert "auth.failed" in actions(server, "auth.")
    hits = server.db.probes_between(utcnow() - timedelta(hours=1), utcnow() + timedelta(hours=1))
    assert any(h["reason"] == "pairing code not valid" for h in hits)


async def test_a_claim_must_come_from_the_page(api, server):
    code = (await pair(api, server))["code"]
    assert (await claim(api, code, headers={})).status_code == 403
    assert (await claim(api, code)).status_code == 201, "a refused claim must not spend the code"


async def test_device_names_are_cleaned(api, server):
    headers = await sign_in(api, server, name="  My\tiPad\x00  Pro " + "x" * 60)
    listed = (await api.get("/devices", headers=headers)).json()["devices"]
    assert listed[0]["name"].startswith("My iPad Pro")
    assert len(listed[0]["name"]) == devices.NAME_MAX


# -- acting as a device ----------------------------------------------------


async def test_a_device_acts_for_its_member(api, server):
    headers = await sign_in(api, server)
    assert (await api.get("/me", headers=headers)).json()["callsign"] == "W1AW"
    response = await api.post("/assignments", json={"radio": "k4a"}, headers={**headers, **PAGE})
    assert response.status_code == 201, response.text
    assert (await api.delete("/assignments/current", headers={**headers, **PAGE})).status_code == 200


async def test_changes_from_a_device_need_the_page_header(api, server):
    headers = await sign_in(api, server)
    response = await api.post("/assignments", json={"radio": "k4a"}, headers=headers)
    assert response.status_code == 403
    assert server.db.live_assignment_for_callsign("W1AW") is None
    assert (await api.get("/status", headers=headers)).status_code == 200, "reads need no header"


async def test_a_device_cannot_pair_more_devices_or_use_admin_functions(api, server):
    member = await sign_in(api, server)
    assert (await api.post("/devices/pair", headers={**member, **PAGE})).status_code == 403
    admin = await sign_in(api, server, "ADMIN")
    assert (await api.get("/users", headers=admin)).status_code == 403
    assert (await api.get("/users", headers=server.headers("ADMIN"))).status_code == 200


async def test_an_unknown_cookie_is_refused(api, server):
    headers = {"Cookie": f"{devices.COOKIE}=not-a-real-token"}
    response = await api.get("/me", headers=headers)
    assert response.status_code == 401
    assert "k4cm phone" in response.json()["detail"]


async def test_a_device_unused_too_long_is_signed_out(api, server):
    headers = await sign_in(api, server)
    stale = utcnow() - devices.IDLE_LIMIT - timedelta(days=1)
    server.db._conn.execute("UPDATE devices SET last_seen_at = ?", (stale.isoformat(),))
    assert (await api.get("/me", headers=headers)).status_code == 401
    assert "device.expired" in actions(server, "device.")
    assert server.db.list_devices("W1AW") == []


async def test_use_is_recorded_without_a_write_per_request(api, server):
    headers = await sign_in(api, server)
    device = server.db.list_devices("W1AW")[0]
    await api.get("/me", headers=headers)
    assert server.db.get_device(device.id).last_seen_at == device.last_seen_at
    earlier = utcnow() - devices.TOUCH_EVERY - timedelta(seconds=1)
    server.db._conn.execute("UPDATE devices SET last_seen_at = ?", (earlier.isoformat(),))
    await api.get("/me", headers=headers)
    assert server.db.get_device(device.id).last_seen_at > earlier


# -- listing and revoking --------------------------------------------------


async def test_members_list_and_revoke_their_own_devices(api, server):
    ipad = await sign_in(api, server, name="iPad")
    await sign_in(api, server, name="iPhone")
    listed = (await api.get("/devices", headers=ipad)).json()["devices"]
    assert [(d["name"], d["current"]) for d in listed] == [("iPad", True), ("iPhone", False)]

    iphone_id = listed[1]["id"]
    assert (await api.delete(f"/devices/{iphone_id}", headers=server.headers("W1AW"))).status_code == 200
    assert [d["name"] for d in (await api.get("/devices", headers=ipad)).json()["devices"]] == ["iPad"]


async def test_one_member_cannot_revoke_anothers_device(api, server):
    await sign_in(api, server, "ADMIN")
    admins = server.db.list_devices("ADMIN")[0]
    response = await api.delete(f"/devices/{admins.id}", headers=server.headers("W1AW"))
    assert response.status_code == 404
    assert server.db.get_device(admins.id).revoked_at is None


async def test_a_device_can_sign_itself_out(api, server):
    headers = await sign_in(api, server)
    response = await api.delete("/devices/current", headers={**headers, **PAGE})
    assert response.status_code == 200
    assert devices.COOKIE in response.headers["set-cookie"]
    assert (await api.get("/me", headers=headers)).status_code == 401


async def test_resetting_a_key_signs_the_members_devices_out(api, server):
    headers = await sign_in(api, server)
    unused = (await pair(api, server))["code"]
    response = await api.post("/users/W1AW/reset-key", headers=server.headers("ADMIN"))
    assert response.json()["devices_signed_out"] == 1
    assert (await api.get("/me", headers=headers)).status_code == 401
    assert (await claim(api, unused)).status_code == 400, "codes issued before the reset are void"


async def test_deleting_a_member_removes_their_devices(api, server):
    headers = await sign_in(api, server)
    assert (await api.delete("/users/W1AW", headers=server.headers("ADMIN"))).status_code == 200
    assert (await api.get("/me", headers=headers)).status_code == 401
    assert server.db.list_devices("W1AW", include_revoked=True) == []


async def test_a_disabled_member_is_refused_on_their_devices(api, server):
    headers = await sign_in(api, server)
    server.db.set_user_enabled("W1AW", False)
    assert (await api.get("/me", headers=headers)).status_code == 401


async def test_the_user_list_shows_device_counts(api, server):
    await sign_in(api, server)
    users = {u["callsign"]: u for u in (await api.get("/users", headers=server.headers("ADMIN"))).json()}
    assert users["W1AW"]["devices"] == 1
    assert users["ADMIN"]["devices"] == 0


# -- notices ---------------------------------------------------------------


async def test_the_page_peeks_at_notices_and_leaves_them_for_the_watcher(api, server):
    server.db.add_notice("W1AW", "k4a is reserved from 19:00")
    headers = await sign_in(api, server)
    peeked = (await api.get("/assignments/current", params={"peek": "true"}, headers=headers)).json()
    assert [n["message"] for n in peeked["notices"]] == ["k4a is reserved from 19:00"]
    assert "id" in peeked["notices"][0]

    taken = (await api.get("/assignments/current", headers=server.headers("W1AW"))).json()
    assert [n["message"] for n in taken["notices"]] == ["k4a is reserved from 19:00"]
    again = (await api.get("/assignments/current", params={"peek": "true"}, headers=headers)).json()
    assert len(again["notices"]) == 1, "the page still sees the day's notices after the watcher took them"


async def test_the_page_asking_while_signed_out_is_not_counted_as_an_attack(api, server):
    response = await api.get("/me", headers=PAGE)
    assert response.status_code == 401
    assert response.json()["detail"] == "not signed in"
    assert "auth.failed" not in actions(server, "auth.")
    assert server.db.probes_between(utcnow() - timedelta(hours=1), utcnow() + timedelta(hours=1)) == []
    # Without the page's header it is an ordinary refused request.
    assert (await api.get("/me")).status_code == 401
    assert "auth.failed" in actions(server, "auth.")
