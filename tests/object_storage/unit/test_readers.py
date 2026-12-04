"""Managed download readers and the retry boundary after opening."""

import io
from unittest.mock import Mock

import pytest

from sap_cloud_sdk.object_storage import ObjectStoreClient
from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage._s3 import _S3ObjectReader
from sap_cloud_sdk.object_storage._azure import _AzureObjectReader
from sap_cloud_sdk.object_storage.exceptions import ObjectOperationError

from .conftest import CONFIG, ProviderFailure, make_backend


def test_reader_supports_incremental_reads_and_closes(
    client: ObjectStoreClient, backend: Mock
) -> None:
    stream = io.BytesIO(b"payload")
    backend.get.return_value = stream
    with client.get_object("key") as reader:
        assert reader.read(2) == b"pa"
        assert reader.read(0) == b""
        assert reader.read() == b"yload"
    assert stream.closed
    reader.close()
    with pytest.raises(ValueError):
        reader.read()
    with pytest.raises(ValueError):
        reader.__enter__()


def test_late_auth_failure_is_mapped_without_reopening(
    client: ObjectStoreClient, backend: Mock
) -> None:
    stream = Mock()
    stream.read.side_effect = [b"part", ProviderFailure(_ErrorKind.AUTH_REJECTED)]
    backend.get.return_value = stream
    with client.get_object("key") as reader:
        assert reader.read(4) == b"part"
        with pytest.raises(ObjectOperationError):
            reader.read()
    backend.get.assert_called_once()
    backend.classify.assert_not_called()
    stream.close.assert_called_once()


def test_reader_remains_bound_to_original_backend_after_rotation() -> None:
    first, second = make_backend(), make_backend()
    first.get.return_value = io.BytesIO(b"old-download")
    second.head.side_effect = None
    first.head.side_effect = ProviderFailure(_ErrorKind.AUTH_REJECTED)
    client = ObjectStoreClient(lambda: CONFIG, Mock(side_effect=[first, second]))
    with client.get_object("key") as reader:
        client.head_object("key")
        assert reader.read() == b"old-download"
    second.get.assert_not_called()


@pytest.mark.parametrize("close_fails", [False, True])
def test_s3_close_releases_connection_once(close_fails: bool) -> None:
    response = Mock()
    if close_fails:
        response.close.side_effect = RuntimeError("close failed")
    reader = _S3ObjectReader(response)
    if close_fails:
        with pytest.raises(RuntimeError):
            reader.close()
    else:
        reader.close()
    reader.close()
    response.close.assert_called_once()
    response.release_conn.assert_called_once()


def test_azure_reader_drops_downloader_on_close() -> None:
    downloader = Mock()
    downloader.read.return_value = b"data"
    with _AzureObjectReader(downloader) as reader:
        assert reader.read(2) == b"data"
    with pytest.raises(ValueError):
        reader.read()
    reader.close()


def test_reader_close_failure_is_safe_sdk_error(
    client: ObjectStoreClient, backend: Mock
) -> None:
    stream = Mock()
    stream.close.side_effect = RuntimeError("fake-sensitive-message")
    backend.get.return_value = stream
    reader = client.get_object("key")
    with pytest.raises(ObjectOperationError, match="Failed to close"):
        reader.close()
    reader.close()
    stream.close.assert_called_once()
