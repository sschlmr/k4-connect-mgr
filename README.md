# K4 Connect Manager

Shares a set of Elecraft K4 transceivers at a central site among members
operating remotely. A central server tracks which K4s exist, who is using
which one, and which are free; a local client CLI requests a specific radio,
receives a one-time password, and tells the user's own K4 or K4/0 to connect.
Members can also use QK4 (a software K4/0), on a computer or, through the
server's phone page, on an iPhone or iPad.

Access is enforced by the radios themselves: every assignment sets a freshly
generated random password on the K4, and every ending — release, reclaim,
expiry, force-release — replaces it with another random one, so an old password
never opens a session.

```
  home                                  central site (mh01.net)
  ─────────────────────────           ──────────────────────────────
  k4cm  ──── HTTPS ───────────────▶   k4cm-server  ──── CAT ────▶  K4 #1
   │        (API key,                  (SQLite: users,              K4 #2
   │         pinned cert)               sessions, queue, audit)     K4 #3
   ▼                                              │
  your K4 / K4-0  ──────── Elecraft remote link ──┘
```

## How a session works

1. `k4cm request k4a` asks the server for that specific radio.
2. The server checks it is enabled and free, and claims it for you in one
   atomic database step, so two simultaneous requests can never both get it.
   It then generates a random password and sets it on the radio
   (`RRP<password>;` plus `RRC1;`); if the radio doesn't answer, the claim is
   dropped.
3. The client tells your panel to connect to the radio's public address
   (`RRT<host>:<port>?<password>;`) and confirms the link came up.
4. The client keeps watching the session. Before the deadline it warns you and
   asks whether to accept the end time, extend, or release now.
5. When the session ends (release, expiry, reclaim or force-release), the server
   cuts the member's relayed link, scrambles the radio's password again, and
   offers the radio to whoever is next in that radio's queue.

Each K4 is requested by name — there is no pool of interchangeable radios — so
each has its own wait queue.

## Installing

Installers for every platform are on the
[Releases page](https://github.com/sschlmr/k4-connect-mgr/releases/latest):

| File | Who installs it |
|---|---|
| `k4cm-server-setup.exe` | The site administrator, on the Windows machine at the K4 site |
| `k4cm-client-setup.exe` | Members on Windows |
| `k4cm-client-<version>.pkg` | Members on macOS |
| `k4cm-client-<version>-linux-<arch>.tar.gz` (or `.deb`) | Members on Linux |

### Server (Windows, at the K4 site)

Download and run `k4cm-server-setup.exe`. It installs into `Program Files\K4 Connect Manager`,
registers two Task Scheduler jobs (start at boot, plus a watchdog every five
minutes that probes `/health` and relaunches the server if it is not
answering), and installs the Microsoft VC++ runtime if that is missing.

Then initialise the site:

```
k4cm-server init
```

This creates the config and database, generates a self-signed TLS certificate,
prints its SHA-256 fingerprint, and creates the admin account, printing its API
key once. **Publish that fingerprint to your users** — their client asks them to
confirm it. (With a publicly issued certificate, below, there is nothing to
publish.)

Add your radios to `C:\ProgramData\k4cm\server.toml`:

```toml
[[radios]]
id = "k4a"
name = "K4 #1"
host = "10.0.0.11"           # LAN address the server uses for CAT
cat_port = 9200
remote_port = 9204            # the radio's own remote-link port
relay_port = 9204             # port on THIS server that relays to remote_port
public_host = "mh01.net"      # where members' panels connect from home
public_port = 9204            # the router's forwarded port; defaults to relay_port
enabled = true
description = "Main station K4, tri-bander"
url = "https://mh01.net/radios/k4a"
capabilities = ["hf", "6m"]

  # Power-off is CAT (PS0;). Power-on needs hardware: a K4 accepts no commands
  # while off and has no Wake-on-LAN, so point this at your PDU or relay.
  [radios.power]
  method = "http"                     # or "command", or "none"
  url = "http://10.0.0.50/api/outlet/3/on"
  http_method = "POST"
  address = "10.0.0.50"
  outlet = "3"
  credentials_ref = "K4CM_PDU_MAIN"   # env var holding "user:password"
  cycle_delay_s = 10
```

Then `k4cm admin radios --reload` picks them up without a restart.

Members are only ever given `public_host`/`public_port`. On the site router:

- Forward the server's API port (8443) to the server PC.
- Forward each radio's public port to **the server PC's `relay_port`, not to the
  radio.** The server passes the link on to the radio and cuts it when the
  session ends. A K4 doesn't disconnect an attached panel by itself when its
  password changes, so the relay is what makes the end of a session stick. It
  also admits only the assigned member's address (`[relay] check_address`).
- **Never forward a CAT port.** CAT has no authentication: anyone who can
  reach it can read the radio's current password with `RRP;`, set a new one,
  or power the radio off.

If members reach the site over a VPN instead, set `public_host` to the server
PC's LAN address. The installer adds a Windows Firewall rule for the server
program, which covers the API and every relay port.

#### A publicly issued certificate (Let's Encrypt)

Optional, and needed for anything a member opens in a phone's browser: Safari
will not accept the self-signed certificate without a configuration profile.
A [Let's Encrypt](https://letsencrypt.org/) certificate for `mh01.net` is
trusted by every browser and by the client without a fingerprint. It is
obtained by proving control of the domain through a DNS record, so no extra
port is opened. On the Windows server PC, with Cloudflare hosting the DNS:

1. **Cloudflare API token.** In Cloudflare, *My Profile → API Tokens → Create
   Token*, template *Edit zone DNS*, zone resources *Include → Specific zone →
   mh01.net*. Whoever holds this token can get certificates for the domain:
   scope it to that one zone, and keep it only in win-acme's settings.
2. **Keep the `mh01.net` record "DNS only"** (grey cloud). Cloudflare's proxy
   would replace the server's certificate and cannot carry the relay ports.
3. **win-acme** (now also published as *simple-acme*; the program is still
   `wacs.exe`). Download the x64 "pluggable" build from
   [win-acme.com](https://www.win-acme.com/) or
   [simple-acme.com](https://simple-acme.com/) together with its Cloudflare
   validation plugin. Unblock both zips (*Properties → Unblock*) and extract
   both into one permanent folder, such as `C:\Program Files\win-acme`, not
   Downloads: the renewal task runs `wacs.exe` from wherever it was set up.
   In an administrator prompt in that folder:

   ```
   .\wacs.exe --baseuri https://acme-v02.api.letsencrypt.org/ --accepttos --source manual --host mh01.net --validation cloudflare --cloudflareapitoken <token> --store pemfiles --pemfilespath C:\ProgramData\k4cm\tls --installation none
   ```

   Keep it on one line: it then works in both PowerShell and cmd (a `^` line
   break works only in cmd). `--baseuri` selects Let's Encrypt, since recent
   versions default to ZeroSSL; `--accepttos` accepts that CA's subscriber
   agreement. Type the token in only here, never into notes or chat; if it
   leaks, roll it in Cloudflare. (If your version names an option
   differently, `wacs.exe --help` lists them; its interactive menu offers the
   same choices.) It writes PEM files named after the host into
   `C:\ProgramData\k4cm\tls` and adds its own Task Scheduler job that renews
   about every 60 days.
4. **Point the server at the files** in `server.toml`, using the names win-acme
   wrote (the certificate-plus-chain file, and the key):

   ```toml
   [server]
   tls_cert = "tls/mh01.net-chain.pem"
   tls_key  = "tls/mh01.net-key.pem"
   ```

   and restart the server once: end the server task, and the watchdog
   relaunches it within five minutes (or `schtasks /Run /TN "K4CM Server"`
   at once). The log's `TLS certificate:` line names the issuer and expiry;
   if the server will not start, the log's `cannot start:` line says why,
   most often a mistyped file name.

After that, renewals need nothing: the server checks the files every five
minutes and serves new ones to new connections without a restart, so live
relayed links are not cut (`tls.reloaded` in the audit). A renewal caught
half-written is retried at the next check while the old certificate stays in
service. If the certificate gets within 14 days of expiry the log warns daily
that the renewal task (or its token) has stopped working.

To renew by hand (to test, or after fixing the token), name the CA again,
since win-acme keeps renewals per CA and otherwise looks under ZeroSSL:

```
.\wacs.exe --renew --force --baseuri https://acme-v02.api.letsencrypt.org/
```

Let's Encrypt allows only a few certificates a week for one name, so do not
repeat it in a loop.

**Order of the switch.** Clients from 0.3.0 accept either a publicly issued
certificate or the one pinned at setup, so members who update first notice
nothing; `k4cm config` then removes their old pin. An older client knows only
its pin and reports "certificate does not match" until updated. Members keep
`https://mh01.net:8443` as the server URL.

A radio without `relay_port` is connected to directly. That works, but ending a
session then only stops *new* connections; a member who is connected stays on
until they disconnect. Use `relay_port` for every radio members reach from the
internet.

### Client (Windows, macOS, Linux)

Download and install the client package for your platform from the
[Releases page](https://github.com/sschlmr/k4-connect-mgr/releases/latest), then:

```
k4cm config
```

It asks for the server URL, your callsign, and the API key your administrator
issued, then checks the server's certificate. If it is publicly issued (Let's
Encrypt) there is nothing to confirm. If it is self-signed, it shows you its
fingerprint to confirm against the published one, and the confirmed
certificate is pinned: this machine then accepts that certificate or a
publicly issued one for the server's name, and nothing else.

Tab completion is optional: `k4cm --install-completion`, then open a new
terminal. **On a Mac using bash**, it writes the setup to `~/.bashrc`, which
Terminal's login shells never read, so also run this once:

```
echo '[ -f ~/.bash_completions/k4cm.sh ] && . ~/.bash_completions/k4cm.sh' >> ~/.bash_profile
```

zsh (the macOS default since Catalina), Linux and Windows PowerShell need nothing extra.
If zsh completion only works from the second Tab in each terminal, it was installed by
k4cm 0.2.3 or older: run `k4cm --install-completion` again after upgrading.

On any machine with Python 3.11+ you can skip the installers entirely:

```
pipx install git+https://github.com/sschlmr/k4-connect-mgr
```

See [packaging/README.md](packaging/README.md) for building the installers, and
for what to do about antivirus false positives (PyInstaller executables are
commonly flagged regardless of what they contain).

## Using it

The guide, [docs/k4cm-guide.md](docs/k4cm-guide.md), covers the whole service
in four parts: admin, user, calendar and internals. Every client installer puts
a copy on the member's machine (Windows: a Start menu shortcut; macOS and Linux:
`/usr/local/share/doc/k4cm/`); `k4cm docs` prints where it is on that machine.

```
k4cm status                 what every K4 is doing, and your own session
k4cm request k4a            take a specific K4 and connect your panel
k4cm request k4a --queue    join its queue instead if it is busy
k4cm watch                  watch sessions; connects auto-session bookings
k4cm release                disconnect and hand the radio back
k4cm queue --leave          leave the queue
k4cm request k4a -d 90m     ask for a shorter session than the default
k4cm schedule add k4a --start "2026-10-20 19:00" --duration 2h \
     --repeat weekly --on tue,thu --until 2026-12-31
k4cm schedule list --mine   bookings: yours, --member CALL, or everyone's
k4cm calendar               the booking calendar in your browser
k4cm phone                  sign your iPhone or iPad in to the phone page
k4cm docs                   where the guide is on this machine (--open opens it)
k4cm --version              this client's version and the server's
```

`k4cm request` stays running as the session watcher unless you pass
`--no-watch`. The watcher is what prompts you when the session is nearly over
and when a queued radio is offered to you; Ctrl-C stops watching without
affecting the session.

**QK4** (a software K4/0, including on iPhone and iPad) works today:
`k4cm request <radio> --no-connect`, then in QK4 tick **Use TLS (Encrypted)**,
set the port to the radio's public port and enter the session password as the
PSK. It must share an internet connection with the computer running k4cm. The
guide's "Using QK4 instead of a panel" has the details.

**The phone page**, `https://<server>:8443/m/`, does the same from an iPhone or
iPad without the computer: radios, request, release, extend, the queue, and the
session's QK4 details with copy buttons. `k4cm phone` signs a device in with a
one-time QR code (`--list`, `--revoke ID` manage them). It needs the server to
have a publicly issued certificate (above), since Safari will not accept a
self-signed one. See the guide's "From an iPhone or iPad".

### Administration

Every member can see that `k4cm admin` exists, but only a member whose key is
an administrator's sees its commands, their help, and the admin-only options of
`k4cm schedule`; anyone else is told the commands are for administrators. The
server enforces this independently on every admin request.

```
k4cm admin users                          list accounts
k4cm admin users --add W1AW               create one, printing its API key once
k4cm admin users --reset-key W1AW         issue a replacement key
k4cm admin radios                         list radios and reachability
k4cm admin radios --reload                re-read the radio inventory
k4cm admin radios --power k4a --action cycle
k4cm admin sessions                       recent and active sessions
k4cm admin sessions --force-release 42    end someone's session
k4cm admin audit --hours 24               read the audit trail
k4cm admin usage                          who used which radio in the last 24 h
k4cm admin usage --days 7 --user K6YU     ...or the last N hours/days (max 31)
k4cm admin usage --from 2026-11-01 --to 2026-11-30 --csv
                                          whole local days, for a spreadsheet
k4cm admin probes                         who was turned away at the open ports
k4cm admin probes --days 7 --all          (scanners, mostly); same windows as usage
k4cm admin service k4a --start "2026-10-20 09:00" --duration 4h
                                          mark a radio "Being serviced"
k4cm admin service k4a --start now --duration 2h
                                          ...starting now (also: noon, 2pm,
                                          tomorrow 9am, tue 19:00)
k4cm admin service all --start now --duration 3h --reason Lightning
                                          every radio at once, with a reason
                                          members see ("Being serviced (Lightning)")
k4cm schedule edit 12 --reason "Antenna work"
                                          change a block's reason
k4cm schedule add ... --override          book over members' bookings
```

If the admin key is ever lost, `k4cm-server reset-admin` run **on the server
machine** issues a new one. There is deliberately no remote path for this.

## Session policy

Set in `[session]` in `server.toml`:

| Setting | Default | Meaning |
|---|---|---|
| `max_session_minutes` | 240 | Length of a new session |
| `warn_period_minutes` | 15 | How early the user is warned |
| `ack_grace_minutes` | 5 | Extra time after the deadline for an unresponsive user |
| `extension_minutes` | 60 | What a granted extension adds |
| `queue_hold_minutes` | 10 | How long a freed radio is held for the next in queue |

An extension is granted only when nobody is queued for that radio. A user who
never answers the warning loses the radio once the ack grace expires, so radios
are never left tied up. Separately, `[monitor] disconnect_grace_minutes`
(default 5) reclaims a radio whose panel has been disconnected that long.

## Bookings

Members can book a radio ahead of time, once or on a repeating pattern: daily,
weekly on chosen days, monthly on dates (1-28 or the last day) or on a weekday
position (3rd Tuesday, last Friday), or yearly. Every series ends, by a count
or an ISO end date, and nothing may be booked more than a year ahead. Times
are entered in the member's local zone and a series keeps its local time
across daylight-saving changes.

- **Overlaps are refused.** A series is created with its clashing dates
  skipped, and the member is told which and whose.
- **A reservation is held for its owner** for `hold_minutes`. After that,
  others may borrow the radio, warned that the owner can take it back; when
  the owner asks for it, the borrower gets the usual warning and ack grace.
- **An auto-session booking** opens the session itself at the start time. The
  server cannot reach a member's panel, so a running `k4cm watch` connects it;
  without one the member runs `k4cm request` to take the session over.
- **Every other session ends at the next booking**, and an extension is
  refused if a booking, a "Being serviced" block or a queue is in its way.
- **Admins** can mark a radio "Being serviced" or book with `--override`;
  members' clashing dates are removed and they get a notice. A block can carry
  a short reason (up to 60 characters), shown in `k4cm status`, the schedule,
  the calendar and refusals. `all` in place of a radio blocks every radio over
  the same time — one block per radio, each changeable on its own; a radio
  already blocked then is left out and named in the preview.
- Owners are reminded `ending_notice_days` before a series' last date.

Set in `[schedule]` in `server.toml` (absent from older files; the defaults apply):

| Setting | Default | Meaning |
|---|---|---|
| `hold_minutes` | 10 | How long a reservation waits for its owner before others may borrow it |
| `ending_notice_days` | 30 | When to remind an owner their series is ending |

`k4cm calendar` serves a page on 127.0.0.1 that passes requests to the server
with the member's key; the browser never sees the key. A read-only iCalendar
feed is designed but deferred: Google Calendar would need the server reachable
from the internet with a publicly trusted certificate.

## Operations

- **Logs**: `C:\ProgramData\k4cm\logs\k4cm-server.log`, rotated. If the server
  won't stay up, look here first: a reason it cannot start (a `server.toml`
  mistake, a missing certificate, a port already in use) is logged as
  `cannot start: ...`. `watchdog.log` beside it records each restart; to run
  the server by hand while investigating, disable the **K4CM Server Watchdog**
  task first.
- **Audit trail**: every assignment, release, extension, reclaim, admin action,
  power action and failed login, in the database and readable with
  `k4cm admin audit`.
- **Usage report**: `k4cm admin usage` lists each session in the window (the
  last 24 hours by default, at most 31 days): when, who, which radio, how long
  it was held, how long a panel was actually connected, the traffic each way,
  and how it ended, then totals per member with the heaviest traffic first.

  ```
  WHEN                  WHO    WHAT  SESSION CONNECTED      DOWN       UP  ENDED
  Fri 4 Dec 11:02-13:15 K6YU   K4-1    2h13m     1h50m  412.0 MB  18.1 MB  released
  Sat 5 Dec 07:30-now   W1AW   K4-2      41m         -         -        -  in use
  ```

  DOWN (site to member) and UP both cross the site's internet link, so this is
  where to look when the data bill jumps. Traffic and connected time are
  measured only for radios with `relay_port`, since only then does the link
  pass through the server; `-` means not measured, not zero. Sessions that
  overlap the window are shown whole. The record is separate from the audit
  trail and kept for `[usage] retention_days` (365; 0 keeps it forever; read
  at startup). When a site upgrades to this version, the record is filled in
  from earlier sessions, with traffic for relayed links taken from the audit
  trail (to the nearest 0.1 MB). It names device kinds (`radio` today) so
  antennas, amplifiers and tuners can join it later.
- **Probe report**: `k4cm admin probes` lists the addresses turned away at the
  site's open ports in the window (same options as `usage`, plus `--source`
  and `--all`), most attempts first: relay connections refused (no session on
  that radio, or not the session member's address), API keys refused, and
  requests for paths the API does not have (`/wp-login.php`, `/.env`, ...).

  ```
  SOURCE           TRIES  FIRST SEEN       LAST SEEN        WHAT
  45.148.10.81       221  Fri 4 Dec 21:48  Fri 4 Dec 23:48  relay k4-1: no active session x212
                                                            api: unknown path x9 (/.env)
  73.15.2.200          2  Sat 5 Dec 15:48  Sat 5 Dec 16:48  relay k4-1: not the session member's address x2 (K6YU's session)
                                                            also used by member K6YU: probably not a scanner
  ```

  Attempts are counted per address and hour, so a scan costs one row, not
  thousands, and the first and last hour of a window count whole. An address
  a member has used is marked, since a refusal from there is usually that
  member after their address changed. A connection dropped before it sends an
  HTTP request (a bare port scan of 8443, a failed TLS handshake) is not seen.
  Kept for `[usage] retention_days`, like the usage record. On upgrade, the
  refused keys already in the audit trail are filled in; relay refusals were
  only written to the log before, so they start then.
- **Backups**: nightly by default into `C:\ProgramData\k4cm\backups\`, keeping
  14, taken with SQLite's online backup API so they are safe while running.
  `k4cm-server backup` takes one now. Point `[backup] directory` at a network
  share for off-machine copies. To restore: stop the scheduled task, replace
  `k4cm.db`, start it again.
- **Health**: `GET /health` needs no authentication and exposes no data.
- **A stuttering panel**: if a member's link stays up but the panadapter or
  audio pauses, and ping to the site looks clean, set `timing = true` under
  `[relay]` in `server.toml` and run `k4cm admin radios --reload` (no restart;
  open links are included). Every `timing_report_seconds` (10) the log gets a
  line per link, for example:

  ```
  relay timing K4-1 from 203.0.113.5 10.0s: radio->member 2210 chunks, 1.9 MB,
  longest gap 412 ms (6 >= 150 ms), longest send wait 1 ms (0 >= 150 ms),
  backlog up to 4.0 KB; member->radio ...; event loop late by up to 3 ms
  ```

  Gaps in `radio->member` mean the radio or the site LAN sent it that way.
  A large `event loop late` means this server stalled. Long send waits or a
  big backlog mean the path to the member is backing up. If all of them are
  small while the member still sees pauses, look at the member's internet path
  or the panel. (The operating system's send buffer can absorb a short
  backup, so a small backlog doesn't fully clear the path.) Set
  `timing = false` and reload again when you're done.

## Security notes

- All client/server traffic is HTTPS. The client refuses `http://` for anything
  but localhost, so API keys and radio passwords never cross the network in the
  clear.
- **Ending a session is enforced by the relay.** A K4 keeps an attached panel
  after its password is changed and `RRC0;` is sent; those only stop *new*
  connections, and there is no command to disconnect a client. So for radios
  with `relay_port` set, the server carries the link and cuts it when a session
  ends, and the K4 drops the client within seconds (about 2 s on hardware).
  The client also disconnects your panel itself when the session it is
  watching ends.
- The relay admits a panel only during an active session, and only from the
  address the member's client last used to reach the server. That address is
  refreshed on every poll, so a home address that changes mid-session is
  picked up within the watcher's polling interval. The radio's own password is
  still required behind the relay.
- Trust is a publicly issued certificate for the server's name, or a
  self-signed one pinned by fingerprint at setup; the hostname is always
  checked. A self-signed certificate that changes makes every call fail loudly
  until the user re-runs `k4cm config` — rotate deliberately and tell your
  users. A public certificate renews without anyone noticing.
- API keys are stored hashed (SHA-256); passwords and keys come from the
  platform entropy source via Python's `secrets`. There is no seed anywhere,
  deliberately.
- Repeated bad keys from one address are slowed exponentially and recorded.
- A phone never holds an API key. `k4cm phone` gets a one-time code (ten
  minutes, single use) that the phone exchanges for a token of its own, kept in
  an HttpOnly, Secure, SameSite=Strict cookie and stored hashed. A phone cannot
  make more codes or use admin functions, writes from it must carry the page's
  own header, and resetting a member's key or deleting the member signs their
  phones out. The page is served with a Content-Security-Policy allowing only its
  own script, and builds everything it shows as text.
- This secures the manager's own control plane. The Elecraft remote link between
  a K4/0 and a K4 carries whatever protection Elecraft's protocol provides.

## Development

```
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest
```

The suite runs against `tests/fake_k4.py`, a simulator implementing the CAT
commands used here (`RRP`, `RRC`, `RRT`, `RRN`, `CC`, `PING`, `PS0`) including a
real TCP link between two fakes, so everything is testable without hardware.

You can also drive the whole system by hand:

```
# two fake radios and a fake panel
python tests/fake_k4.py --cat-port 19200 --remote-port 19204 &
python tests/fake_k4.py --cat-port 19300 --remote-port 19304 &

export K4CM_SERVER_DIR=/tmp/k4cm-site
k4cm-server init --hostname 127.0.0.1 --admin W1AW
#  ... add a [[radios]] entry for 127.0.0.1:19200 (remote_port 19204,
#      public_host 127.0.0.1) to /tmp/k4cm-site/server.toml
k4cm-server run &

export K4CM_CLIENT_DIR=/tmp/k4cm-user
k4cm config          # pin the certificate, paste the API key
k4cm request k4a
```

`K4CM_SERVER_DIR` and `K4CM_CLIENT_DIR` override the platform data locations,
which is what makes side-by-side testing possible.

### Testing against real radios

`tests/hardware/` checks the simulator's assumptions against real hardware:
that a panel reads `CC-1` when connected, that a wrong password is refused (a
K4/0 does this silently, with no `RRT!`), whether `RRC0;` drops an attached
panel (it doesn't, which is why the server relays), and that an ended session's
password no longer connects. It is skipped unless you create
`tests/hardware/hardware.toml` (copy `hardware.example.toml`; the file is
gitignored) **and** set `K4CM_HARDWARE=1`. Tests that change the central
radio's password need `allow_changes = true` and restore its original settings
afterwards.

These tests disconnect your panel and dial the central radio, so they would cut
off anyone using it. Run them only as the last step before tagging a release,
with no session of your own open:

```
K4CM_HARDWARE=1 .venv/bin/python -m pytest tests/hardware -v -s
```

The run first requests the radio named in `[claim] radio` with your own `k4cm`
login, uses that session's password, and releases it at the end. If the radio
is in use, held or booked, or you already have a session, every test is skipped
with the reason: the tests run only when nobody would be interrupted.

Raw responses are saved to `tests/hardware/observations.json`.

## Protocol reference

Commands used, from the K4 Programmer's Reference (rev. D12) and the K4/0
Owner's Manual:

| Command | Sent to | Purpose |
|---|---|---|
| `RRP<password>;` | central K4 | Set the remote-access password |
| `RRC<n>;` | central K4 | Allow n remote connections (0 refuses new ones; attached clients stay) |
| `RRT<host>:<port>?<password>;` | local K4/K4-0 | Connect to a remote K4; success is silent, and failure may answer `RRT!;` or nothing at all |
| `RRN;` | local K4/K4-0 | Disconnect |
| `CC;` | either | Client count: n ≥ 1 clients attached (server), -1 connected as a client, 0 idle |
| `PING;` → `PONG;` | either | Reachability |
| `PS0;` | central K4 | Clean remote power-down |
