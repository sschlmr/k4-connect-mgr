"""Authentication: an API key presented as a bearer token, or a phone's
device cookie (devices.py).

Keys are generated from the platform entropy source and only ever stored
hashed. Repeated failures from one source address are slowed down and land in
the audit trail, and are counted in the probe record (probes.py).

`require_user` accepts either. `require_key_user` (and so `require_admin`)
accepts only a key: a phone sign-in cannot make pairing codes or use admin
functions.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..models import User, utcnow
from . import devices
from .probes import API
from .relay import normalize_addr

_bearer = HTTPBearer(auto_error=False)

THROTTLE_BASE_DELAY = 0.5
THROTTLE_MAX_DELAY = 8.0
THROTTLE_WINDOW_S = 900.0


def generate_api_key() -> str:
    """A fresh key from the OS entropy source (BCryptGenRandom on Windows)."""
    return secrets.token_urlsafe(32)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


class AuthThrottle:
    """Exponential slow-down for repeated bad keys from the same address."""

    def __init__(self) -> None:
        self._failures: dict[str, tuple[int, float]] = {}

    def record_failure(self, source: str) -> int:
        count, first_seen = self._failures.get(source, (0, time.monotonic()))
        if time.monotonic() - first_seen > THROTTLE_WINDOW_S:
            count, first_seen = 0, time.monotonic()
        count += 1
        self._failures[source] = (count, first_seen)
        return count

    def clear(self, source: str) -> None:
        self._failures.pop(source, None)

    def delay_for(self, source: str) -> float:
        count = self._failures.get(source, (0, 0.0))[0]
        if count <= 1:
            return 0.0
        return min(THROTTLE_BASE_DELAY * (2 ** (count - 2)), THROTTLE_MAX_DELAY)


def client_address(request: Request) -> str | None:
    return request.client.host if request.client else None


def source_address(request: Request) -> str:
    return normalize_addr(client_address(request)) or "unknown"


async def record_failure(request: Request, reason: str) -> None:
    """A refused credential (key, device cookie or pairing code): audit it,
    count it as a probe, and slow the source down if it keeps trying."""
    manager = request.app.state.manager
    source = source_address(request)
    count = manager.throttle.record_failure(source)
    manager.db.audit(source, "auth.failed", f"{reason} (attempt {count})")
    manager.db.record_probe(source, API, reason)
    manager.logger.warning("auth failed from %s: %s (attempt %d)", source, reason, count)
    await asyncio.sleep(manager.throttle.delay_for(source))


async def require_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> User:
    """Resolve the caller from their bearer API key or, failing that, from a
    phone's device cookie."""
    manager = request.app.state.manager
    source = source_address(request)
    request.state.device = None

    async def reject(reason: str, detail: str = "invalid or missing API key") -> HTTPException:
        await record_failure(request, reason)
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )

    if credentials is not None and credentials.credentials:
        user = manager.db.get_user_by_key_hash(hash_api_key(credentials.credentials))
        if user is None:
            raise await reject("unknown API key")
        if not user.enabled:
            raise await reject(f"disabled account {user.callsign}")
        manager.throttle.clear(source)
        return user

    token = request.cookies.get(devices.COOKIE)
    if not token:
        if request.headers.get(devices.PAGE_HEADER) == "1":
            # The phone page asking whether it is signed in: not an attack,
            # so neither audited, counted as a probe, nor slowed down.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not signed in")
        raise await reject("no bearer credentials")
    return await _user_from_device(request, token, source, reject)


async def _user_from_device(request: Request, token: str, source: str, reject) -> User:
    manager = request.app.state.manager
    db = manager.db
    signed_out = "not signed in: sign this device in again with 'k4cm phone'"
    device = db.device_by_token_hash(devices.hash_secret(token))
    if device is None:
        raise await reject("unknown device sign-in", signed_out)
    now = utcnow()
    if now - device.last_seen_at > devices.IDLE_LIMIT:
        if db.revoke_device(device.id, "expired"):
            db.audit("system", "device.expired", f"{device.callsign}: #{device.id} {device.name}, unused since "
                     f"{device.last_seen_at:%Y-%m-%d}")
        raise await reject(f"expired device sign-in #{device.id}", signed_out)
    user = db.get_user(device.callsign)
    if user is None or not user.enabled:
        raise await reject(f"device #{device.id} of an absent or disabled account {device.callsign}", signed_out)
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(devices.PAGE_HEADER) != "1":
        # Not counted as a failed sign-in: the cookie was good, the request
        # just did not come from our page.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="request refused: not from the k4cm page")
    addr = normalize_addr(client_address(request))
    if now - device.last_seen_at >= devices.TOUCH_EVERY or (addr and addr != device.last_addr):
        db.touch_device(device.id, addr, now)
    manager.throttle.clear(source)
    request.state.device = device
    return user


async def require_key_user(request: Request, user: User = Depends(require_user)) -> User:
    """Only an API key will do: for making pairing codes and admin functions."""
    if getattr(request.state, "device", None) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="this needs your API key: use k4cm on your computer",
        )
    return user


async def require_admin(user: User = Depends(require_key_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin privileges required")
    return user
