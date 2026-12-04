"""Provider forwarding, metadata and error classification through the facade."""

import base64
import io
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
)
from google.api_core.exceptions import Forbidden, NotFound, Unauthenticated
from google.auth.exceptions import RefreshError
from minio.error import S3Error

from sap_cloud_sdk.object_storage import (
    AzureConfig,
    GcsConfig,
    ObjectStoreClient,
    S3Config,
    create_client,
)
from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage._s3 import _S3Backend
from sap_cloud_sdk.object_storage._azure import _AzureBackend
from sap_cloud_sdk.object_storage._gcs import _GcsBackend
from sap_cloud_sdk.object_storage.exceptions import (
    ClientCreationError,
    ObjectOperationError,
)

S3_CONFIG = S3Config("fake-access", "fake-secret", "bucket", "example.invalid")
AZURE_CONFIG = AzureConfig(
    "container", "https://example.blob.core.windows.net/container", "fake-sas"
)
GCS_CONFIG = GcsConfig(
    base64.b64encode(b'{"type":"service_account"}').decode(), "project", "bucket"
)


def s3_error(code: str) -> S3Error:
    return S3Error(code, "fake-message", "resource", "request", "host", Mock())


def azure_missing(code: str) -> ResourceNotFoundError:
    error = ResourceNotFoundError("fake-message")
    setattr(error, "error_code", code)
    return error


@pytest.fixture(params=["s3", "azure", "gcs"])
def provider(request):
    native = Mock()
    with ExitStack() as stack:
        if request.param == "s3":
            stack.enter_context(
                patch("sap_cloud_sdk.object_storage._s3.Minio", return_value=native)
            )
            config = S3_CONFIG
        elif request.param == "azure":
            stack.enter_context(
                patch(
                    "sap_cloud_sdk.object_storage._azure.ContainerClient.from_container_url",
                    return_value=native,
                )
            )
            config = AZURE_CONFIG
        else:
            stack.enter_context(
                patch(
                    "sap_cloud_sdk.object_storage._gcs.service_account.Credentials.from_service_account_info"
                )
            )
            stack.enter_context(
                patch(
                    "sap_cloud_sdk.object_storage._gcs.storage.Client",
                    return_value=native,
                )
            )
            config = GCS_CONFIG
        yield request.param, create_client(config=config), native


def test_provider_upload_forwards_stream_size_content_type_and_overwrite(
    provider,
) -> None:
    kind, client, native = provider
    stream = io.BytesIO(b"data")
    client.put_object("key", stream, 4, "text/plain")
    if kind == "s3":
        native.put_object.assert_called_once_with(
            "bucket", "key", stream, 4, content_type="text/plain"
        )
    elif kind == "azure":
        blob = native.get_blob_client.return_value
        kwargs = blob.upload_blob.call_args.kwargs
        assert kwargs["length"] == 4 and kwargs["overwrite"] is True
        assert kwargs["content_settings"].content_type == "text/plain"
    else:
        native.bucket.return_value.blob.return_value.upload_from_file.assert_called_once_with(
            stream, size=4, content_type="text/plain"
        )


def metadata(kind: str) -> Mock:
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    if kind == "s3":
        return Mock(
            object_name="prefix/nested/key",
            last_modified=timestamp,
            etag='"etag"',
            size=4,
            storage_class="STANDARD",
            owner_name="fake-owner",
        )
    if kind == "azure":
        blob = Mock(last_modified=timestamp, etag='"etag"', size=4, blob_tier=None)
        blob.name = "prefix/nested/key"
        return blob
    blob = Mock(updated=timestamp, etag='"etag"', size=4, storage_class="STANDARD")
    blob.name = "prefix/nested/key"
    return blob


def test_provider_listing_eagerly_maps_nested_metadata(provider) -> None:
    kind, client, native = provider
    obj = metadata(kind)
    if kind == "s3":
        native.list_objects.return_value = iter([obj])
    elif kind == "azure":
        native.list_blobs.return_value = iter([obj])
    else:
        native.list_blobs.return_value = iter([obj])
    result = client.list_objects("prefix/")
    assert result[0].key == "prefix/nested/key"
    assert result[0].etag == "etag"
    assert result[0].size == 4
    if kind == "s3":
        native.list_objects.assert_called_once_with(
            "bucket", prefix="prefix/", recursive=True
        )


def test_lazy_listing_error_is_retried_inside_facade(provider) -> None:
    kind, client, native = provider
    calls = 0
    error = {
        "s3": s3_error("InvalidAccessKeyId"),
        "azure": ClientAuthenticationError("fake-auth"),
        "gcs": Unauthenticated("fake-auth"),
    }[kind]

    def listing(*args, **kwargs):
        nonlocal calls
        calls += 1
        yield metadata(kind)
        if calls == 1:
            raise error

    operation = native.list_objects if kind == "s3" else native.list_blobs
    operation.side_effect = listing
    result = client.list_objects("prefix/")
    assert len(result) == 1
    assert calls == 2


def test_provider_get_returns_managed_reader(provider) -> None:
    kind, client, native = provider
    if kind == "s3":
        response = native.get_object.return_value
    elif kind == "azure":
        response = native.get_blob_client.return_value.download_blob.return_value
    else:
        response = native.bucket.return_value.blob.return_value.open.return_value
    response.read.return_value = b"data"
    with client.get_object("key") as reader:
        assert reader.read() == b"data"
    if kind != "azure":
        response.close.assert_called_once()
    if kind == "s3":
        response.release_conn.assert_called_once()
    if kind == "gcs":
        native.bucket.return_value.blob.return_value.reload.assert_called_once()


@pytest.mark.parametrize(
    "code,kind",
    [
        ("NoSuchKey", _ErrorKind.NOT_FOUND),
        ("NoSuchObject", _ErrorKind.NOT_FOUND),
        ("NoSuchBucket", _ErrorKind.OTHER),
        ("AccessDenied", _ErrorKind.OTHER),
        ("InvalidAccessKeyId", _ErrorKind.AUTH_REJECTED),
        ("SignatureDoesNotMatch", _ErrorKind.AUTH_REJECTED),
    ],
)
def test_s3_classifies_object_absence_and_credential_rejection(
    code: str, kind: _ErrorKind
) -> None:
    with patch("sap_cloud_sdk.object_storage._s3.Minio"):
        assert _S3Backend(S3_CONFIG).classify(s3_error(code)) is kind


@pytest.mark.parametrize(
    "error,kind",
    [
        (azure_missing("BlobNotFound"), _ErrorKind.NOT_FOUND),
        (azure_missing("ContainerNotFound"), _ErrorKind.OTHER),
        (ResourceNotFoundError("unknown 404"), _ErrorKind.OTHER),
        (ClientAuthenticationError("fake-auth"), _ErrorKind.AUTH_REJECTED),
        (HttpResponseError("permission denied"), _ErrorKind.OTHER),
    ],
)
def test_azure_classification_is_specific_to_blob_absence(
    error: Exception, kind: _ErrorKind
) -> None:
    with patch(
        "sap_cloud_sdk.object_storage._azure.ContainerClient.from_container_url"
    ):
        assert _AzureBackend(AZURE_CONFIG).classify(error) is kind


@pytest.mark.parametrize("exists", [False, True])
def test_gcs_not_found_requires_bucket_confirmation(exists: bool) -> None:
    with (
        patch(
            "sap_cloud_sdk.object_storage._gcs.service_account.Credentials.from_service_account_info"
        ),
        patch("sap_cloud_sdk.object_storage._gcs.storage.Client") as ctor,
    ):
        ctor.return_value.bucket.return_value.exists.return_value = exists
        backend = _GcsBackend(GCS_CONFIG)
        expected = _ErrorKind.NOT_FOUND if exists else _ErrorKind.OTHER
        assert backend.classify(NotFound("missing")) is expected


@pytest.mark.parametrize(
    "error,kind",
    [
        (Forbidden("permission"), _ErrorKind.OTHER),
        (Unauthenticated("fake-auth"), _ErrorKind.AUTH_REJECTED),
        (RefreshError("fake-auth"), _ErrorKind.AUTH_REJECTED),
    ],
)
def test_gcs_auth_classification_preserves_permission_failures(
    error: Exception, kind: _ErrorKind
) -> None:
    with (
        patch(
            "sap_cloud_sdk.object_storage._gcs.service_account.Credentials.from_service_account_info"
        ),
        patch("sap_cloud_sdk.object_storage._gcs.storage.Client"),
    ):
        assert _GcsBackend(GCS_CONFIG).classify(error) is kind


def test_gcs_bucket_verification_failure_is_not_absence(provider) -> None:
    kind, client, native = provider
    if kind != "gcs":
        return
    native.bucket.return_value.blob.return_value.reload.side_effect = NotFound(
        "missing"
    )
    native.bucket.return_value.exists.side_effect = Forbidden("permission denied")
    with pytest.raises(ObjectOperationError):
        client.object_exists("key")


def test_s3_normalizes_regional_endpoint_and_honors_explicit_tls_config() -> None:
    with patch("sap_cloud_sdk.object_storage._s3.Minio") as ctor:
        _S3Backend(
            S3Config(
                "fake-access",
                "fake-secret",
                "bucket",
                "s3-eu-west-1.amazonaws.com",
                True,
            )
        )
    assert ctor.call_args.args == ("s3.eu-west-1.amazonaws.com",)
    assert ctor.call_args.kwargs["secure"] is False


def test_invalid_gcs_service_account_never_uses_default_credentials() -> None:
    with patch("sap_cloud_sdk.object_storage._gcs.storage.Client") as ctor:
        with pytest.raises(ClientCreationError):
            create_client(config=GcsConfig("not-base64", "project", "bucket"))
    ctor.assert_not_called()
