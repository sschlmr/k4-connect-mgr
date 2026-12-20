"""HTTPS calls to the central server, authenticated with the user's API key.

Trust is the public CA set plus the certificate pinned by `k4cm config`, if
any (see `config.trust_context`).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx

from .config import ClientConfig, check_transport, trust_context


class ApiError(Exception):
    """A request was refused by the server, or the server could not be reached."""

    def __init__(self, message: str, status_code: int | None = None, payload: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.payload = payload or {}


class ServerApi:
    def __init__(self, config: ClientConfig, timeout: float = 15.0):
        self.config = config
        self.timeout = timeout
        check_transport(config.server_url)

    # -- plumbing ----------------------------------------------------------

    def _verify(self):
        parsed = urlparse(self.config.server_url)
        if parsed.scheme != "https":
            return False  # localhost development only; check_transport enforced this
        return trust_context(self.config)

    def _request(self, method: str, path: str, **kwargs) -> Any:
        headers = {"Authorization": f"Bearer {self.config.api_key}"}
        try:
            with httpx.Client(
                base_url=self.config.server_url.rstrip("/"),
                verify=self._verify(),
                timeout=self.timeout,
            ) as client:
                response = client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as e:
            # httpx wraps certificate failures inside ConnectError, so check the
            # cause chain before falling back to a plain connectivity message.
            if _is_certificate_error(e):
                if self.config.cert_path.exists():
                    message = (
                        "the server's certificate does not match the one pinned on this machine "
                        "and is not publicly issued for this server. If the administrator changed "
                        "it, re-run 'k4cm config'; otherwise stop and investigate."
                    )
                else:
                    message = (
                        "the server's certificate is not publicly issued for this server and none "
                        "is pinned on this machine. Run 'k4cm config' to fetch it and confirm its "
                        "fingerprint with your administrator."
                    )
                raise ApiError(f"{message} ({e})") from e
            if isinstance(e, httpx.ConnectError):
                raise ApiError(f"cannot reach the server at {self.config.server_url}: {e}") from e
            raise ApiError(f"request to the server failed: {e}") from e

        if response.status_code >= 400:
            payload = {}
            try:
                payload = response.json()
            except ValueError:
                pass
            detail = payload.get("detail") or response.text.strip() or f"HTTP {response.status_code}"
            if isinstance(detail, list):  # FastAPI validation errors
                detail = "; ".join(str(d.get("msg", d)) for d in detail)
            raise ApiError(str(detail), response.status_code, payload)

        if not response.content:
            return None
        return response.json()

    # -- member calls ------------------------------------------------------

    def health(self) -> dict:
        return self._request("GET", "/health")

    def request_assignment(self, radio: str, duration_minutes: int | None = None) -> dict:
        return self._request(
            "POST",
            "/assignments",
            json={"radio": radio, "duration_minutes": duration_minutes, "tz": self.config.local_timezone},
        )

    def session_state(self) -> dict:
        return self._request("GET", "/assignments/current")

    def link_state(self) -> dict:
        return self._request("GET", "/assignments/current/link")

    def ack(self) -> dict:
        return self._request("POST", "/assignments/current/ack")

    def extend(self) -> dict:
        return self._request("POST", "/assignments/current/extend")

    def release(self) -> dict:
        return self._request("DELETE", "/assignments/current")

    def me(self) -> dict:
        return self._request("GET", "/me")

    def status(self) -> dict:
        return self._request("GET", "/status")

    def join_queue(self, radio: str) -> dict:
        return self._request("POST", "/queue", json={"radio": radio, "tz": self.config.local_timezone})

    def leave_queue(self) -> dict:
        return self._request("DELETE", "/queue")

    def accept_offer(self) -> dict:
        return self._request("POST", "/queue/accept")

    def decline_offer(self) -> dict:
        return self._request("POST", "/queue/decline")

    # -- bookings ----------------------------------------------------------

    def bookings(
        self,
        start: str | None = None,
        end: str | None = None,
        radio: str | None = None,
        owner: str | None = None,
    ) -> dict:
        params = {k: v for k, v in (("start", start), ("end", end), ("radio", radio), ("owner", owner)) if v}
        return self._request("GET", "/bookings", params=params)

    def booking_series(self, radio: str | None = None, owner: str | None = None) -> list:
        params = {k: v for k, v in (("radio", radio), ("owner", owner)) if v}
        return self._request("GET", "/bookings/series", params=params)

    def create_booking(self, body: dict, dry_run: bool = False) -> dict:
        body = {"tz": self.config.local_timezone, **body}
        return self._request("POST", "/bookings", json=body, params={"dry_run": str(dry_run).lower()})

    def get_booking(self, booking_id: int) -> dict:
        return self._request("GET", f"/bookings/{booking_id}")

    def edit_booking(self, booking_id: int, body: dict, dry_run: bool = False) -> dict:
        return self._request(
            "PATCH", f"/bookings/{booking_id}", json=body, params={"dry_run": str(dry_run).lower()}
        )

    def delete_booking(self, booking_id: int, scope: str = "all", date: str | None = None) -> dict:
        params = {"scope": scope, **({"date": date} if date else {})}
        return self._request("DELETE", f"/bookings/{booking_id}", params=params)

    def pair_device(self) -> dict:
        return self._request("POST", "/devices/pair")

    def devices(self) -> list:
        return self._request("GET", "/devices")["devices"]

    def revoke_device(self, device_id: int) -> dict:
        return self._request("DELETE", f"/devices/{device_id}")

    def notices(self) -> list:
        return self._request("GET", "/notices")["notices"]

    # -- admin calls -------------------------------------------------------

    def list_users(self) -> list:
        return self._request("GET", "/users")

    def create_user(self, callsign: str, is_admin: bool = False) -> dict:
        return self._request("POST", "/users", json={"callsign": callsign, "is_admin": is_admin})

    def delete_user(self, callsign: str) -> dict:
        return self._request("DELETE", f"/users/{callsign}")

    def reset_user_key(self, callsign: str) -> dict:
        return self._request("POST", f"/users/{callsign}/reset-key")

    def list_radios(self) -> list:
        return self._request("GET", "/radios")

    def reload_radios(self) -> dict:
        return self._request("POST", "/radios/reload")

    def radio_power(self, radio_id: str, action: str) -> dict:
        return self._request("POST", f"/radios/{radio_id}/power", json={"action": action})

    def list_assignments(self, limit: int = 100) -> list:
        return self._request("GET", "/assignments", params={"limit": limit})

    def force_release(self, assignment_id: int) -> dict:
        return self._request("DELETE", f"/assignments/{assignment_id}")

    def usage(
        self,
        start: str | None = None,
        end: str | None = None,
        callsign: str | None = None,
        device: str | None = None,
        kind: str | None = None,
    ) -> dict:
        wanted = {"start": start, "end": end, "callsign": callsign, "device": device, "kind": kind}
        params = {k: v for k, v in wanted.items() if v}
        return self._request("GET", "/usage", params=params)

    def probes(self, start: str | None = None, end: str | None = None, source: str | None = None) -> dict:
        wanted = {"start": start, "end": end, "source": source}
        return self._request("GET", "/probes", params={k: v for k, v in wanted.items() if v})

    def audit(self, hours: float | None = None, actor: str | None = None, limit: int = 200) -> list:
        params: dict[str, Any] = {"limit": limit}
        if hours:
            params["hours"] = hours
        if actor:
            params["actor"] = actor
        return self._request("GET", "/audit", params=params)


def _is_certificate_error(exc: BaseException) -> bool:
    """True when an ssl.SSLError appears anywhere in the exception chain."""
    import ssl

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False
