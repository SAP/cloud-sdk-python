"""Unit tests for the HTTP transport."""

import base64
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import gc
import importlib
from pathlib import Path
import ssl
import tempfile
import types
from unittest.mock import MagicMock

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from cryptography.x509.oid import NameOID
import pytest

import sap_cloud_sdk.core.data_anonymization._http_transport as http_transport_module
from sap_cloud_sdk.core.data_anonymization._http_transport import (
    HttpTransport,
    _ClientCertAdapter,
)
from sap_cloud_sdk.core.data_anonymization._transport import Transport
from sap_cloud_sdk.core.data_anonymization.config import DataAnonymizationConfig
from sap_cloud_sdk.core.data_anonymization.exceptions import (
    AuthenticationError,
    TransportError,
)
from sap_cloud_sdk.core.data_anonymization.models import (
    AnonymizeFileRequest,
    AnonymizeTextRequest,
    PseudonymizeFileRequest,
    PseudonymizeTextRequest,
)
from sap_cloud_sdk.destination._models import Authentication, Certificate, Destination


destination_module = importlib.import_module("sap_cloud_sdk.destination")

CLIENT_CERT_PEM = "-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----\n"
CLIENT_KEY_PEM = "-----BEGIN RSA PRIVATE KEY-----\nKEY\n-----END RSA PRIVATE KEY-----\n"
CLIENT_CERT_BASE64 = base64.b64encode(CLIENT_CERT_PEM.encode("utf-8")).decode("utf-8")
CLIENT_KEY_BASE64 = base64.b64encode(CLIENT_KEY_PEM.encode("utf-8")).decode("utf-8")


def _generate_self_signed_pem_pair(
    password: bytes | None = None,
) -> tuple[str, str]:
    """Generate a real self-signed RSA certificate and private key in PEM format."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "data-anon-test.example.com")]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    encryption = BestAvailableEncryption(password) if password else NoEncryption()
    cert_pem = cert.public_bytes(Encoding.PEM).decode("utf-8")
    key_pem = key.private_bytes(
        encoding=Encoding.PEM,
        format=PrivateFormat.PKCS8,
        encryption_algorithm=encryption,
    ).decode("utf-8")
    return cert_pem, key_pem


@pytest.fixture(scope="module")
def valid_pem_pair() -> tuple[str, str]:
    return _generate_self_signed_pem_pair()


@pytest.fixture(scope="module")
def alternate_pem_pair() -> tuple[str, str]:
    return _generate_self_signed_pem_pair()


@pytest.fixture(scope="module")
def encrypted_pem_pair() -> tuple[str, str]:
    return _generate_self_signed_pem_pair(password=b"s3cret")


def _track_temp_dirs(monkeypatch) -> list[Path]:
    """Intercept tempfile.TemporaryDirectory creation and record created paths."""
    created_dirs: list[Path] = []
    real_temp_dir = tempfile.TemporaryDirectory

    class TrackingTemporaryDirectory(real_temp_dir):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_dirs.append(Path(self.name))

    monkeypatch.setattr(
        http_transport_module.tempfile,
        "TemporaryDirectory",
        TrackingTemporaryDirectory,
    )
    return created_dirs


def assert_raises(exception_type, match, func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except exception_type as error:
        assert match in str(error)
        return error
    raise AssertionError(f"Expected {exception_type.__name__} to be raised")


class DummyResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_data=...,
        text: str = "",
        headers: dict[str, str] | None = None,
        content: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers: Mapping[str, str] = headers or {}
        self.content = content

    def json(self):
        if self._json_data is ...:
            raise ValueError("not json")
        return self._json_data


def make_transport(
    monkeypatch,
    response: DummyResponse,
) -> tuple[HttpTransport, MagicMock]:
    session = MagicMock()
    session.post.return_value = response
    ssl_context = ssl.create_default_context()
    monkeypatch.setattr(
        HttpTransport,
        "_resolve_ssl_context",
        lambda self: ssl_context,
    )
    monkeypatch.setattr(
        HttpTransport,
        "_build_session",
        staticmethod(lambda ctx: session),
    )

    transport = HttpTransport(
        DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert=CLIENT_CERT_BASE64,
            key=CLIENT_KEY_BASE64,
        )
    )
    return transport, session


class TestHttpTransport:
    def test_inherits_from_transport(self) -> None:
        assert issubclass(HttpTransport, Transport)

    def test_anonymize_text_posts_form_data(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(json_data={"result": "<person>"})
        transport, session = make_transport(monkeypatch, response)
        request = AnonymizeTextRequest(text="John Doe", entities=["profile-person"])

        result = transport.anonymize_text(request)

        assert result.result == "<person>"
        session.post.assert_called_once_with(
            "https://service.example.com/anonymization/api/v1.0/unstructureddata/text",
            data=[("text", "John Doe"), ("entities", "profile-person")],
            timeout=30,
        )

    def test_pseudonymize_text_parses_metadata(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(
            json_data={
                "result": "TOKEN-1",
                "metadata": [
                    {
                        "original": "John Doe",
                        "pseudonym": "TOKEN-1",
                        "entity_type": "PERSON",
                    }
                ],
            }
        )
        transport, _ = make_transport(monkeypatch, response)

        result = transport.pseudonymize_text(PseudonymizeTextRequest(text="John Doe"))

        assert result.result == "TOKEN-1"
        assert result.metadata[0].original == "John Doe"

    def test_anonymize_file_posts_multipart_bytes(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(json_data={"job_id": "job-1"})
        transport, session = make_transport(monkeypatch, response)
        request = AnonymizeFileRequest(file_content=b"hello", file_name="sample.txt")

        result = transport.anonymize_file(request)

        assert result.job_id == "job-1"
        session.post.assert_called_once_with(
            "https://service.example.com/anonymization/api/v1.0/unstructureddata/file",
            data=[],
            files={"file": ("sample.txt", b"hello")},
            timeout=30,
        )

    def test_pseudonymize_file_returns_binary_content(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(
            text="",
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="result.zip"',
            },
            content=b"zip-bytes",
        )
        transport, _ = make_transport(monkeypatch, response)
        request = PseudonymizeFileRequest(
            file_content=b"{}",
            file_name="sample.json",
            pseudonymization_secret="12345678901234567890123456789012",
        )

        result = transport.pseudonymize_file(request)

        assert result.content == b"zip-bytes"
        assert result.filename == "result.zip"
        assert result.content_type == "application/zip"

    def test_anonymize_file_opens_file_path(
        self,
        monkeypatch,
        tmp_path: Path,
    ) -> None:
        sample_file = tmp_path / "sample.txt"
        sample_file.write_text("hello", encoding="utf-8")
        response = DummyResponse(json_data={"result": "done"})
        transport, session = make_transport(monkeypatch, response)

        result = transport.anonymize_file(
            AnonymizeFileRequest(file_path=str(sample_file))
        )

        assert result.result == "done"
        files_arg = session.post.call_args.kwargs["files"]
        assert files_arg["file"][0] == "sample.txt"

    def test_raise_for_status_raises_transport_error(self) -> None:
        response = DummyResponse(status_code=400, text="bad request")

        assert_raises(
            TransportError,
            "returned 400",
            HttpTransport._raise_for_status,
            "https://service.example.com/test",
            response,
        )

    def test_resolve_ssl_context_from_inline_config_leaves_no_temp_files(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert=base64.b64encode(cert_pem.encode("utf-8")).decode("utf-8"),
            key=base64.b64encode(key_pem.encode("utf-8")).decode("utf-8"),
        )

        ctx = transport._resolve_ssl_context()

        assert isinstance(ctx, ssl.SSLContext)
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_ssl_context_from_file_paths_creates_no_temp_files(
        self,
        monkeypatch,
        tmp_path: Path,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(cert_pem, encoding="utf-8")
        key_path.write_text(key_pem, encoding="utf-8")
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                cert_path=str(cert_path),
                key_path=str(key_path),
            )
        )
        transport.close()

        assert created_dirs == []
        assert cert_path.exists()
        assert key_path.exists()

    def test_resolve_ssl_context_from_destination_leaves_no_temp_files(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        pem_bundle = key_pem + cert_pem
        destination = Destination(
            name="anon-destination",
            type="HTTP",
            authentication=Authentication.CLIENT_CERTIFICATE_AUTHENTICATION,
            properties={"KeyStoreLocation": "keystore.pem"},
        )
        certificate = Certificate(name="keystore.pem", content=pem_bundle, type="PEM")
        destination_client = types.SimpleNamespace(
            get_instance_destination=lambda name: destination,
            get_subaccount_destination=lambda *args, **kwargs: None,
        )
        cert_client = types.SimpleNamespace(
            get_instance_certificate=lambda name: certificate
        )
        monkeypatch.setattr(
            destination_module,
            "create_client",
            lambda **_: destination_client,
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: cert_client,
        )
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            destination_name="anon-destination",
        )

        # Calling twice must not orphan any temporary files or directories
        ctx1 = transport._resolve_ssl_context()
        ctx2 = transport._resolve_ssl_context()

        assert isinstance(ctx1, ssl.SSLContext)
        assert isinstance(ctx2, ssl.SSLContext)
        assert len(created_dirs) == 2
        assert all(not path.exists() for path in created_dirs)

    def test_resolve_ssl_context_from_destination_with_base64_bundle(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        pem_bundle = key_pem + cert_pem
        destination = Destination(
            name="anon-destination",
            type="HTTP",
            authentication=Authentication.CLIENT_CERTIFICATE_AUTHENTICATION,
            properties={"KeyStoreLocation": "keystore.pem"},
        )
        certificate = Certificate(
            name="keystore.pem",
            content=base64.b64encode(pem_bundle.encode("utf-8")).decode("utf-8"),
            type="PEM",
        )
        destination_client = types.SimpleNamespace(
            get_instance_destination=lambda name: destination,
            get_subaccount_destination=lambda *args, **kwargs: None,
        )
        cert_client = types.SimpleNamespace(
            get_instance_certificate=lambda name: certificate
        )
        monkeypatch.setattr(
            destination_module, "create_client", lambda **_: destination_client
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: cert_client,
        )
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            destination_name="anon-destination",
        )

        ctx = transport._resolve_ssl_context()

        assert isinstance(ctx, ssl.SSLContext)
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_ssl_context_rejects_mismatched_key_and_cleans_up(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
        alternate_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, _ = valid_pem_pair
        _, other_key_pem = alternate_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert=cert_pem,
            key=other_key_pem,
        )

        assert_raises(
            AuthenticationError,
            "do not match",
            transport._resolve_ssl_context,
        )
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_ssl_context_rejects_corrupt_pem_and_cleans_up(
        self,
        monkeypatch,
    ) -> None:
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert=CLIENT_CERT_BASE64,
            key=CLIENT_KEY_BASE64,
        )

        assert_raises(
            AuthenticationError,
            "Failed to load client certificate/private key",
            transport._resolve_ssl_context,
        )
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_ssl_context_rejects_encrypted_inline_key(
        self,
        monkeypatch,
        encrypted_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, enc_key_pem = encrypted_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert=cert_pem,
            key=enc_key_pem,
        )

        assert_raises(
            AuthenticationError,
            "Encrypted client private keys are not supported",
            transport._resolve_ssl_context,
        )
        assert created_dirs == []

    def test_resolve_ssl_context_rejects_encrypted_file_key(
        self,
        tmp_path: Path,
        encrypted_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, enc_key_pem = encrypted_pem_pair
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(cert_pem, encoding="utf-8")
        key_path.write_text(enc_key_pem, encoding="utf-8")

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(cert_path),
            key_path=str(key_path),
        )

        assert_raises(
            AuthenticationError,
            "Encrypted client private keys are not supported",
            transport._resolve_ssl_context,
        )

    def test_resolve_ssl_context_missing_file_raises_authentication_error(
        self,
        tmp_path: Path,
    ) -> None:
        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(tmp_path / "missing.crt"),
            key_path=str(tmp_path / "missing.key"),
        )

        assert_raises(
            AuthenticationError,
            "Failed to load client certificate/private key",
            transport._resolve_ssl_context,
        )

    def test_get_destination_keystore_location_requires_property(self) -> None:
        destination = Destination(name="anon", type="HTTP", properties={})

        assert_raises(
            AuthenticationError,
            "does not define KeyStoreLocation",
            HttpTransport._get_destination_keystore_location,
            destination,
            "anon",
        )

    def test_get_destination_keystore_location_requires_client_cert_auth(self) -> None:
        destination = Destination(
            name="anon",
            type="HTTP",
            authentication="NoAuthentication",
            properties={"KeyStoreLocation": "keystore.pem"},
        )

        assert_raises(
            AuthenticationError,
            "ClientCertificateAuthentication",
            HttpTransport._get_destination_keystore_location,
            destination,
            "anon",
        )

    def test_decode_destination_certificate_content_rejects_missing_key(self) -> None:
        pem_bundle = "-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----\n"

        assert_raises(
            AuthenticationError,
            "does not contain a private key",
            HttpTransport._decode_destination_certificate_content,
            pem_bundle,
        )

    def test_resolve_ssl_context_without_config_raises(self) -> None:
        transport = object.__new__(HttpTransport)
        transport._config = types.SimpleNamespace(  # ty: ignore[invalid-assignment]
            cert=None,
            key=None,
            cert_path=None,
            key_path=None,
            destination_name=None,
        )

        assert_raises(
            AuthenticationError,
            "No Key Store configured",
            transport._resolve_ssl_context,
        )

    def test_network_error_is_wrapped(
        self,
        monkeypatch,
    ) -> None:
        requests_module = http_transport_module.requests
        response_error = requests_module.exceptions.ConnectionError("network down")
        session = MagicMock()
        session.post.side_effect = response_error
        monkeypatch.setattr(
            HttpTransport,
            "_resolve_ssl_context",
            lambda self: ssl.create_default_context(),
        )
        monkeypatch.setattr(
            HttpTransport,
            "_build_session",
            staticmethod(lambda ctx: session),
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                cert=CLIENT_CERT_BASE64,
                key=CLIENT_KEY_BASE64,
            )
        )

        assert_raises(
            TransportError,
            "Network error calling anonymize_text",
            transport.anonymize_text,
            AnonymizeTextRequest(text="hello"),
        )

    def test_anonymize_text_unexpected_error_is_wrapped(
        self,
        monkeypatch,
    ) -> None:
        session = MagicMock()
        session.post.side_effect = RuntimeError("boom")
        monkeypatch.setattr(
            HttpTransport,
            "_resolve_ssl_context",
            lambda self: ssl.create_default_context(),
        )
        monkeypatch.setattr(
            HttpTransport,
            "_build_session",
            staticmethod(lambda ctx: session),
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                cert=CLIENT_CERT_BASE64,
                key=CLIENT_KEY_BASE64,
            )
        )

        assert_raises(
            TransportError,
            "Unexpected error calling anonymize_text",
            transport.anonymize_text,
            AnonymizeTextRequest(text="hello"),
        )

    def test_pseudonymize_file_network_error_is_wrapped(
        self,
        monkeypatch,
    ) -> None:
        requests_module = http_transport_module.requests
        session = MagicMock()
        session.post.side_effect = requests_module.exceptions.ConnectionError(
            "network down"
        )
        monkeypatch.setattr(
            HttpTransport,
            "_resolve_ssl_context",
            lambda self: ssl.create_default_context(),
        )
        monkeypatch.setattr(
            HttpTransport,
            "_build_session",
            staticmethod(lambda ctx: session),
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                cert=CLIENT_CERT_BASE64,
                key=CLIENT_KEY_BASE64,
            )
        )

        request = PseudonymizeFileRequest(
            file_content=b"{}",
            file_name="sample.json",
            pseudonymization_secret="12345678901234567890123456789012",
        )

        assert_raises(
            TransportError,
            "Network error calling pseudonymize_file",
            transport.pseudonymize_file,
            request,
        )

    def test_resolve_ssl_context_from_inline_config_rejects_invalid_base64(
        self,
    ) -> None:
        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert="not-base64",
            key=CLIENT_KEY_BASE64,
        )

        assert_raises(
            AuthenticationError,
            "Client cert content is not valid base64-encoded PEM",
            transport._resolve_ssl_context,
        )

    def test_parse_anonymize_text_result_from_string_payload(self, monkeypatch) -> None:
        response = DummyResponse(json_data="<person>")
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_anonymize_text_result(response)

        assert result.result == "<person>"
        assert result.raw == {"result": "<person>"}

    def test_parse_pseudonymize_text_result_from_plain_text(self, monkeypatch) -> None:
        response = DummyResponse(json_data=..., text="TOKEN-1")
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_pseudonymize_text_result(response)

        assert result.result == "TOKEN-1"
        assert result.raw == {"result": "TOKEN-1"}

    def test_parse_file_result_for_plain_text_response(self, monkeypatch) -> None:
        response = DummyResponse(
            json_data=..., text="processed", headers={"Content-Type": "text/plain"}
        )
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_file_result(response)

        assert result.result == "processed"
        assert result.content is None

    def test_parse_file_result_for_json_payload_without_known_fields(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(json_data={"status": "ok"})
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_file_result(response)

        assert result.result is None
        assert result.raw == {"status": "ok"}

    def test_extract_filename_returns_none_when_missing(self) -> None:
        response = DummyResponse(headers={"Content-Type": "application/json"})

        assert HttpTransport._extract_filename(response) is None

    def test_ssl_context_from_destination_failure_is_wrapped(self, monkeypatch) -> None:
        monkeypatch.setattr(
            destination_module,
            "create_client",
            lambda **_: (_ for _ in ()).throw(RuntimeError("destination boom")),
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: (_ for _ in ()).throw(RuntimeError("destination boom")),
        )

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            destination_name="anon-destination",
        )

        assert_raises(
            AuthenticationError,
            "Failed to fetch Key Store from Destination",
            transport._ssl_context_from_destination,
            "anon-destination",
        )

    def test_build_session_mounts_client_cert_adapter(self) -> None:
        ctx = ssl.create_default_context()
        session = HttpTransport._build_session(ctx)
        try:
            adapter = session.get_adapter("https://service.example.com")
            assert isinstance(adapter, _ClientCertAdapter)
            assert adapter.poolmanager.connection_pool_kw.get("ssl_context") is ctx
            assert session.cert is None
        finally:
            session.close()

    def test_close_is_idempotent_and_finalizer_closes_session_on_gc(
        self,
        monkeypatch,
    ) -> None:
        response = DummyResponse(json_data={"result": "ok"})
        transport, session = make_transport(monkeypatch, response)

        transport.close()
        transport.close()
        session.close.assert_called_once_with()

        transport2, session2 = make_transport(monkeypatch, response)
        del transport2
        gc.collect()
        session2.close.assert_called_once_with()
