"""Portable facade contract, including telemetry and stream ownership."""

import io
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from sap_cloud_sdk.object_storage import ObjectStoreClient
from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage.exceptions import (
    ListObjectsError,
    ObjectNotFoundError,
    ObjectOperationError,
)

from .conftest import ProviderFailure


@pytest.mark.parametrize(
    "method,args,operation",
    [
        ("head_object", ("key",), "head"),
        ("list_objects", ("",), "list"),
        ("delete_object", ("key",), "delete"),
        ("object_exists", ("key",), "head"),
    ],
)
def test_operations_forward_once(
    client: ObjectStoreClient, backend: Mock, method: str, args: tuple, operation: str
) -> None:
    getattr(client, method)(*args)
    getattr(backend, operation).assert_called_once_with(*args)


@pytest.mark.parametrize(
    "method,args",
    [
        ("head_object", ("",)),
        ("get_object", (None,)),
        ("delete_object", (1,)),
        ("object_exists", ("",)),
        ("list_objects", (None,)),
        ("put_object_from_bytes", ("key", "text", "text/plain")),
        ("put_object_from_bytes", ("key", b"data", "")),
        ("put_object", ("key", object(), 4, "text/plain")),
        ("put_object", ("key", io.BytesIO(), -1, "text/plain")),
        ("put_object", ("key", io.BytesIO(), True, "text/plain")),
        ("put_object_from_file", ("key", "", "text/plain")),
    ],
)
def test_invalid_inputs_raise_before_backend_io(
    client: ObjectStoreClient, backend: Mock, method: str, args: tuple
) -> None:
    with pytest.raises(ValueError):
        getattr(client, method)(*args)
    assert backend.mock_calls == []


@pytest.mark.parametrize(
    "method,operation,expected",
    [
        ("get_object", "get", ObjectNotFoundError),
        ("head_object", "head", ObjectNotFoundError),
        ("list_objects", "list", ListObjectsError),
    ],
)
def test_not_found_mapping(
    client: ObjectStoreClient,
    backend: Mock,
    method: str,
    operation: str,
    expected: type[Exception],
) -> None:
    getattr(backend, operation).side_effect = ProviderFailure(_ErrorKind.NOT_FOUND)
    with pytest.raises(expected):
        getattr(client, method)("key")


@pytest.mark.parametrize("kind", [_ErrorKind.NOT_FOUND, _ErrorKind.OTHER])
def test_exists_only_returns_false_for_absence(
    client: ObjectStoreClient, backend: Mock, kind: _ErrorKind
) -> None:
    backend.head.side_effect = ProviderFailure(kind)
    if kind is _ErrorKind.NOT_FOUND:
        assert client.object_exists("key") is False
    else:
        with pytest.raises(ObjectOperationError):
            client.object_exists("key")


def test_missing_delete_is_success(client: ObjectStoreClient, backend: Mock) -> None:
    backend.delete.side_effect = ProviderFailure(_ErrorKind.NOT_FOUND)
    client.delete_object("key")


def test_classifier_failure_is_operation_error(
    client: ObjectStoreClient, backend: Mock
) -> None:
    backend.head.side_effect = ProviderFailure(_ErrorKind.NOT_FOUND)
    backend.classify.side_effect = RuntimeError("classification failed")
    with pytest.raises(ObjectOperationError) as error:
        client.object_exists("key")
    assert type(error.value) is ObjectOperationError


@pytest.mark.parametrize("exists", [True, False])
def test_exists_records_one_success_metric(
    client: ObjectStoreClient, backend: Mock, exists: bool
) -> None:
    if not exists:
        backend.head.side_effect = ProviderFailure(_ErrorKind.NOT_FOUND)
    with (
        patch(
            "sap_cloud_sdk.core.telemetry.metrics_decorator.record_request_metric"
        ) as success,
        patch(
            "sap_cloud_sdk.core.telemetry.metrics_decorator.record_error_metric"
        ) as failure,
    ):
        assert client.object_exists("key") is exists
    success.assert_called_once()
    failure.assert_not_called()


def test_upload_wrappers_use_one_path_and_one_metric(
    client: ObjectStoreClient, backend: Mock, tmp_path: Path
) -> None:
    path = tmp_path / "payload"
    path.write_bytes(b"data")
    payloads = []
    backend.put.side_effect = lambda name, stream, size, content_type: payloads.append(
        stream.read(size)
    )
    with patch(
        "sap_cloud_sdk.core.telemetry.metrics_decorator.record_request_metric"
    ) as metric:
        client.put_object_from_bytes("key", b"data", "text/plain")
        client.put_object_from_file("key", str(path), "text/plain")
        stream = io.BytesIO(b"data")
        client.put_object("key", stream, 4, "text/plain")
    assert payloads == [b"data"] * 3
    assert metric.call_count == 3
    assert stream.closed is False
    assert backend.put.call_args_list[0].args[1].closed
    assert backend.put.call_args_list[1].args[1].closed


def test_missing_local_file_is_operation_error(
    client: ObjectStoreClient, backend: Mock, tmp_path: Path
) -> None:
    with pytest.raises(ObjectOperationError):
        client.put_object_from_file("key", str(tmp_path / "missing"), "text/plain")
    backend.put.assert_not_called()


def test_operation_error_message_does_not_include_provider_message(
    client: ObjectStoreClient, backend: Mock
) -> None:
    backend.head.side_effect = ProviderFailure(_ErrorKind.OTHER)
    with pytest.raises(ObjectOperationError) as error:
        client.head_object("fake-private-key-name")
    assert "fake-sensitive-message" not in str(error.value)
    assert "fake-private-key-name" not in str(error.value)


def test_empty_upload_is_valid(client: ObjectStoreClient, backend: Mock) -> None:
    client.put_object_from_bytes("key", b"", "application/octet-stream")
    assert backend.put.call_args.args[2] == 0


def test_failed_upload_records_one_error_metric(
    client: ObjectStoreClient, backend: Mock
) -> None:
    backend.put.side_effect = ProviderFailure(_ErrorKind.OTHER)
    with (
        patch(
            "sap_cloud_sdk.core.telemetry.metrics_decorator.record_request_metric"
        ) as success,
        patch(
            "sap_cloud_sdk.core.telemetry.metrics_decorator.record_error_metric"
        ) as failure,
    ):
        with pytest.raises(ObjectOperationError):
            client.put_object_from_bytes("key", b"data", "text/plain")
    success.assert_not_called()
    failure.assert_called_once()
