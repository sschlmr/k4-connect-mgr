# Phone page (0.4.0) — design note

Status: released in 0.4.0, 2026-12-20. Field-tested with QK4 on an iPad over Wi-Fi
and cellular (tethered through an iPhone), Home Screen sign-in included.

## Goal

A member with an iPhone or iPad running QK4 can get a radio without a computer
at hand: see which radios are free, request one, read the connection details
into QK4, extend or release, and wait in a queue. The page is served by
`k4cm-server` itself at `https://mh01.net:8443/m`, so there is nothing to
install; added to the Home Screen it opens like an app.

It is a second front end to the same API the CLI uses. Every rule (queues,
bookings, maintenance holds, deadlines, the relay's address check) stays in
`AssignmentManager`; the page adds no rule of its own.

## Decided

- **Sign-in is self-service** (2026-12-20): `k4cm phone` on the member's own
  computer, where they are already signed in with their API key. An
  admin-issued link (`k4cm admin phone CALL`) is left for when a member has no
  computer; the token model below allows adding it without changes.
- The API key never reaches the phone.

## Signing in a phone

1. `k4cm phone` asks the server for a pairing code (`POST /devices/pair`,
   bearer-authenticated). The server stores only its hash, with the
   callsign and an expiry of 10 minutes, single use.
2. The CLI shows a QR code for `https://mh01.net:8443/m/#pair=<code>` and the
   same code as 8 characters to type, in case the camera route does not suit.
   The code is in the URL *fragment*, which browsers never send to a server,
   so it does not appear in logs or `Referer` headers.
3. The page reads the fragment, removes it from the address bar, and posts
   the code to `POST /devices/claim` with a device name ("iPad", taken from
   the browser, editable). The server marks the code used and creates a
   **device sign-in**: a random token, stored hashed, returned as a cookie
   (`HttpOnly; Secure; SameSite=Strict; Path=/`), so the page's own scripts
   cannot read it.
4. `require_user` accepts either the bearer key, as now, or a device cookie.
   Requests that change anything must also carry a fixed custom header,
   which other sites cannot send without a CORS preflight that the server
   never approves: together with `SameSite=Strict`, that stops cross-site
   request forgery.

Device sign-ins last until revoked, or until 90 days without use.
`k4cm phone --list` shows a member's devices (name, created, last used, last
address) and `k4cm phone --revoke <id>` ends one; the admin's
`k4cm admin users` gains a device count, and disabling a user disables their
devices with them. Failed claims are throttled and recorded as probes, like
bad API keys.

New tables: `pairing_codes` (code_hash, callsign, expires_at, used_at) and
`devices` (id, callsign, token_hash, name, created_at, last_seen_at,
last_addr, revoked_at). Every step is audited: `device.pair`, `device.claim`,
`device.revoke`, `device.expired`.

## What the page shows (first version)

- **Radios**: one card each — free, or in use (by whom, until when), queue
  length, next booking, maintenance hold with its reason.
- **Request** a free radio (duration choice as in the CLI); **join the queue**
  for a busy one, see the position, **accept or decline** an offer before
  `queue_hold` runs out.
- **My session**: a countdown to the deadline, **Extend**, **Release**, and the
  QK4 details with copy buttons — host, port (the relay port), password (the
  session password, QK4's PSK) — plus a reminder of QK4's settings (TLS on,
  identity empty).
- **Bookings**: upcoming bookings for the next few days, read only. Creating
  and editing stay in `k4cm calendar`.

Status is polled every 10 seconds while the page is visible (every 4 while a
session waits for QK4 to connect), through
`GET /assignments/current`, which also refreshes the member's address for the
relay (`note_client_addr`) — exactly what the CLI watcher does.

## Using it with QK4

QK4 offers no way for another app to hand it connection details on iOS (no
URL scheme in its `Info.plist`; checked 2026-12-20). Its only hook is the
desktop `--connect <saved name>`, which opens a radio already saved in QK4.
So the first version is copy and paste:

- **Once:** in QK4, save one entry per station radio: host `mh01.net`, port =
  that radio's relay port (27201 for k4-1, 27211 for k4-2), *Use TLS* on,
  identity empty. These never change.
- **Each session:** request on the page, tap *Copy* next to the password,
  paste it into the saved entry's PSK field in QK4, connect. QK4 need not be
  running when the request is made.

The password must be pasted every session: it is fresh and random per session
by design, so an old one never opens the radio again. The page tells the
member to connect within `disconnect_grace` (5 minutes) or the radio is taken
back, shows the time left, and asks that the page and QK4 run on the same
device or network, for the relay's address check. QK4 must stay in the
foreground while operating; iOS suspends background apps.

Later, possibly: QK4 is open source; if it registered a link such as
`qk4://connect?host=…&port=…&psk=…`, the page could offer *Open in QK4*
and skip the paste. That is a change to QK4, to propose to its author once
the copy-and-paste flow has proved itself.

## Known problems and how they are handled

**Expiry warnings while the page is closed.** Safari stops a page's scripts in
the background, so the page cannot acknowledge the expiry warning the way the
CLI watcher does. First version: the deadline is shown prominently and, while
the page is open, the warning asks the member to extend, release, or confirm
("I'll stop then"), as the CLI watcher does. The page never acknowledges on its
own, since acknowledging gives up `ack_grace`. An unanswered session ends at
deadline + `ack_grace`, as it would for a CLI user who walked away. Follow-up
(0.4.x): Web Push, which iOS allows for Home Screen web apps, to deliver
"ends in 10 minutes — Extend / Release" to a locked phone.

**Notices are taken once.** `take_notices` hands each notice to whichever
client polls first. With the CLI watcher and the page both open, one would
miss it. The page will read notices without taking them (a `peek` flag) and
mark the ones it shows as seen, so the CLI keeps its current behaviour.

**Two devices, one address.** The relay admits the address the member last
used for the API. If the CLI watcher on a computer and the page on a phone
both poll during one session, the address flips between them, and the
`session.address` audit row repeats. As built, the page refreshes the address on
every poll, like the watcher: the page only polls while it is on screen, and
the device the member is looking at is the one about to connect QK4. Testing
will show whether that needs narrowing.

**Cellular networks.** On cellular, the page's requests and QK4's link may
leave the carrier through different public addresses. mh01.net is IPv4-only,
which removes one source of mismatch. The first field test is QK4 on the
iPad over cellular. If the relay refuses it, the options are a per-session
address learned from the first relay connection after a page action, or a
looser check for device sessions; the choice waits for the evidence.

**Home Screen storage.** iOS gives a Home Screen web app storage separate from
Safari's, and whether a cookie set in Safari carries over when the page is
added varies by iOS version. Hence the typed code: a member can add the page
to the Home Screen first and sign in from inside it. To be confirmed on the
iPad.

**Typing `mh01.net:8443` without `https://`.** The browser tries `http://`
and the server closes the connection (seen 2026-12-17). The QR code and the
guide always carry the full `https://` address; a redirect on the same port is
not planned.

## Not in the first version

Booking creation and editing on the phone; admin functions; Web Push; an
admin-issued pairing link; anything for a K4/0 (a phone cannot drive the
panel's CAT port, and QK4 is the radio client here).

## Pieces

- Server: `devices` and `pairing_codes` tables; `/devices/pair`, `/devices/claim`,
  `/devices`, `DELETE /devices/{id}`; cookie support in `require_user`; the
  page at `/m` as a string module like `calendar_page.py`, plus a manifest and
  icon for the Home Screen; notices `peek`.
- Client: `k4cm phone` (QR in the terminal via `segno`, a pure-Python library
  added as a dependency and a PyInstaller hidden import), `--list`, `--revoke`.
- Docs: README and guide sections for members and for the admin.
- Tests: pairing (expiry, single use, throttling), cookie auth and the custom
  header, revocation, user disable, page served, notices peek, address
  refresh; an e2e test pairing a device and requesting through the cookie.
