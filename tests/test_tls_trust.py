"""Certificate trust on both sides of a move to a publicly issued certificate.

The client accepts the public CA set plus its pinned certificate, so members
who pinned the old self-signed one keep working when the site switches to
Let's Encrypt. The server serves renewed certificate files without a restart.
A locally made CA stands in for the public set (`public_ca_file`), and real
TLS servers on 127.0.0.1 check what is actually presented.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import ipaddress
import json
import logging
import os
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID

from k4cm.client import config as client_config
from k4cm.client.api import ApiError, ServerApi
from k4cm.client.config import (
    ClientConfig,
    publicly_trusted,
    save_pinned_certificate,
    trust_context,
)
from k4cm.server import tls

HOST = "127.0.0.1"


# -- certificates ----------------------------------------------------------


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_ca(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Test Public CA"))
        .issuer_name(_name("Test Public CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "public-ca.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, path


def issue(ca, cert_path, key_path, days=90, key_type="ec"):
    """A leaf for 127.0.0.1 signed by the test CA, written like win-acme's PEM files."""
    ca_cert, ca_key, _ = ca
    key = ec.generate_private_key(ec.SECP256R1()) if key_type == "ec" else rsa.generate_private_key(65537, 2048)
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(HOST))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert


@pytest.fixture
def public_ca(tmp_path, monkeypatch):
    ca = make_ca(tmp_path)
    monkeypatch.setattr(client_config, "public_ca_file", lambda: str(ca[2]))
    return ca


# -- an HTTPS server standing in for k4cm-server -----------------------------


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"status": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def https_server():
    servers = []

    def start(cert_path, key_path):
        httpd = http.server.HTTPServer((HOST, 0), _Health)
        ctx = tls.plain_context(cert_path, key_path)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return f"https://{HOST}:{httpd.server_address[1]}"

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def member(tmp_path, url):
    return ClientConfig(server_url=url, callsign="W1AW", api_key="k", path=tmp_path / "client" / "config.toml")


def self_signed(tmp_path):
    cert, key = tmp_path / "self" / "cert.pem", tmp_path / "self" / "key.pem"
    tls.generate_self_signed(cert, key, [HOST])
    return cert, key


# -- client ------------------------------------------------------------------


def test_publicly_issued_certificate_needs_no_pin(tmp_path, public_ca, https_server):
    issue(public_ca, tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    url = https_server(tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    config = member(tmp_path, url)

    assert publicly_trusted(url)
    assert ServerApi(config).health()["status"] == "ok"


def test_pinned_self_signed_certificate_still_works(tmp_path, public_ca, https_server):
    cert, key = self_signed(tmp_path)
    url = https_server(cert, key)
    config = member(tmp_path, url)
    save_pinned_certificate(config, cert.read_text(encoding="utf-8"))

    assert not publicly_trusted(url), "a self-signed certificate must not pass as public"
    assert ServerApi(config).health()["status"] == "ok"


def test_member_with_old_pin_follows_the_switch_to_public(tmp_path, public_ca, https_server):
    old_cert, _ = self_signed(tmp_path)
    issue(public_ca, tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    url = https_server(tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    config = member(tmp_path, url)
    save_pinned_certificate(config, old_cert.read_text(encoding="utf-8"))

    assert ServerApi(config).health()["status"] == "ok"


def test_unpinned_self_signed_certificate_says_run_config(tmp_path, public_ca, https_server):
    url = https_server(*self_signed(tmp_path))

    with pytest.raises(ApiError, match="none is pinned.*k4cm config"):
        ServerApi(member(tmp_path, url)).health()


def test_swapped_certificate_is_refused_despite_a_pin(tmp_path, public_ca, https_server):
    pinned_cert, _ = self_signed(tmp_path)
    impostor = tmp_path / "impostor"
    tls.generate_self_signed(impostor / "cert.pem", impostor / "key.pem", [HOST])
    url = https_server(impostor / "cert.pem", impostor / "key.pem")
    config = member(tmp_path, url)
    save_pinned_certificate(config, pinned_cert.read_text(encoding="utf-8"))

    with pytest.raises(ApiError, match="does not match the one pinned"):
        ServerApi(config).health()


def test_public_certificate_for_another_name_is_refused(tmp_path, public_ca, https_server):
    """The hostname check stays on: a valid public certificate for some other
    name (here 127.0.0.1, reached as localhost) is no good."""
    issue(public_ca, tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    url = https_server(tmp_path / "le-chain.pem", tmp_path / "le-key.pem").replace(HOST, "localhost")

    assert not publicly_trusted(url)
    assert trust_context(member(tmp_path, url)).check_hostname
    with pytest.raises(ApiError, match="not publicly issued for this server"):
        ServerApi(member(tmp_path, url)).health()


def test_config_drops_the_pin_once_the_server_is_public(tmp_path, public_ca, https_server, monkeypatch):
    from k4cm.client import main as client_main

    old_cert, _ = self_signed(tmp_path)
    issue(public_ca, tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    url = https_server(tmp_path / "le-chain.pem", tmp_path / "le-key.pem")
    config = member(tmp_path, url)
    save_pinned_certificate(config, old_cert.read_text(encoding="utf-8"))

    client_main._pin_certificate(config)

    assert not config.cert_path.exists()
    assert ServerApi(config).health()["status"] == "ok"


# -- server: reloading renewed files --------------------------------------------


async def served_certificate(port: int) -> x509.Certificate:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    _, writer = await asyncio.open_connection(HOST, port, ssl=ctx)
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    writer.close()
    try:
        await writer.wait_closed()
    except (OSError, ssl.SSLError):
        pass  # the far end closes at once; how that surfaces varies
    return x509.load_der_x509_certificate(der)


@pytest.fixture
async def tls_listener(tmp_path):
    """An asyncio TLS server listening with a context the reloader attaches to,
    as uvicorn's does."""
    started = []

    async def start(cert_path, key_path, **kwargs):
        listening = tls.plain_context(cert_path, key_path)
        reloader = tls.CertificateReloader(listening, cert_path, key_path, **kwargs)

        async def handle(reader, writer):
            writer.close()

        server = await asyncio.start_server(handle, HOST, 0, ssl=listening)
        started.append(server)
        return reloader, server.sockets[0].getsockname()[1]

    yield start
    for server in started:
        server.close()
        await server.wait_closed()


def bump(path):
    """Renewal tools rewrite the files; make sure the stamp moves even on a
    coarse filesystem clock."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


async def test_renewed_certificate_is_served_without_restart(tmp_path, public_ca, tls_listener, server):
    cert_path, key_path = tmp_path / "le-chain.pem", tmp_path / "le-key.pem"
    first = issue(public_ca, cert_path, key_path, key_type="rsa")
    reloader, port = await tls_listener(cert_path, key_path, db=server.db)
    assert (await served_certificate(port)).serial_number == first.serial_number

    # An ECDSA renewal over an RSA original: the case where loading into the
    # live context would leave the old certificate in service.
    second = issue(public_ca, cert_path, key_path, key_type="ec")
    bump(cert_path)
    assert reloader.check()

    assert (await served_certificate(port)).serial_number == second.serial_number
    assert not reloader.check(), "unchanged files are not reloaded again"
    assert any(row.action == "tls.reloaded" for row in server.db.list_audit(limit=20))


async def test_half_written_files_keep_the_old_certificate(tmp_path, public_ca, tls_listener, caplog):
    cert_path, key_path = tmp_path / "le-chain.pem", tmp_path / "le-key.pem"
    first = issue(public_ca, cert_path, key_path)
    reloader, port = await tls_listener(cert_path, key_path)

    cert_path.write_bytes(cert_path.read_bytes()[:100])
    bump(cert_path)
    with caplog.at_level(logging.WARNING, logger="k4cm.server"):
        assert not reloader.check()
        assert not reloader.check()
    assert sum("not reloaded" in r.message for r in caplog.records) == 1, "warn once per version of the files"
    assert (await served_certificate(port)).serial_number == first.serial_number

    second = issue(public_ca, cert_path, key_path)
    bump(cert_path)
    assert reloader.check(), "the completed write is picked up at the next check"
    assert (await served_certificate(port)).serial_number == second.serial_number


async def test_expiring_certificate_is_warned_about_once_a_day(tmp_path, public_ca, tls_listener, caplog):
    cert_path, key_path = tmp_path / "le-chain.pem", tmp_path / "le-key.pem"
    issue(public_ca, cert_path, key_path, days=10)
    reloader, _ = await tls_listener(cert_path, key_path)
    now = dt.datetime.now(dt.UTC)

    with caplog.at_level(logging.WARNING, logger="k4cm.server"):
        reloader.check(now)
        reloader.check(now + dt.timedelta(hours=1))
        reloader.check(now + dt.timedelta(days=1))
    warnings = [r for r in caplog.records if "has not been renewed" in r.message]
    assert len(warnings) == 2


def test_describe_and_self_signed(tmp_path, public_ca):
    cert, _ = self_signed(tmp_path)
    assert tls.is_self_signed(cert)
    issue(public_ca, tmp_path / "le.pem", tmp_path / "le-key.pem")
    assert not tls.is_self_signed(tmp_path / "le.pem")
    assert "Test Public CA" in tls.describe(tmp_path / "le.pem")
