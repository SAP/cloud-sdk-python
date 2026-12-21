"""HTTP transport for the SAP Data Anonymization Service.

Authentication uses a Key Store (client certificate / mTLS) only.
Three key store sources are supported, selected automatically from the config:

1. **Inline Key Store** (``cert`` + ``key``)
    Base64-encoded PEM certificate and private key are loaded into an
    ``ssl.SSLContext`` that the underlying HTTP client uses.

2. **File Key Store** (``cert_path`` + ``key_path``)
    The files are validated at client creation and re-read by the HTTP client
    on every new TLS connection, so rotated files are picked up.

3. **BTP Destination Key Store** (``destination_name``)
    The certificate and key are fetched at runtime from the BTP Destination
    service using ``sap_cloud_sdk.destination`` and loaded into an
    ``ssl.SSLContext``.

``ssl.SSLContext.load_cert_chain`` only accepts file paths. Inline and
Destination PEM material is therefore written briefly into a private temporary
directory (mode 0700, files mode 0600), loaded, and deleted before the
transport is returned. No key material stays on disk for the lifetime of the
client.

API endpoints
-------------
POST {service_url}/anonymization/api/v1.0/unstructureddata/text
POST {service_url}/anonymization/api/v1.0/unstructureddata/file
POST {service_url}/anonymization/api/v1.0/unstructureddata/pseudonymize/text
POST {service_url}/anonymization/api/v1.0/unstructureddata/pseudonymize/file
"""

import base64
import binascii
import os
import ssl
import tempfile
import weakref
from typing import Any, BinaryIO, Mapping, Optional, Protocol, TypeAlias

import requests
from requests.adapters import HTTPAdapter

from sap_cloud_sdk.core.data_anonymization._transport import Transport
from sap_cloud_sdk.core.data_anonymization.config import DataAnonymizationConfig
from sap_cloud_sdk.core.data_anonymization.exceptions import (
    AuthenticationError,
    TransportError,
)
from sap_cloud_sdk.core.data_anonymization.models import (
    AnonymizeFileRequest,
    AnonymizeRequest,
    AnonymizeResult,
    FileOperationResult,
    PseudonymizeFileRequest,
    PseudonymizeRequest,
    PseudonymizeResult,
)

_ANONYMIZE_TEXT_PATH = "/anonymization/api/v1.0/unstructureddata/text"
_ANONYMIZE_FILE_PATH = "/anonymization/api/v1.0/unstructureddata/file"
_PSEUDONYMIZE_TEXT_PATH = "/anonymization/api/v1.0/unstructureddata/pseudonymize/text"
_PSEUDONYMIZE_FILE_PATH = "/anonymization/api/v1.0/unstructureddata/pseudonymize/file"
_REQUEST_TIMEOUT = 30
_ENCRYPTED_KEY_MARKERS = (
    "-----BEGIN ENCRYPTED PRIVATE KEY-----",
    "Proc-Type: 4,ENCRYPTED",
)


def _write_restricted_file(path: str, content: str) -> None:
    """Atomically create a mode-0600 file and write UTF-8 text to it."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(content)


class _ClientCertAdapter(HTTPAdapter):
    """requests HTTPAdapter that injects a preloaded SSLContext for mTLS."""

    def __init__(self, ssl_ctx: ssl.SSLContext, **kwargs: Any) -> None:
        self._ssl_ctx = ssl_ctx
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["ssl_context"] = self._ssl_ctx
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._ssl_ctx
        return super().proxy_manager_for(*args, **kwargs)


class _ResponseLike(Protocol):
    status_code: int
    text: str
    headers: Mapping[str, str]
    content: bytes

    def json(self) -> Any: ...


_FileRequest: TypeAlias = AnonymizeFileRequest | PseudonymizeFileRequest

_ClientCert: TypeAlias = ssl.SSLContext | tuple[str, str]


class HttpTransport(Transport):
    """HTTP transport authenticated via Key Store (mTLS client certificate)."""

    def __init__(self, config: DataAnonymizationConfig) -> None:
        self._config = config
        client_cert = self._resolve_client_cert()
        self._session = self._build_session(client_cert)
        self._session_finalizer: Optional[weakref.finalize] = weakref.finalize(
            self, self._session.close
        )

    # ------------------------------------------------------------------
    # Transport interface
    # ------------------------------------------------------------------

    def anonymize_text(self, request: AnonymizeRequest) -> AnonymizeResult:
        """Call the text anonymization endpoint."""
        url = self._url(_ANONYMIZE_TEXT_PATH)
        try:
            response = self._session.post(
                url,
                data=request.to_form_fields(),
                timeout=_REQUEST_TIMEOUT,
            )
            self._raise_for_status(url, response)
            return self._parse_anonymize_text_result(response)
        except requests.exceptions.RequestException as e:
            raise TransportError(f"Network error calling anonymize_text: {e}")
        except TransportError:
            raise
        except Exception as e:
            raise TransportError(f"Unexpected error calling anonymize_text: {e}")

    def anonymize_file(self, request: AnonymizeFileRequest) -> FileOperationResult:
        """Call the file anonymization endpoint with multipart upload."""
        url = self._url(_ANONYMIZE_FILE_PATH)
        try:
            response = self._post_file_request(url, request)
            self._raise_for_status(url, response)
            return self._parse_file_result(response)
        except requests.exceptions.RequestException as e:
            raise TransportError(f"Network error calling anonymize_file: {e}")
        except TransportError:
            raise
        except Exception as e:
            raise TransportError(f"Unexpected error calling anonymize_file: {e}")

    def pseudonymize_text(self, request: PseudonymizeRequest) -> PseudonymizeResult:
        """Call the text pseudonymization endpoint."""
        url = self._url(_PSEUDONYMIZE_TEXT_PATH)
        try:
            response = self._session.post(
                url,
                data=request.to_form_fields(),
                timeout=_REQUEST_TIMEOUT,
            )
            self._raise_for_status(url, response)
            return self._parse_pseudonymize_text_result(response)
        except requests.exceptions.RequestException as e:
            raise TransportError(f"Network error calling pseudonymize_text: {e}")
        except TransportError:
            raise
        except Exception as e:
            raise TransportError(f"Unexpected error calling pseudonymize_text: {e}")

    def pseudonymize_file(
        self,
        request: PseudonymizeFileRequest,
    ) -> FileOperationResult:
        """Call the file pseudonymization endpoint with multipart upload."""
        url = self._url(_PSEUDONYMIZE_FILE_PATH)
        try:
            response = self._post_file_request(url, request)
            self._raise_for_status(url, response)
            return self._parse_file_result(response)
        except requests.exceptions.RequestException as e:
            raise TransportError(f"Network error calling pseudonymize_file: {e}")
        except TransportError:
            raise
        except Exception as e:
            raise TransportError(f"Unexpected error calling pseudonymize_file: {e}")

    def close(self) -> None:
        finalizer = getattr(self, "_session_finalizer", None)
        if finalizer is not None:
            finalizer()
        elif getattr(self, "_session", None) is not None:
            self._session.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _url(self, path: str) -> str:
        """Build an absolute service URL for the given API path."""
        return f"{self._config.service_url.rstrip('/')}{path}"

    @staticmethod
    def _raise_for_status(
        url: str, response: requests.Response | _ResponseLike
    ) -> None:
        status_code = response.status_code
        if not isinstance(status_code, int):
            raise TransportError(f"POST {url} returned an invalid status code")
        if not (200 <= status_code < 300):
            raise TransportError(f"POST {url} returned {status_code}: {response.text}")

    def _post_file_request(
        self,
        url: str,
        request: _FileRequest,
    ) -> requests.Response:
        """Submit a multipart request with either a file path or in-memory bytes."""
        file_handle: Optional[BinaryIO] = None
        try:
            file_data: BinaryIO | bytes
            if request.file_path is not None:
                file_handle = open(request.file_path, "rb")
                file_data = file_handle
            else:
                assert request.file_content is not None
                file_data = request.file_content

            files = {
                "file": (
                    request.resolved_file_name(),
                    file_data,
                )
            }

            return self._session.post(
                url,
                data=request.to_form_fields(),
                files=files,
                timeout=_REQUEST_TIMEOUT,
            )
        finally:
            if file_handle is not None:
                file_handle.close()

    @staticmethod
    def _parse_json_payload(
        response: requests.Response | _ResponseLike,
    ) -> Optional[Any]:
        """Return parsed JSON if the response body is JSON, else `None`."""
        try:
            return response.json()
        except ValueError:
            return None

    def _parse_anonymize_text_result(
        self,
        response: requests.Response | _ResponseLike,
    ) -> AnonymizeResult:
        """Normalize text anonymization responses to `AnonymizeResult`."""
        payload = self._parse_json_payload(response)
        if isinstance(payload, dict):
            return AnonymizeResult.from_dict(payload)
        if isinstance(payload, str):
            return AnonymizeResult(result=payload, raw={"result": payload})
        return AnonymizeResult(result=response.text, raw={"result": response.text})

    def _parse_pseudonymize_text_result(
        self,
        response: requests.Response | _ResponseLike,
    ) -> PseudonymizeResult:
        """Normalize text pseudonymization responses to `PseudonymizeResult`."""
        payload = self._parse_json_payload(response)
        if isinstance(payload, dict):
            return PseudonymizeResult.from_dict(payload)
        if isinstance(payload, str):
            return PseudonymizeResult(result=payload, raw={"result": payload})
        return PseudonymizeResult(result=response.text, raw={"result": response.text})

    def _parse_file_result(
        self,
        response: requests.Response | _ResponseLike,
    ) -> FileOperationResult:
        """Normalize file endpoint responses across sync, async, and ZIP modes."""
        payload = self._parse_json_payload(response)
        content_type = response.headers.get("Content-Type", "")
        filename = self._extract_filename(response)

        if isinstance(payload, dict):
            if "job_id" in payload:
                return FileOperationResult(
                    job_id=payload.get("job_id"),
                    content_type=content_type,
                    filename=filename,
                    raw=payload,
                )
            if "result" in payload:
                return FileOperationResult(
                    result=str(payload.get("result") or ""),
                    content_type=content_type,
                    filename=filename,
                    raw=payload,
                )
            return FileOperationResult(
                content_type=content_type,
                filename=filename,
                raw=payload,
            )

        if isinstance(payload, str):
            return FileOperationResult(
                result=payload,
                content_type=content_type,
                filename=filename,
                raw={"result": payload},
            )

        if content_type.startswith("text/"):
            return FileOperationResult(
                result=response.text,
                content_type=content_type,
                filename=filename,
                raw={"result": response.text},
            )

        return FileOperationResult(
            content=response.content,
            content_type=content_type,
            filename=filename,
            raw={},
        )

    @staticmethod
    def _extract_filename(
        response: requests.Response | _ResponseLike,
    ) -> Optional[str]:
        """Extract the server-provided filename from `Content-Disposition`."""
        content_disposition = response.headers.get("Content-Disposition", "")
        for part in content_disposition.split(";"):
            part = part.strip()
            if part.startswith("filename="):
                return part.split("=", 1)[1].strip('"')
        return None

    def _resolve_client_cert(self) -> _ClientCert:
        """Resolve the mTLS client certificate from the configured Key Store.

        Returns an ``ssl.SSLContext`` for inline and Destination Key Stores, or
        the validated ``(cert_path, key_path)`` tuple for the File Key Store.
        """
        cfg = self._config

        if cfg.cert and cfg.key:
            return self._ssl_context_from_inline_values(cfg.cert, cfg.key)

        if cfg.cert_path and cfg.key_path:
            self._validate_key_files(cfg.cert_path, cfg.key_path)
            return (cfg.cert_path, cfg.key_path)

        if cfg.destination_name:
            return self._ssl_context_from_destination(cfg.destination_name)

        raise AuthenticationError(
            "No Key Store configured: set cert + key, cert_path + key_path, or destination_name"
        )

    def _ssl_context_from_inline_values(
        self, cert_content: str, key_content: str
    ) -> ssl.SSLContext:
        """Decode inline PEM values and load them into an SSLContext."""
        cert_pem = self._decode_inline_pem_content(
            cert_content,
            field_name="cert",
            expected_marker="-----BEGIN CERTIFICATE-----",
            error_suffix="certificate",
        )
        key_pem = self._decode_inline_pem_content(
            key_content,
            field_name="key",
            expected_marker="PRIVATE KEY-----",
            error_suffix="private key",
        )
        return self._load_ssl_context_from_pem(cert_pem, key_pem)

    def _ssl_context_from_destination(self, name: str) -> ssl.SSLContext:
        """Resolve a combined PEM bundle via Destination and load it into an SSLContext."""
        try:
            from sap_cloud_sdk.core.telemetry import Module
            from sap_cloud_sdk.destination import (
                AccessStrategy,
                create_certificate_client,
                create_client,
            )

            destination_client = create_client(
                _telemetry_source=Module.DATA_ANONYMIZATION,
            )
            destination = destination_client.get_instance_destination(name)
            if destination is None:
                destination = destination_client.get_subaccount_destination(
                    name,
                    access_strategy=AccessStrategy.PROVIDER_ONLY,
                )
            if destination is None:
                raise AuthenticationError(f"Destination '{name}' not found")

            key_store_location = self._get_destination_keystore_location(
                destination, name
            )
            cert_client = create_certificate_client(
                _telemetry_source=Module.DATA_ANONYMIZATION,
            )
            cert = cert_client.get_instance_certificate(key_store_location)
            if cert is None:
                cert = cert_client.get_subaccount_certificate(
                    key_store_location,
                    access_strategy=AccessStrategy.PROVIDER_ONLY,
                )
            if cert is None:
                raise AuthenticationError(
                    f"Certificate '{key_store_location}' referenced by Destination '{name}' was not found"
                )

            pem_bundle = self._decode_destination_certificate_content(cert.content)
            return self._load_ssl_context_from_pem(pem_bundle)

        except AuthenticationError:
            raise

        except Exception as e:
            raise AuthenticationError(
                f"Failed to fetch Key Store from Destination '{name}': {e}"
            ) from e

    @staticmethod
    def _guard_unencrypted_key(pem_content: str) -> None:
        """Reject encrypted private keys before OpenSSL prompts for a passphrase."""
        if any(marker in pem_content for marker in _ENCRYPTED_KEY_MARKERS):
            raise AuthenticationError("Encrypted client private keys are not supported")

    @staticmethod
    def _auth_error_from_ssl(error: ssl.SSLError) -> AuthenticationError:
        """Map an OpenSSL load error to an AuthenticationError without key data."""
        if getattr(error, "reason", None) == "KEY_VALUES_MISMATCH":
            return AuthenticationError(
                "Client certificate and private key do not match"
            )
        return AuthenticationError(
            f"Failed to load client certificate/private key: {error}"
        )

    @classmethod
    def _load_ssl_context_from_pem(
        cls, cert_pem: str, key_pem: Optional[str] = None
    ) -> ssl.SSLContext:
        """Load PEM cert/key material into an SSLContext.

        Python's ``ssl.SSLContext.load_cert_chain`` requires filesystem paths,
        so the PEM material is written into a private (mode 0700) temporary
        directory with mode-0600 files and removed immediately once loaded.
        """
        cls._guard_unencrypted_key(key_pem if key_pem is not None else cert_pem)

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                cert_file = os.path.join(tmp_dir, "client.pem")
                _write_restricted_file(cert_file, cert_pem)
                key_file: Optional[str] = None
                if key_pem is not None:
                    key_file = os.path.join(tmp_dir, "client.key")
                    _write_restricted_file(key_file, key_pem)

                ctx = ssl.create_default_context()
                ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
            except ssl.SSLError as e:
                raise cls._auth_error_from_ssl(e) from e
            except OSError as e:
                raise AuthenticationError(
                    "Failed to load client certificate/private key from temporary file"
                ) from e

            return ctx

    @classmethod
    def _validate_key_files(cls, cert_path: str, key_path: str) -> None:
        """Fail fast if caller-provided cert/key files cannot be used for mTLS.

        The files are loaded into a throwaway SSLContext only to validate them.
        The session keeps using the paths, so urllib3 re-reads them on every new
        TLS connection and rotated files are picked up.
        """
        try:
            with open(key_path, encoding="utf-8") as fh:
                cls._guard_unencrypted_key(fh.read())
            ssl.create_default_context().load_cert_chain(
                certfile=cert_path, keyfile=key_path
            )
        except ssl.SSLError as e:
            raise cls._auth_error_from_ssl(e) from e
        except (OSError, UnicodeDecodeError) as e:
            raise AuthenticationError(
                "Failed to read client certificate/private key file"
            ) from e

    @staticmethod
    def _get_destination_keystore_location(destination: Any, name: str) -> str:
        """Read the certificate bundle reference from a Destination entity."""
        auth = getattr(destination, "authentication", None)
        auth_value = getattr(auth, "value", auth)
        if auth_value and str(auth_value) != "ClientCertificateAuthentication":
            raise AuthenticationError(
                f"Destination '{name}' is not configured with ClientCertificateAuthentication"
            )

        properties = getattr(destination, "properties", {}) or {}
        key_store_location = (
            properties.get("KeyStoreLocation")
            or properties.get("keyStoreLocation")
            or properties.get("keystoreLocation")
        )
        if not isinstance(key_store_location, str) or not key_store_location.strip():
            raise AuthenticationError(
                f"Destination '{name}' does not define KeyStoreLocation"
            )
        return key_store_location.strip()

    @staticmethod
    def _decode_destination_certificate_content(content: str) -> str:
        """Normalize Destination certificate content to a combined PEM bundle."""
        if not content or not content.strip():
            raise AuthenticationError("Destination certificate content is empty")

        pem_bundle = content.strip()
        if "-----BEGIN " not in pem_bundle:
            try:
                decoded = base64.b64decode(pem_bundle, validate=True)
            except (binascii.Error, ValueError) as e:
                raise AuthenticationError(
                    f"Destination certificate content is not valid base64-encoded PEM: {e}"
                ) from e
            try:
                pem_bundle = decoded.decode("utf-8")
            except UnicodeDecodeError as e:
                raise AuthenticationError(
                    "Destination certificate content is not valid UTF-8 PEM text"
                ) from e

        if "-----BEGIN CERTIFICATE-----" not in pem_bundle:
            raise AuthenticationError(
                "Destination certificate bundle does not contain a certificate"
            )
        if "PRIVATE KEY-----" not in pem_bundle:
            raise AuthenticationError(
                "Destination certificate bundle does not contain a private key"
            )

        return pem_bundle

    @staticmethod
    def _decode_inline_pem_content(
        content: str,
        *,
        field_name: str,
        expected_marker: str,
        error_suffix: str,
    ) -> str:
        """Decode base64-encoded inline PEM content and validate its type."""
        if not content or not content.strip():
            raise AuthenticationError(f"Client {field_name} content is empty")

        pem_content = content.strip()
        if "-----BEGIN " not in pem_content:
            try:
                decoded = base64.b64decode(pem_content, validate=True)
            except (binascii.Error, ValueError) as e:
                raise AuthenticationError(
                    f"Client {field_name} content is not valid base64-encoded PEM: {e}"
                ) from e

            try:
                pem_content = decoded.decode("utf-8")
            except UnicodeDecodeError as e:
                raise AuthenticationError(
                    f"Client {field_name} content is not valid UTF-8 PEM text"
                ) from e

        if expected_marker not in pem_content:
            raise AuthenticationError(
                f"Client {field_name} content does not contain a {error_suffix}"
            )

        return pem_content

    @staticmethod
    def _build_session(client_cert: _ClientCert) -> requests.Session:
        """Build a requests.Session that presents the mTLS client certificate."""
        session = requests.Session()
        if isinstance(client_cert, ssl.SSLContext):
            session.mount("https://", _ClientCertAdapter(client_cert))
        else:
            session.cert = client_cert
        return session
