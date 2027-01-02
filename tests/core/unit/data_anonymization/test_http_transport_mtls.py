"""Local mTLS handshake tests for the data anonymization HTTP transport.

A TLS server on 127.0.0.1 requires a client certificate signed by a test CA and
records the client certificate CN of every connection. This proves the transport
really presents the client certificate during the TLS handshake for every Key
Store mode, instead of only checking how the session is configured.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import socket
import ssl
import threading
import time
import types

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from cryptography.x509.oid import NameOID
import pytest
import requests

from sap_cloud_sdk.core.data_anonymization._http_transport import HttpTransport
from sap_cloud_sdk.core.data_anonymization.config import DataAnonymizationConfig
from sap_cloud_sdk.core.data_anonymization.models import AnonymizeTextRequest
from sap_cloud_sdk.destination._models import Authentication, Certificate, Destination

destination_module = importlib.import_module("sap_cloud_sdk.destination")

_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: 22\r\n"
    b"Connection: close\r\n"
    b"\r\n"
    b'{"result": "<person>"}'
)


@dataclass
class _Identity:
    cert_pem: str
    key_pem: str


@dataclass
class _Pki:
    ca_pem: str
    server: _Identity
    client_a: _Identity
    client_b: _Identity


def _issue(
    common_name: str,
    *,
    issuer_key: rsa.RSAPrivateKey | None = None,
    issuer_name: x509.Name | None = None,
    is_ca: bool = False,
) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    """Issue a certificate that passes Python 3.13+ strict X.509 verification."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    signing_key = issuer_key or key
    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer_name or name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                signing_key.public_key()
            ),
            False,
        )
    )
    if is_ca:
        builder = builder.add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
    else:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), False
        )
    return key, builder.sign(signing_key, hashes.SHA256())


def _identity(key: rsa.RSAPrivateKey, cert: x509.Certificate) -> _Identity:
    return _Identity(
        cert_pem=cert.public_bytes(Encoding.PEM).decode("utf-8"),
        key_pem=key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        ).decode("utf-8"),
    )


@pytest.fixture(scope="module")
def pki() -> _Pki:
    ca_key, ca_cert = _issue("test-ca", is_ca=True)

    def leaf(common_name: str) -> _Identity:
        return _identity(
            *_issue(common_name, issuer_key=ca_key, issuer_name=ca_cert.subject)
        )

    return _Pki(
        ca_pem=ca_cert.public_bytes(Encoding.PEM).decode("utf-8"),
        server=leaf("localhost"),
        client_a=leaf("client-a"),
        client_b=leaf("client-b"),
    )


@dataclass
class _MtlsServer:
    url: str
    client_cns: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _read_request(conn: ssl.SSLSocket) -> None:
    """Read one HTTP request (headers plus Content-Length body)."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return
        data += chunk
    headers, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in headers.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
    while len(body) < length:
        chunk = conn.recv(65536)
        if not chunk:
            return
        body += chunk


@pytest.fixture
def mtls_server(
    pki: _Pki, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_MtlsServer]:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(pki.ca_pem, encoding="utf-8")
    server_file = tmp_path / "server.pem"
    server_file.write_text(pki.server.cert_pem + pki.server.key_pem, encoding="utf-8")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(server_file))
    server_ctx.load_verify_locations(str(ca_file))
    server_ctx.verify_mode = ssl.CERT_REQUIRED

    try:
        listener = socket.create_server(("127.0.0.1", 0))
    except OSError as e:  # pragma: no cover - sandboxed CI without sockets
        pytest.skip(f"cannot bind a local socket: {e}")
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    server = _MtlsServer(url=f"https://localhost:{port}")
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                raw, _ = listener.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            raw.settimeout(5)
            try:
                with server_ctx.wrap_socket(raw, server_side=True) as conn:
                    peer = conn.getpeercert() or {}
                    common_names = [
                        str(value)
                        for rdn in peer.get("subject", ())
                        for key, value in rdn
                        if key == "commonName"
                    ]
                    server.client_cns.append(common_names[0])
                    _read_request(conn)
                    conn.sendall(_RESPONSE)
            except Exception as e:
                # Record every failure and keep serving, so an unexpected error
                # fails the test clearly instead of hanging the next request.
                server.errors.append(type(e).__name__)
                raw.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    # Server verification uses the test CA; make sure no proxy is involved.
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca_file))
    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    # requests reads lowercase no_proxy before NO_PROXY, so set both.
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")

    yield server

    stop.set()
    listener.close()
    thread.join(timeout=5)


def _anonymize(transport: HttpTransport) -> str | None:
    return transport.anonymize_text(AnonymizeTextRequest(text="John Doe")).result


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Poll until predicate() is true; the server thread may record events late."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class TestMtlsHandshake:
    def test_server_rejects_request_without_client_certificate(
        self, mtls_server: _MtlsServer
    ) -> None:
        # Proves the server really enforces mTLS, so the tests below are meaningful.
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.post(f"{mtls_server.url}/x", data={"text": "x"}, timeout=5)

        # The failure must come from the server rejecting the handshake, not
        # from the server being unreachable.
        assert _wait_for(lambda: bool(mtls_server.errors))
        assert "SSLError" in mtls_server.errors
        assert mtls_server.client_cns == []

    def test_inline_key_store_presents_client_certificate(
        self, mtls_server: _MtlsServer, pki: _Pki
    ) -> None:
        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url=mtls_server.url,
                cert=pki.client_a.cert_pem,
                key=pki.client_a.key_pem,
            )
        )
        try:
            assert _anonymize(transport) == "<person>"
            assert _anonymize(transport) == "<person>"
        finally:
            transport.close()

        # Each response closes the connection, so both handshakes sent the cert.
        assert mtls_server.client_cns == ["client-a", "client-a"]
        assert mtls_server.errors == []

    def test_destination_key_store_presents_client_certificate(
        self,
        mtls_server: _MtlsServer,
        pki: _Pki,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        destination = Destination(
            name="anon-destination",
            type="HTTP",
            authentication=Authentication.CLIENT_CERTIFICATE_AUTHENTICATION,
            properties={"KeyStoreLocation": "keystore.pem"},
        )
        certificate = Certificate(
            name="keystore.pem",
            content=pki.client_b.key_pem + pki.client_b.cert_pem,
            type="PEM",
        )
        monkeypatch.setattr(
            destination_module,
            "create_client",
            lambda **_: types.SimpleNamespace(
                get_instance_destination=lambda name: destination
            ),
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: types.SimpleNamespace(
                get_instance_certificate=lambda name: certificate
            ),
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url=mtls_server.url, destination_name="anon-destination"
            )
        )
        try:
            assert _anonymize(transport) == "<person>"
        finally:
            transport.close()

        assert mtls_server.client_cns == ["client-b"]
        assert mtls_server.errors == []

    def test_file_key_store_picks_up_rotated_files(
        self, mtls_server: _MtlsServer, pki: _Pki, tmp_path: Path
    ) -> None:
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(pki.client_a.cert_pem, encoding="utf-8")
        key_path.write_text(pki.client_a.key_pem, encoding="utf-8")

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url=mtls_server.url,
                cert_path=str(cert_path),
                key_path=str(key_path),
            )
        )
        try:
            assert _anonymize(transport) == "<person>"

            # Rotate the mounted files; the same client must use them on the
            # next connection without being recreated.
            cert_path.write_text(pki.client_b.cert_pem, encoding="utf-8")
            key_path.write_text(pki.client_b.key_pem, encoding="utf-8")

            assert _anonymize(transport) == "<person>"
        finally:
            transport.close()

        assert mtls_server.client_cns == ["client-a", "client-b"]
        assert mtls_server.errors == []
