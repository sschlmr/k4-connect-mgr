"""The phone page at /m/: get a radio from an iPhone or iPad, for use with QK4.

It is a second front end to the same API the CLI uses, signed in with a
device cookie (devices.py), so every rule stays in the manager. Kept as
strings, like the client's calendar page, so the installers need no data
files.

The page builds its DOM with textContent only, never innerHTML with data
from the server, and is served with a Content-Security-Policy that allows
only this origin's own script and styles: callsigns, booking reasons and
notice texts can never become markup or script.

Notices are read with `peek` and remembered as seen in localStorage, so the
CLI watcher still receives each one (see manager.session_state). The expiry
warning is answered by the member, as in the CLI: the page does not
acknowledge on its own, since acknowledging gives up the grace period.

The Home Screen icon is drawn here as a PNG (a blocky "K4"), so there is no
binary file to ship either.
"""

from __future__ import annotations

import struct
import zlib
from functools import lru_cache

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)

PAGE_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
# Script and styles: revalidated each time, so an upgraded server's page is
# picked up at once by a phone that has it on the Home Screen.
ASSET_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
}

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="K4 Radios">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#14213d">
<title>K4 Radios</title>
<link rel="manifest" href="/m/manifest.webmanifest">
<link rel="apple-touch-icon" href="/m/icon-180.png">
<link rel="stylesheet" href="/m/app.css">
<script src="/m/app.js" defer></script>
</head>
<body>
<header>
  <h1>K4 Radios</h1>
  <span id="who"></span>
</header>
<main>
  <div id="toast" hidden></div>
  <section id="signin" hidden>
    <h2>Sign in this device</h2>
    <p>On your computer, run <code>k4cm phone</code> and scan the QR code it shows,
       or type its eight-character code here.</p>
    <label>Code <input id="code" autocomplete="one-time-code" autocapitalize="characters"
       spellcheck="false" placeholder="ABCD-EFGH" maxlength="11"></label>
    <label>Call this device <input id="devname" maxlength="40" placeholder="iPad"></label>
    <button id="signin-go" class="primary">Sign in</button>
  </section>
  <section id="app" hidden>
    <div id="notices"></div>
    <div id="mine"></div>
    <h2>Radios</h2>
    <div id="radios"></div>
    <h2>Coming up</h2>
    <div id="bookings"></div>
    <p class="foot"><button id="signout" class="link">Sign this device out</button></p>
  </section>
</main>
</body>
</html>
"""

CSS = """
:root {
  --bg: #f4f5f7; --card: #fff; --text: #14213d; --muted: #5c677d; --line: #d9dde3;
  --accent: #1d4ed8; --ok: #15803d; --warn: #b45309; --bad: #b91c1c;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #0b1120; --card: #162032; --text: #e5e9f0; --muted: #94a3b8; --line: #283548;
          --accent: #60a5fa; --ok: #4ade80; --warn: #fbbf24; --bad: #f87171; }
}
* { box-sizing: border-box; }
body { margin: 0; font: 17px/1.4 -apple-system, system-ui, sans-serif; background: var(--bg); color: var(--text);
       padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); }
header { display: flex; justify-content: space-between; align-items: baseline; padding: 12px 16px 4px;
         max-width: 640px; margin: 0 auto; }
h1 { font-size: 22px; margin: 0; }
h2 { font-size: 15px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); margin: 22px 4px 8px; }
#who { color: var(--muted); font-weight: 600; }
main { padding: 0 12px 32px; max-width: 640px; margin: 0 auto; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 14px; margin: 10px 0; }
.card.mine { border: 2px solid var(--accent); }
.card.alert { border: 2px solid var(--warn); }
.title { font-weight: 700; font-size: 18px; }
.sub { color: var(--muted); font-size: 15px; }
.state { font-weight: 600; margin-top: 4px; }
.free { color: var(--ok); } .busy { color: var(--warn); } .down { color: var(--bad); }
.row { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; align-items: center; }
button { font: inherit; font-weight: 600; border-radius: 10px; border: 1px solid var(--line); padding: 10px 16px;
         background: var(--card); color: var(--text); min-height: 44px; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.danger { color: var(--bad); }
button.link { border: none; background: none; color: var(--accent); padding: 8px 0; }
button:disabled { opacity: .5; }
select, input { font: inherit; padding: 9px 10px; border-radius: 10px; border: 1px solid var(--line);
                background: var(--card); color: var(--text); min-height: 44px; }
label { display: block; margin: 12px 0; font-weight: 600; }
label input { display: block; width: 100%; margin-top: 6px; font-weight: 400; }
#code { font-family: ui-monospace, Menlo, monospace; letter-spacing: .12em; text-transform: uppercase; }
.countdown { font-size: 28px; font-weight: 700; font-variant-numeric: tabular-nums; }
.kv { display: grid; grid-template-columns: auto 1fr auto; gap: 8px 10px; align-items: center; margin-top: 10px; }
.kv .k { color: var(--muted); }
.kv .v { font-family: ui-monospace, Menlo, monospace; word-break: break-all; }
.kv button { padding: 6px 12px; min-height: 36px; }
.hint { color: var(--muted); font-size: 14px; margin-top: 8px; }
.notice { background: var(--card); border-left: 4px solid var(--accent); border-radius: 8px; padding: 10px 12px;
          margin: 10px 0; display: flex; gap: 10px; align-items: flex-start; }
.notice span { flex: 1; }
.notice button { padding: 4px 10px; min-height: 32px; }
#toast { position: sticky; top: 8px; z-index: 5; background: var(--bad); color: #fff; border-radius: 10px;
         padding: 10px 14px; margin: 8px 0; }
#toast.info { background: var(--ok); }
.booking { display: flex; justify-content: space-between; gap: 10px; padding: 8px 0; border-bottom: 1px solid var(--line); }
.booking:last-child { border-bottom: none; }
.empty { color: var(--muted); }
.foot { text-align: center; margin-top: 28px; }
code { font-family: ui-monospace, Menlo, monospace; }
"""

JS = r"""
"use strict";

const HEADERS = { "X-K4CM-Page": "1", "Content-Type": "application/json" };
const POLL_MS = 10000;        // normally
const WAITING_POLL_MS = 4000; // while a session waits for QK4 to connect
const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const SEEN_KEY = "k4cm-seen-notices";
const $ = (id) => document.getElementById(id);

let state = null;        // GET /assignments/current?peek=true
let radios = [];         // GET /status
let link = null;         // GET /assignments/current/link, while a session waits for QK4
let linkCheckedAt = 0;
let pollTimer = null;
let busy = false;

class SignedOut extends Error {}

async function api(method, path, body) {
  const response = await fetch(path, {
    method, headers: HEADERS, credentials: "same-origin", cache: "no-store",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await response.json(); } catch (e) { data = null; }
  if (response.status === 401) { showSignIn(); throw new SignedOut(); }
  if (!response.ok) {
    let detail = data && data.detail;
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg || String(d)).join("; ");
    throw new Error(detail || ("HTTP " + response.status));
  }
  return data;
}

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else if (value !== false && value != null) node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function toast(message, info) {
  const box = $("toast");
  box.textContent = message;
  box.className = info ? "info" : "";
  box.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, info ? 3000 : 7000);
}

function clock(iso) {
  const d = new Date(iso);
  const today = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === today.toDateString()) return time;
  return d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" }) + " " + time;
}

function left(seconds) {
  if (seconds <= 0) return "0:00";
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = Math.floor(seconds % 60);
  const mm = String(m).padStart(h ? 2 : 1, "0"), ss = String(s).padStart(2, "0");
  return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function secondsUntil(iso) { return (new Date(iso).getTime() - Date.now()) / 1000; }

// -- signing in -------------------------------------------------------------

function guessDeviceName() {
  const ua = navigator.userAgent;
  if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return "iPad";
  if (/iPhone/.test(ua)) return "iPhone";
  if (/Android/.test(ua)) return "Android";
  return "browser";
}

function showSignIn(code) {
  stopPolling();
  $("app").hidden = true;
  $("signin").hidden = false;
  $("who").textContent = "";
  if (code) $("code").value = code;
  if (!$("devname").value) $("devname").value = guessDeviceName();
}

async function signIn(code) {
  const name = $("devname").value.trim() || guessDeviceName();
  $("signin-go").disabled = true;
  try {
    await api("POST", "/devices/claim", { code, name });
    toast("Signed in.", true);
    await start();
  } catch (e) {
    if (!(e instanceof SignedOut)) toast(e.message);
  } finally {
    $("signin-go").disabled = false;
  }
}

// -- loading and polling ----------------------------------------------------

async function start() {
  const me = await api("GET", "/me");
  $("who").textContent = me.callsign;
  $("signin").hidden = true;
  $("app").hidden = false;
  await refresh();
  startPolling();
}

async function refresh() {
  const [current, status] = await Promise.all([
    api("GET", "/assignments/current?peek=true"),
    api("GET", "/status"),
  ]);
  state = current;
  radios = status.radios;
  await checkLink();
  render();
  loadBookings();
}

async function checkLink() {
  const a = state && state.assignment;
  if (!a) { link = null; return; }
  // While waiting for QK4, ask often; once attached, now and then.
  const every = link && link.attached ? 60000 : 3000;
  if (Date.now() - linkCheckedAt < every) return;
  linkCheckedAt = Date.now();
  try { link = await api("GET", "/assignments/current/link"); }
  catch (e) { if (e instanceof SignedOut) throw e; link = { error: e.message }; }
}

function waitingForQK4() {
  return Boolean(state && state.assignment && !(link && link.attached));
}

function startPolling() {
  stopPolling();
  const tick = async () => {
    if (document.visibilityState === "visible" && !busy) {
      try { await refresh(); } catch (e) { report(e); if (e instanceof SignedOut) return; }
    }
    pollTimer = setTimeout(tick, waitingForQK4() ? WAITING_POLL_MS : POLL_MS);
  };
  pollTimer = setTimeout(tick, waitingForQK4() ? WAITING_POLL_MS : POLL_MS);
}

function stopPolling() { if (pollTimer) clearTimeout(pollTimer); pollTimer = null; }

function report(e) { if (!(e instanceof SignedOut)) toast(e.message); }

async function act(work, done) {
  if (busy) return;
  busy = true;
  try {
    await work();
    if (done) toast(done, true);
    linkCheckedAt = 0;
    await refresh();
  } catch (e) { report(e); }
  finally { busy = false; }
}

// -- rendering --------------------------------------------------------------

function render() {
  renderNotices();
  renderMine();
  renderRadios();
}

function seenNotices() {
  try { return new Set(JSON.parse(localStorage.getItem(SEEN_KEY) || "[]")); } catch (e) { return new Set(); }
}

function renderNotices() {
  const seen = seenNotices();
  const box = $("notices");
  box.replaceChildren();
  for (const n of (state.notices || [])) {
    if (seen.has(n.id)) continue;
    box.append(el("div", { class: "notice" },
      el("span", {}, n.message),
      el("button", { onclick: () => {
        seen.add(n.id);
        localStorage.setItem(SEEN_KEY, JSON.stringify([...seen].slice(-200)));
        renderNotices();
      } }, "OK")));
  }
}

function copyButton(value, label) {
  return el("button", { onclick: async () => {
    try { await navigator.clipboard.writeText(String(value)); toast(label + " copied.", true); }
    catch (e) { toast("Could not copy: select it and copy by hand."); }
  } }, "Copy");
}

function renderMine() {
  const box = $("mine");
  box.replaceChildren();
  const { assignment: a, offer, queued } = state;
  if (a) box.append(sessionCard(a));
  if (offer) {
    box.append(el("div", { class: "card alert" },
      el("div", { class: "title" }, `${offer.radio.name} is yours to take`),
      el("div", { class: "sub", "data-until": offer.hold_until }, "Held for you for " + left(secondsUntil(offer.hold_until))),
      el("div", { class: "row" },
        el("button", { class: "primary", onclick: () => act(() => api("POST", "/queue/accept"), "It's yours.") }, "Take it"),
        el("button", { onclick: () => act(() => api("POST", "/queue/decline"), "Passed on.") }, "Pass"))));
  }
  if (queued) {
    box.append(el("div", { class: "card" },
      el("div", { class: "title" }, `Waiting for ${queued.radio.name}`),
      el("div", { class: "sub" }, `You are number ${queued.position} in the queue. This page will offer you the radio; keep it open.`),
      el("div", { class: "row" },
        el("button", { class: "danger", onclick: () => act(() => api("DELETE", "/queue"), "Left the queue.") }, "Leave the queue"))));
  }
}

function sessionCard(a) {
  const radio = a.radio;
  const card = el("div", { class: "card mine" },
    el("div", { class: "title" }, `${radio.name} is yours`),
    el("div", { class: "sub" }, `Until ${clock(a.expires_at)}`),
    el("div", { class: "countdown", "data-until": a.expires_at }, left(secondsUntil(a.expires_at))));

  if (a.expiring && !a.acked) {
    card.classList.add("alert");
    card.append(el("div", { class: "state busy" },
      `Ending soon. Extend, release, or confirm you'll stop at ${clock(a.expires_at)}. ` +
      `Unanswered, it ends ${a.ack_grace_minutes} min after that.`));
    card.append(el("div", { class: "row" },
      el("button", { onclick: () => act(() => api("POST", "/assignments/current/ack"), "Noted.") }, "I'll stop then")));
  }

  card.append(el("div", { class: "kv" },
    el("span", { class: "k" }, "Host"), el("span", { class: "v" }, radio.connect_host), copyButton(radio.connect_host, "Host"),
    el("span", { class: "k" }, "Port"), el("span", { class: "v" }, radio.connect_port), copyButton(radio.connect_port, "Port"),
    el("span", { class: "k" }, "Password"), el("span", { class: "v" }, a.password), copyButton(a.password, "Password")));
  card.append(el("div", { class: "hint" },
    "In QK4: paste the password as the PSK of your saved entry for this radio " +
    "(Use TLS on, identity empty) and connect. Keep QK4 in the foreground while you operate."));

  card.append(linkLine(a));

  const row = el("div", { class: "row" });
  if (a.can_extend) {
    row.append(el("button", { onclick: () => act(() => api("POST", "/assignments/current/extend"), "Extended.") },
      `Extend ${a.extension_minutes} min`));
  }
  row.append(el("button", { class: "danger", onclick: () => {
    if (confirm(`Release ${radio.name}? QK4 will be disconnected.`)) {
      act(() => api("DELETE", "/assignments/current"), "Released.");
    }
  } }, "Release"));
  card.append(row);
  return card;
}

function linkLine(a) {
  if (!link) return el("div", { class: "state" }, "Checking the radio…");
  if (link.error) return el("div", { class: "state down" }, link.error);
  if (link.attached) return el("div", { class: "state free" }, "QK4 is connected.");
  const deadline = new Date(new Date(a.started_at).getTime() + a.connect_within_minutes * 60000).toISOString();
  return el("div", { class: "state busy", "data-until": deadline, "data-connect": "1" }, connectText(deadline));
}

function radioState(r) {
  if (!r.enabled) return ["Out of service", "down"];
  if (r.booking && r.booking.kind === "maintenance") return ["Maintenance" + (r.booking.reason ? ": " + r.booking.reason : ""), "down"];
  if (r.reachable === false) return ["Not answering", "down"];
  if (r.in_use) return [`In use by ${r.user === state.callsign ? "you" : r.user} until ${clock(r.expires_at)}`, "busy"];
  if (r.held_for) return [r.held_for === state.callsign ? "Offered to you" : `Offered to ${r.held_for}`, "busy"];
  return ["Free", "free"];
}

function renderRadios() {
  const box = $("radios");
  box.replaceChildren();
  const mineBusy = state.assignment || state.offer || state.queued;
  for (const r of radios) {
    const [text, cls] = radioState(r);
    const card = el("div", { class: "card" },
      el("div", { class: "title" }, r.name),
      r.description ? el("div", { class: "sub" }, r.description) : null,
      el("div", { class: "state " + cls }, text));
    if (r.queue_depth) card.append(el("div", { class: "sub" }, `${r.queue_depth} waiting`));
    if (r.next_booking) {
      const b = r.next_booking;
      card.append(el("div", { class: "sub" }, `Next: ${b.label} from ${clock(b.start)}`));
    }
    if (!mineBusy && r.enabled && cls !== "down") {
      const row = el("div", { class: "row" });
      if (cls === "free") {
        const length = el("select", { "aria-label": "How long" },
          el("option", { value: "" }, "As long as allowed"),
          el("option", { value: "30" }, "30 min"),
          el("option", { value: "60" }, "1 hour"),
          el("option", { value: "120" }, "2 hours"));
        row.append(el("button", { class: "primary", onclick: () => {
          const body = { radio: r.id, tz: TZ };
          if (length.value) body.duration_minutes = Number(length.value);
          act(() => api("POST", "/assignments", body), `${r.name} is yours.`);
        } }, "Request"), length);
      } else {
        row.append(el("button", { onclick: () => act(() => api("POST", "/queue", { radio: r.id, tz: TZ }), "You're in the queue.") },
          "Join the queue"));
      }
      card.append(row);
    }
    box.append(card);
  }
}

async function loadBookings() {
  const now = new Date();
  const end = new Date(now.getTime() + 3 * 86400000);
  try {
    const data = await api("GET", `/bookings?start=${encodeURIComponent(now.toISOString())}&end=${encodeURIComponent(end.toISOString())}`);
    const box = $("bookings");
    box.replaceChildren();
    const list = data.occurrences || [];
    if (!list.length) { box.append(el("div", { class: "card empty" }, "Nothing booked in the next three days.")); return; }
    const card = el("div", { class: "card" });
    for (const o of list) {
      card.append(el("div", { class: "booking" },
        el("span", {}, `${clock(o.start)}–${new Date(o.end).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`),
        el("span", {}, `${o.radio.name}: ${o.label}`)));
    }
    box.append(card);
  } catch (e) { report(e); }
}

function connectText(deadline) {
  const seconds = secondsUntil(deadline);
  if (seconds <= 0) return "Not connected yet. Connect QK4 now: the radio can be taken back at any moment.";
  return "Not connected yet. Connect QK4 within " + left(seconds) + ", or the radio is taken back.";
}

// Countdowns tick every second between polls.
setInterval(() => {
  for (const node of document.querySelectorAll("[data-until]")) {
    const remaining = left(secondsUntil(node.dataset.until));
    if (node.dataset.connect) {
      node.textContent = connectText(node.dataset.until);
    } else if (node.classList.contains("countdown")) {
      node.textContent = remaining;
    } else {
      node.textContent = "Held for you for " + remaining;
    }
  }
}, 1000);

// -- start ------------------------------------------------------------------

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !$("app").hidden) refresh().catch(report);
});

window.addEventListener("DOMContentLoaded", () => {
  $("signin-go").addEventListener("click", () => signIn($("code").value));
  $("code").addEventListener("keydown", (e) => { if (e.key === "Enter") signIn($("code").value); });
  $("signout").addEventListener("click", async () => {
    if (!confirm("Sign this device out? You will need 'k4cm phone' to sign it in again.")) return;
    try { await api("DELETE", "/devices/current"); } catch (e) { if (!(e instanceof SignedOut)) report(e); }
    showSignIn();
  });

  // A pairing link carries the code in the fragment, which never reaches a
  // server; take it out of the address bar at once.
  const match = location.hash.match(/pair=([0-9A-Za-z-]+)/);
  if (match) {
    history.replaceState(null, "", location.pathname);
    showSignIn(match[1]);
    signIn(match[1]);
    return;
  }
  start().catch(report);
});
"""

MANIFEST = {
    "name": "K4 Connect Manager",
    "short_name": "K4 Radios",
    "start_url": "/m/",
    "scope": "/m/",
    "display": "standalone",
    "background_color": "#14213d",
    "theme_color": "#14213d",
    "icons": [
        {"src": "/m/icon-180.png", "sizes": "180x180", "type": "image/png"},
        {"src": "/m/icon-512.png", "sizes": "512x512", "type": "image/png"},
    ],
}

# 5x7 glyphs for the icon.
_GLYPHS = {
    "K": ["X...X", "X..X.", "X.X..", "XX...", "X.X..", "X..X.", "X...X"],
    "4": ["...X.", "..XX.", ".X.X.", "X..X.", "XXXXX", "...X.", "...X."],
}
_ICON_BG = (0x14, 0x21, 0x3D)
_ICON_FG = (0xFF, 0xFF, 0xFF)


@lru_cache(maxsize=4)
def icon_png(size: int) -> bytes:
    """A square PNG of a blocky white "K4" on the page's dark blue."""
    text = "K4"
    cols = len(text) * 5 + (len(text) - 1)
    cell = max(1, int(size * 0.66) // cols)
    width, height = cols * cell, 7 * cell
    x0, y0 = (size - width) // 2, (size - height) // 2

    lit = set()
    for i, ch in enumerate(text):
        for row, line in enumerate(_GLYPHS[ch]):
            for col, mark in enumerate(line):
                if mark == "X":
                    lit.add((row, i * 6 + col))

    raw = bytearray()
    for y in range(size):
        raw.append(0)  # filter: none
        gy = (y - y0) // cell if y0 <= y < y0 + height else None
        for x in range(size):
            gx = (x - x0) // cell if x0 <= x < x0 + width else None
            raw.extend(_ICON_FG if gy is not None and gx is not None and (gy, gx) in lit else _ICON_BG)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8-bit RGB
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
