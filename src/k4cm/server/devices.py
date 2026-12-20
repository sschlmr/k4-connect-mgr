"""Phone sign-ins: how a member's iPhone or iPad acts for them on the phone page.

A member's API key never goes to a phone. Instead `k4cm phone`, run where the
key already is, asks for a one-time pairing code (`POST /devices/pair`, which
only a key can call). The phone posts the code to `/devices/claim` and gets a
device token of its own, in a cookie the page's scripts cannot read
(HttpOnly), sent only to this server (SameSite=Strict) and only over TLS
(Secure). Each device can be listed and revoked on its own, without touching
the key or the member's other devices.

A device is deliberately less than a key: it cannot make pairing codes (a
lost phone must not be able to mint more sign-ins) and cannot use admin
functions (`auth.require_key_user`). Resetting a member's key, or deleting
the member, signs out their devices too, since a leaked key could have been
used to pair one.

Cross-site request forgery: a cookie travels with requests other sites cause
the browser to make. SameSite=Strict already stops that in current browsers;
as a second lock, any request that changes something must carry PAGE_HEADER,
which a page on another site can only send after a CORS preflight that this
server never approves.

Codes are 8 characters from an alphabet without look-alikes (no 0/O, 1/I/L,
U), about 39 bits, valid for PAIR_TTL and once only; failed claims are
throttled and counted as probes like bad API keys, so guessing is hopeless.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta

COOKIE = "k4cm_device"
PAGE_HEADER = "X-K4CM-Page"

PAIR_TTL = timedelta(minutes=10)
IDLE_LIMIT = timedelta(days=90)
# last_seen_at is rewritten at most this often (or when the address changes),
# so a page polling every few seconds does not write to the database each time.
TOUCH_EVERY = timedelta(minutes=1)
# The cookie outlives IDLE_LIMIT; the server's own record decides validity.
COOKIE_MAX_AGE = 400 * 24 * 3600

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8
NAME_MAX = 40


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normalize_code(text: str) -> str:
    """What the member typed or the link carried, as stored: upper case, no
    spaces or dashes ('abcd-efgh' and 'ABCD EFGH' both work)."""
    return re.sub(r"[^0-9A-Za-z]", "", text or "").upper()


def display_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def clean_name(name: str | None) -> str:
    """A device's label as the member will see it in `k4cm phone --list`."""
    spaced = re.sub(r"\s+", " ", name or "")  # tabs and newlines become spaces first
    text = re.sub(r" +", " ", "".join(c for c in spaced if c.isprintable())).strip()
    return text[:NAME_MAX] or "phone"
