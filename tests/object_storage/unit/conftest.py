"""Facade fixtures with a typed provider contract and controllable errors."""

from datetime import UTC, datetime
from unittest.mock import Mock, create_autospec

import pytest

from sap_cloud_sdk.object_storage import ObjectStoreClient, S3Config, create_client
from sap_cloud_sdk.object_storage._backend import _Backend, _ErrorKind

CONFIG = S3Config("fake-access", "fake-secret", "bucket", "example.invalid")


class ProviderFailure(Exception):
    def __init__(self, kind: _ErrorKind) -> None:
        self.kind = kind
        super().__init__("provider failure with fake-sensitive-message")


def make_backend() -> Mock:
    from sap_cloud_sdk.object_storage import ObjectMetadata

    backend = create_autospec(_Backend, instance=True)
    backend.head.return_value = ObjectMetadata(
        "key", datetime(2026, 1, 1, tzinfo=UTC), "etag", 4
    )
    backend.list.return_value = [backend.head.return_value]
    backend.classify.side_effect = lambda error: (
        error.kind if isinstance(error, ProviderFailure) else _ErrorKind.OTHER
    )
    return backend


@pytest.fixture
def backend() -> Mock:
    return make_backend()


@pytest.fixture
def client(backend: Mock, monkeypatch: pytest.MonkeyPatch) -> ObjectStoreClient:
    monkeypatch.setattr(
        "sap_cloud_sdk.object_storage._factory._build_backend", lambda config: backend
    )
    return create_client(config=CONFIG)
