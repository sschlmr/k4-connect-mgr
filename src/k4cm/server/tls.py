"""The server's TLS certificate: self-signed generation, and live reloading.

`k4cm-server init` mints a long-lived self-signed certificate covering the
public hostname (mh01.net by default) plus any extra names or IPs; clients pin
it by fingerprint. A site may instead point `tls_cert`/`tls_key` at a publicly
issued certificate (Let's Encrypt via win-acme or acme.sh), which clients
accept without pinning.

Public certificates last 90 days and are renewed by a tool outside k4cm, so
`CertificateReloader` notices new files and serves them without a restart: a
restart would cut every relayed radio link. It never changes the context
uvicorn listens with (OpenSSL keeps one certificate per key type in a context,
so loading an ECDSA certificate over an RSA one would leave the old one in
service); it builds a fresh context and hands each new handshake to it through
the listening context's SNI callback, which OpenSSL runs for every ClientHello,
with or without a server name. A file caught half-written fails to load and is
retried at the next check, while the old certificate stays in service.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import ipaddress
import logging
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

DEFAULT_VALID_DAYS = 3650


def _san_entry(name: str):
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        return x509.DNSName(name)


def generate_self_signed(
    cert_path: Path,
    key_path: Path,
    hostnames: list[str],
    valid_days: int = DEFAULT_VALID_DAYS,
) -> str:
    """Write a self-signed cert/key pair and return the cert's SHA-256 fingerprint."""
    if not hostnames:
        raise ValueError("at least one hostname or IP is required for the certificate")

    cert_path, key_path = Path(cert_path), Path(key_path)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0]),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "K4 Connect Manager"),
        ]
    )
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=valid_days))
        .add_extension(x509.SubjectAlternativeName([_san_entry(h) for h in hostnames]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    try:
        key_path.chmod(0o600)
    except OSError:
        pass  # Windows ACLs govern instead

    return fingerprint(cert_path)


def fingerprint(cert_path: Path) -> str:
    """SHA-256 fingerprint of a PEM certificate, colon-separated uppercase hex."""
    pem = Path(cert_path).read_bytes()
    cert = x509.load_pem_x509_certificate(pem)
    digest = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


# -- inspecting a certificate ------------------------------------------------


def _load(cert_path: Path) -> x509.Certificate:
    # A chain file starts with the server's own certificate.
    return x509.load_pem_x509_certificate(Path(cert_path).read_bytes())


def expires_at(cert_path: Path) -> dt.datetime:
    return _load(cert_path).not_valid_after_utc


def is_self_signed(cert_path: Path) -> bool:
    cert = _load(cert_path)
    return cert.issuer == cert.subject


def describe(cert_path: Path) -> str:
    """One line for the log: who issued it, for which names, until when."""
    cert = _load(cert_path)
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        subject = ", ".join(str(getattr(n, "value", n)) for n in names)
    except x509.ExtensionNotFound:
        subject = cert.subject.rfc4514_string()
    issuer = "self-signed" if cert.issuer == cert.subject else f"issued by {cert.issuer.rfc4514_string()}"
    return f"{subject}, {issuer}, valid until {cert.not_valid_after_utc:%Y-%m-%d %H:%M} UTC"


# -- reloading a renewed certificate -----------------------------------------

ContextFactory = Callable[[Path, Path], ssl.SSLContext]


def plain_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


class CertificateReloader:
    """Serve renewed certificate files without restarting the server.

    `listening` is the context the server was started with (already holding
    the current files). `check()` is a plain method so tests can call it.
    """

    def __init__(
        self,
        listening: ssl.SSLContext,
        cert_path: Path,
        key_path: Path,
        factory: ContextFactory = plain_context,
        db: Any = None,
        logger: logging.Logger | None = None,
        interval_seconds: float = 300.0,
        warn_days: int = 14,
    ):
        self.cert_path, self.key_path = Path(cert_path), Path(key_path)
        self.factory = factory
        self.db = db
        self.logger = logger or logging.getLogger("k4cm.server")
        self.interval_seconds = interval_seconds
        self.warn_days = warn_days
        self.current = listening
        self._stamp = self._file_stamp()
        self._expiry = self._expiry_or_none()
        self._failed_stamp: tuple | None = None
        self._warned_on: dt.date | None = None
        self._task: asyncio.Task | None = None
        listening.sni_callback = self._route

    def _route(self, ssl_object, server_name, listening) -> None:
        if self.current is not listening:
            ssl_object.context = self.current

    def _file_stamp(self) -> tuple | None:
        try:
            return tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in (self.cert_path, self.key_path))
        except OSError:
            return None

    def _expiry_or_none(self) -> dt.datetime | None:
        try:
            return expires_at(self.cert_path)
        except (OSError, ValueError):
            return None

    def check(self, now: dt.datetime | None = None) -> bool:
        """Load the files if they changed since the last load; warn when the
        served certificate is near its end. True if a new one went into service."""
        reloaded = False
        stamp = self._file_stamp()
        if stamp is not None and stamp != self._stamp and stamp != self._failed_stamp:
            try:
                fresh = self.factory(self.cert_path, self.key_path)
                expiry = expires_at(self.cert_path)
            except (OSError, ValueError, ssl.SSLError) as e:
                # Possibly caught mid-write: keep serving the old one, try again
                # next time, but say so only once per version of the files.
                self._failed_stamp = stamp
                self.logger.warning("TLS certificate not reloaded, still serving the old one: %s", e)
                self._audit("tls.reload_failed", str(e))
            else:
                self.current = fresh
                self._stamp = stamp
                self._failed_stamp = None
                self._expiry = expiry
                self._warned_on = None
                summary = describe(self.cert_path)
                self.logger.info("TLS certificate reloaded: %s", summary)
                self._audit("tls.reloaded", summary)
                reloaded = True
        self._warn_if_expiring(now or dt.datetime.now(dt.UTC))
        return reloaded

    def _warn_if_expiring(self, now: dt.datetime) -> None:
        expiry = self._expiry
        if expiry is None or self._warned_on == now.date():
            return
        left = expiry - now
        if left > dt.timedelta(days=self.warn_days):
            return
        self._warned_on = now.date()
        if left <= dt.timedelta(0):
            self.logger.error(
                "TLS certificate expired %s UTC: members cannot connect. Check the renewal task.",
                f"{expiry:%Y-%m-%d %H:%M}",
            )
        else:
            self.logger.warning(
                "TLS certificate expires in %d day(s) (%s UTC) and has not been renewed. "
                "Check the renewal task (win-acme or acme.sh) and its DNS token.",
                left.days, f"{expiry:%Y-%m-%d %H:%M}",
            )

    def _audit(self, action: str, detail: str) -> None:
        if self.db is None:
            return
        try:
            self.db.audit("system", action, detail)
        except Exception:
            self.logger.exception("could not audit %s", action)

    # -- background loop ---------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_forever(), name="k4cm-tls-reload")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_forever(self) -> None:
        self.check()
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                self.check()
            except Exception:
                self.logger.exception("TLS certificate check failed")
