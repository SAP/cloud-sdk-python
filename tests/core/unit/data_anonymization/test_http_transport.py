"""Unit tests for the HTTP transport."""

import base64
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import gc
import os
import importlib
from pathlib import Path
import stat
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
import requests

from sap_cloud_sdk.core.data_anonymization import create_client
import sap_cloud_sdk.core.data_anonymization._http_transport as http_transport_module
from sap_cloud_sdk.core.data_anonymization._http_transport import (
    HttpTransport,
    _ClientCertAdapter,
)
from sap_cloud_sdk.core.data_anonymization._transport import Transport
from sap_cloud_sdk.core.data_anonymization.config import DataAnonymizationConfig
from sap_cloud_sdk.core.data_anonymization.exceptions import (
    AuthenticationError,
    ClientCreationError,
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
        "_resolve_client_cert",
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

    def test_resolve_client_cert_from_inline_config_leaves_no_temp_files(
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

        ctx = transport._resolve_client_cert()

        assert isinstance(ctx, ssl.SSLContext)
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_client_cert_from_file_paths_creates_no_temp_files(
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

    def test_resolve_client_cert_from_destination_leaves_no_temp_files(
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
        ctx1 = transport._resolve_client_cert()
        ctx2 = transport._resolve_client_cert()

        assert isinstance(ctx1, ssl.SSLContext)
        assert isinstance(ctx2, ssl.SSLContext)
        assert len(created_dirs) == 2
        assert all(not path.exists() for path in created_dirs)

    def test_resolve_client_cert_from_destination_with_base64_bundle(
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

        ctx = transport._resolve_client_cert()

        assert isinstance(ctx, ssl.SSLContext)
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_client_cert_rejects_mismatched_key_and_cleans_up(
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
            transport._resolve_client_cert,
        )
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_client_cert_rejects_corrupt_pem_and_cleans_up(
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
            transport._resolve_client_cert,
        )
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_resolve_client_cert_rejects_encrypted_inline_key(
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
            transport._resolve_client_cert,
        )
        assert created_dirs == []

    def test_resolve_client_cert_rejects_encrypted_file_key(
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
            transport._resolve_client_cert,
        )

    def test_resolve_client_cert_missing_file_raises_authentication_error(
        self,
        tmp_path: Path,
    ) -> None:
        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(tmp_path / "missing.crt"),
            key_path=str(tmp_path / "missing.key"),
        )

        error = assert_raises(
            AuthenticationError,
            "Failed to read client certificate/private key file",
            transport._resolve_client_cert,
        )
        assert str(tmp_path) not in str(error)

    def test_resolve_client_cert_from_file_paths_returns_validated_paths(
        self,
        tmp_path: Path,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(cert_pem, encoding="utf-8")
        key_path.write_text(key_pem, encoding="utf-8")

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(cert_path),
            key_path=str(key_path),
        )

        assert transport._resolve_client_cert() == (str(cert_path), str(key_path))

    def test_resolve_client_cert_rejects_mismatched_key_files(
        self,
        tmp_path: Path,
        valid_pem_pair: tuple[str, str],
        alternate_pem_pair: tuple[str, str],
    ) -> None:
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(valid_pem_pair[0], encoding="utf-8")
        key_path.write_text(alternate_pem_pair[1], encoding="utf-8")

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(cert_path),
            key_path=str(key_path),
        )

        assert_raises(
            AuthenticationError, "do not match", transport._resolve_client_cert
        )

    def test_resolve_client_cert_rejects_corrupt_cert_file(
        self,
        tmp_path: Path,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        cert_path.write_text(CLIENT_CERT_PEM, encoding="utf-8")
        key_path.write_text(valid_pem_pair[1], encoding="utf-8")

        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            cert_path=str(cert_path),
            key_path=str(key_path),
        )

        assert_raises(
            AuthenticationError,
            "Failed to load client certificate/private key",
            transport._resolve_client_cert,
        )

    def test_load_ssl_context_from_pem_wraps_os_error_without_leaking_temp_path(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)
        monkeypatch.setattr(
            http_transport_module,
            "_write_restricted_file",
            lambda path, content: (_ for _ in ()).throw(OSError(f"disk full: {path}")),
        )

        with pytest.raises(
            AuthenticationError,
            match="Failed to load client certificate/private key from temporary file",
        ) as exc_info:
            HttpTransport._load_ssl_context_from_pem(cert_pem, key_pem)

        assert len(created_dirs) == 1
        assert str(created_dirs[0]) not in str(exc_info.value)
        assert not created_dirs[0].exists()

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

    def test_resolve_client_cert_without_config_raises(self) -> None:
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
            transport._resolve_client_cert,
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
            "_resolve_client_cert",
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
            "_resolve_client_cert",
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
            "_resolve_client_cert",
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

    def test_resolve_client_cert_from_inline_config_rejects_invalid_base64(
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
            transport._resolve_client_cert,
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

    def test_build_session_uses_file_paths_for_file_key_store(self) -> None:
        session = HttpTransport._build_session(("client.crt", "client.key"))
        try:
            assert session.cert == ("client.crt", "client.key")
            adapter = session.get_adapter("https://service.example.com")
            assert not isinstance(adapter, _ClientCertAdapter)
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


def _assert_no_secret_leak(message: str, *, secrets: list[str]) -> None:
    assert "-----BEGIN" not in message
    for secret in secrets:
        assert secret not in message


def _pem_body_samples(*pems: str) -> list[str]:
    """Return base64 body lines of each PEM plus a 40-char sample from its middle."""
    samples: list[str] = []
    for pem in pems:
        body = "".join(
            line for line in pem.splitlines() if line and not line.startswith("-----")
        )
        middle = len(body) // 2
        samples.append(body[middle : middle + 40])
        samples.append(base64.b64encode(pem.encode("utf-8")).decode("utf-8")[20:60])
    return samples


class TestErrorMessagesDoNotLeak:
    @pytest.mark.parametrize(
        "case",
        [
            "corrupt_pem",
            "mismatched_pair",
            "encrypted_inline_key",
            "encrypted_key_file",
            "missing_file",
            "mismatched_key_file",
            "temp_write_os_error",
            "corrupt_destination_bundle",
        ],
    )
    def test_error_messages_contain_no_pem_or_paths(
        self,
        case: str,
        monkeypatch,
        tmp_path: Path,
        valid_pem_pair: tuple[str, str],
        alternate_pem_pair: tuple[str, str],
        encrypted_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        _, other_key_pem = alternate_pem_pair
        enc_cert_pem, enc_key_pem = encrypted_pem_pair
        cert_path = tmp_path / "client.crt"
        key_path = tmp_path / "client.key"
        created_dirs = _track_temp_dirs(monkeypatch)
        service_url = "https://service.example.com"

        if case == "corrupt_pem":
            config = DataAnonymizationConfig(
                service_url=service_url, cert=CLIENT_CERT_PEM, key=CLIENT_KEY_PEM
            )
        elif case == "mismatched_pair":
            config = DataAnonymizationConfig(
                service_url=service_url, cert=cert_pem, key=other_key_pem
            )
        elif case == "encrypted_inline_key":
            config = DataAnonymizationConfig(
                service_url=service_url, cert=enc_cert_pem, key=enc_key_pem
            )
        elif case in ("encrypted_key_file", "missing_file", "mismatched_key_file"):
            if case != "missing_file":
                cert_path.write_text(cert_pem, encoding="utf-8")
                key_path.write_text(
                    enc_key_pem if case == "encrypted_key_file" else other_key_pem,
                    encoding="utf-8",
                )
            config = DataAnonymizationConfig(
                service_url=service_url,
                cert_path=str(cert_path),
                key_path=str(key_path),
            )
        elif case == "temp_write_os_error":
            monkeypatch.setattr(
                http_transport_module,
                "_write_restricted_file",
                lambda path, content: (_ for _ in ()).throw(
                    OSError(f"disk full: {path}")
                ),
            )
            config = DataAnonymizationConfig(
                service_url=service_url, cert=cert_pem, key=key_pem
            )
        else:
            bundle = key_pem + CLIENT_CERT_PEM
            destination = Destination(
                name="anon-destination",
                type="HTTP",
                authentication=Authentication.CLIENT_CERTIFICATE_AUTHENTICATION,
                properties={"KeyStoreLocation": "keystore.pem"},
            )
            certificate = Certificate(name="keystore.pem", content=bundle, type="PEM")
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
            config = DataAnonymizationConfig(
                service_url=service_url, destination_name="anon-destination"
            )

        with pytest.raises(AuthenticationError) as auth_exc:
            HttpTransport(config)
        with pytest.raises(ClientCreationError) as create_exc:
            create_client(config=config)

        secrets = _pem_body_samples(cert_pem, key_pem, other_key_pem, enc_key_pem)
        secrets += [str(tmp_path), str(cert_path), str(key_path)]
        secrets += [str(path) for path in created_dirs]
        secrets.append(tempfile.gettempdir())
        for message in (str(auth_exc.value), str(create_exc.value)):
            _assert_no_secret_leak(message, secrets=secrets)
        assert all(not path.exists() for path in created_dirs)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
class TestTempFilePermissions:
    def test_write_restricted_file_is_0600_regardless_of_umask(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "client.key"
        old_umask = os.umask(0)
        try:
            http_transport_module._write_restricted_file(str(path), "secret")
        finally:
            os.umask(old_umask)

        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_text(encoding="utf-8") == "secret"

    def test_write_restricted_file_refuses_existing_path(self, tmp_path: Path) -> None:
        path = tmp_path / "client.key"
        path.write_text("original", encoding="utf-8")

        with pytest.raises(FileExistsError):
            http_transport_module._write_restricted_file(str(path), "attacker")

        assert path.read_text(encoding="utf-8") == "original"

    def test_write_restricted_file_refuses_symlink(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.write_text("original", encoding="utf-8")
        link = tmp_path / "client.key"
        link.symlink_to(target)

        with pytest.raises(FileExistsError):
            http_transport_module._write_restricted_file(str(link), "secret")

        assert target.read_text(encoding="utf-8") == "original"

    def test_write_restricted_file_closes_fd_when_fdopen_fails(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        opened: list[int] = []
        real_open = os.open

        def tracking_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        monkeypatch.setattr(http_transport_module.os, "open", tracking_open)
        monkeypatch.setattr(
            http_transport_module.os,
            "fdopen",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("fdopen failed")),
        )

        with pytest.raises(OSError, match="fdopen failed"):
            http_transport_module._write_restricted_file(
                str(tmp_path / "client.key"), "secret"
            )

        assert len(opened) == 1
        with pytest.raises(OSError):
            os.fstat(opened[0])

    @pytest.mark.parametrize("umask", [0o022, 0o000], ids=["umask-022", "umask-000"])
    @pytest.mark.parametrize("layout", ["inline_cert_and_key", "destination_bundle"])
    def test_pem_loading_uses_private_dir_and_removes_it(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
        layout: str,
        umask: int,
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)
        modes: dict[str, tuple[int, int]] = {}
        real_write = http_transport_module._write_restricted_file

        def spy(path: str, content: str) -> None:
            real_write(path, content)
            modes[os.path.basename(path)] = (
                stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode),
                stat.S_IMODE(os.stat(path).st_mode),
            )

        monkeypatch.setattr(http_transport_module, "_write_restricted_file", spy)

        # An open umask must not widen the dir or file permissions.
        old_umask = os.umask(umask)
        try:
            if layout == "inline_cert_and_key":
                ctx = HttpTransport._load_ssl_context_from_pem(cert_pem, key_pem)
                expected = {
                    "client.pem": (0o700, 0o600),
                    "client.key": (0o700, 0o600),
                }
            else:
                ctx = HttpTransport._load_ssl_context_from_pem(key_pem + cert_pem)
                expected = {"client.pem": (0o700, 0o600)}
        finally:
            os.umask(old_umask)

        assert isinstance(ctx, ssl.SSLContext)
        assert modes == expected
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()


class TestTempFileLifetime:
    """The temp key files exist only while OpenSSL loads them."""

    def test_temp_dir_is_removed_when_load_is_interrupted(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)
        files_present: list[list[str]] = []

        class InterruptedContext:
            def load_cert_chain(self, certfile: str, keyfile: str | None) -> None:
                files_present.append(sorted(os.listdir(os.path.dirname(certfile))))
                raise KeyboardInterrupt

        monkeypatch.setattr(
            http_transport_module.ssl,
            "create_default_context",
            lambda: InterruptedContext(),
        )

        # A Ctrl+C is not an auth failure: it must propagate unchanged.
        with pytest.raises(KeyboardInterrupt):
            HttpTransport._load_ssl_context_from_pem(cert_pem, key_pem)

        assert files_present == [["client.key", "client.pem"]]
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_destination_fetch_happens_before_key_is_written(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)
        dirs_during_fetch: list[int] = []
        destination = _make_destination()
        certificate = Certificate(
            name="keystore.pem", content=key_pem + cert_pem, type="PEM"
        )

        def get_destination(name: str) -> Destination:
            dirs_during_fetch.append(len(created_dirs))
            return destination

        def get_certificate(name: str) -> Certificate:
            dirs_during_fetch.append(len(created_dirs))
            return certificate

        monkeypatch.setattr(
            destination_module,
            "create_client",
            lambda **_: types.SimpleNamespace(get_instance_destination=get_destination),
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: types.SimpleNamespace(get_instance_certificate=get_certificate),
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                destination_name="anon-destination",
            )
        )
        transport.close()

        # No key file exists while waiting on the network.
        assert dirs_during_fetch == [0, 0]
        assert len(created_dirs) == 1
        assert not created_dirs[0].exists()

    def test_temp_dir_is_removed_before_session_is_built(
        self,
        monkeypatch,
        valid_pem_pair: tuple[str, str],
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        created_dirs = _track_temp_dirs(monkeypatch)
        dirs_exist_at_build: list[list[bool]] = []
        real_build = HttpTransport._build_session

        def tracking_build(client_cert):
            dirs_exist_at_build.append([path.exists() for path in created_dirs])
            return real_build(client_cert)

        monkeypatch.setattr(
            HttpTransport, "_build_session", staticmethod(tracking_build)
        )

        transport = HttpTransport(
            DataAnonymizationConfig(
                service_url="https://service.example.com",
                cert=cert_pem,
                key=key_pem,
            )
        )
        transport.close()

        # The key is gone before any HTTPS request can be made.
        assert dirs_exist_at_build == [[False]]


def _make_destination(**kwargs) -> Destination:
    return Destination(
        name="anon-destination",
        type="HTTP",
        authentication=Authentication.CLIENT_CERTIFICATE_AUTHENTICATION,
        properties={"KeyStoreLocation": "keystore.pem"},
        **kwargs,
    )


def _file_requests() -> dict[str, object]:
    return {
        "anonymize_text": AnonymizeTextRequest(text="hello"),
        "anonymize_file": AnonymizeFileRequest(
            file_content=b"hello", file_name="a.txt"
        ),
        "pseudonymize_text": PseudonymizeTextRequest(text="hello"),
        "pseudonymize_file": PseudonymizeFileRequest(
            file_content=b"{}",
            file_name="a.json",
            pseudonymization_secret="12345678901234567890123456789012",
        ),
    }


class TestAdditionalCoverage:
    @pytest.mark.parametrize(
        "method",
        ["anonymize_text", "anonymize_file", "pseudonymize_text", "pseudonymize_file"],
    )
    @pytest.mark.parametrize(
        ("error", "message"),
        [
            (requests.exceptions.ConnectionError("down"), "Network error calling"),
            (RuntimeError("boom"), "Unexpected error calling"),
        ],
    )
    def test_post_errors_are_wrapped(
        self, monkeypatch, method: str, error: Exception, message: str
    ) -> None:
        transport, session = make_transport(monkeypatch, DummyResponse())
        session.post.side_effect = error

        assert_raises(
            TransportError,
            f"{message} {method}",
            getattr(transport, method),
            _file_requests()[method],
        )

    @pytest.mark.parametrize(
        "method",
        ["anonymize_text", "anonymize_file", "pseudonymize_text", "pseudonymize_file"],
    )
    def test_http_error_status_is_reraised_unchanged(
        self, monkeypatch, method: str
    ) -> None:
        transport, _ = make_transport(
            monkeypatch, DummyResponse(status_code=500, text="server error")
        )

        assert_raises(
            TransportError,
            "returned 500",
            getattr(transport, method),
            _file_requests()[method],
        )

    def test_raise_for_status_rejects_non_int_status(self) -> None:
        response = types.SimpleNamespace(status_code="200", text="", headers={})

        assert_raises(
            TransportError,
            "invalid status code",
            HttpTransport._raise_for_status,
            "https://service.example.com/test",
            response,
        )

    def test_parse_anonymize_text_result_falls_back_to_text(self, monkeypatch) -> None:
        response = DummyResponse(json_data=..., text="<person>")
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_anonymize_text_result(response)

        assert result.result == "<person>"

    def test_parse_pseudonymize_text_result_from_string_payload(
        self, monkeypatch
    ) -> None:
        response = DummyResponse(json_data="TOKEN-1")
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_pseudonymize_text_result(response)

        assert result.result == "TOKEN-1"
        assert result.raw == {"result": "TOKEN-1"}

    def test_parse_file_result_from_string_payload(self, monkeypatch) -> None:
        response = DummyResponse(
            json_data="done", headers={"Content-Type": "application/json"}
        )
        transport, _ = make_transport(monkeypatch, response)

        result = transport._parse_file_result(response)

        assert result.result == "done"

    def _patch_destination(
        self,
        monkeypatch,
        *,
        instance_destination,
        subaccount_destination,
        instance_cert,
        subaccount_cert,
    ) -> None:
        monkeypatch.setattr(
            destination_module,
            "create_client",
            lambda **_: types.SimpleNamespace(
                get_instance_destination=lambda name: instance_destination,
                get_subaccount_destination=lambda *a, **k: subaccount_destination,
            ),
        )
        monkeypatch.setattr(
            destination_module,
            "create_certificate_client",
            lambda **_: types.SimpleNamespace(
                get_instance_certificate=lambda name: instance_cert,
                get_subaccount_certificate=lambda *a, **k: subaccount_cert,
            ),
        )

    def _destination_transport(self) -> HttpTransport:
        transport = object.__new__(HttpTransport)
        transport._config = DataAnonymizationConfig(
            service_url="https://service.example.com",
            destination_name="anon-destination",
        )
        return transport

    def test_destination_falls_back_to_subaccount(
        self, monkeypatch, valid_pem_pair: tuple[str, str]
    ) -> None:
        cert_pem, key_pem = valid_pem_pair
        self._patch_destination(
            monkeypatch,
            instance_destination=None,
            subaccount_destination=_make_destination(),
            instance_cert=None,
            subaccount_cert=Certificate(
                name="keystore.pem", content=key_pem + cert_pem, type="PEM"
            ),
        )

        ctx = self._destination_transport()._resolve_client_cert()

        assert isinstance(ctx, ssl.SSLContext)

    def test_destination_not_found_raises(self, monkeypatch) -> None:
        self._patch_destination(
            monkeypatch,
            instance_destination=None,
            subaccount_destination=None,
            instance_cert=None,
            subaccount_cert=None,
        )

        assert_raises(
            AuthenticationError,
            "Destination 'anon-destination' not found",
            self._destination_transport()._resolve_client_cert,
        )

    def test_destination_certificate_not_found_raises(self, monkeypatch) -> None:
        self._patch_destination(
            monkeypatch,
            instance_destination=_make_destination(),
            subaccount_destination=None,
            instance_cert=None,
            subaccount_cert=None,
        )

        assert_raises(
            AuthenticationError,
            "Certificate 'keystore.pem' referenced by Destination",
            self._destination_transport()._resolve_client_cert,
        )

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            ("   ", "Destination certificate content is empty"),
            ("not-base64!", "not valid base64-encoded PEM"),
            (
                base64.b64encode(b"\xff\xfe").decode("ascii"),
                "not valid UTF-8 PEM text",
            ),
            (CLIENT_KEY_PEM, "does not contain a certificate"),
        ],
    )
    def test_decode_destination_certificate_content_rejects(
        self, content: str, message: str
    ) -> None:
        assert_raises(
            AuthenticationError,
            message,
            HttpTransport._decode_destination_certificate_content,
            content,
        )

    @pytest.mark.parametrize(
        ("cert", "key", "message"),
        [
            ("   ", CLIENT_KEY_PEM, "Client cert content is empty"),
            (
                base64.b64encode(b"\xff\xfe").decode("ascii"),
                CLIENT_KEY_PEM,
                "Client cert content is not valid UTF-8 PEM text",
            ),
            (CLIENT_KEY_PEM, CLIENT_KEY_PEM, "does not contain a certificate"),
        ],
    )
    def test_inline_pem_content_rejects(
        self, cert: str, key: str, message: str
    ) -> None:
        transport = object.__new__(HttpTransport)
        transport._config = types.SimpleNamespace(  # ty: ignore[invalid-assignment]
            cert=cert,
            key=key,
            cert_path=None,
            key_path=None,
            destination_name=None,
        )

        assert_raises(AuthenticationError, message, transport._resolve_client_cert)

    def test_proxy_manager_injects_ssl_context(self) -> None:
        ctx = ssl.create_default_context()
        adapter = _ClientCertAdapter(ctx)
        try:
            manager = adapter.proxy_manager_for("http://proxy.example.com:3128")
            assert manager.connection_pool_kw.get("ssl_context") is ctx
        finally:
            adapter.close()

    def test_close_without_finalizer_closes_session(self) -> None:
        transport = object.__new__(HttpTransport)
        session = MagicMock()
        transport._session = session

        transport.close()

        session.close.assert_called_once_with()

    def test_close_on_uninitialized_transport_is_noop(self) -> None:
        object.__new__(HttpTransport).close()
