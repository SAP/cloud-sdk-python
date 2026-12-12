"""Credential rotation, concurrent rejection, and safe upload replay."""

import io
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest

from sap_cloud_sdk.object_storage import ObjectStoreClient, S3Config
from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage.exceptions import (
    ClientCreationError,
    ConfigError,
    ObjectOperationError,
)

from .conftest import CONFIG, ProviderFailure, make_backend


class RotatingFactory:
    def __init__(self) -> None:
        self.changed = False
        self.calls = 0
        self.error: Exception | None = None
        self.events: list[str] = []

    def has_changed(self) -> bool:
        self.events.append("check")
        changed, self.changed = self.changed, False
        return changed

    def __call__(self) -> S3Config:
        self.events.append("load")
        self.calls += 1
        if self.error is not None:
            raise self.error
        return CONFIG


def test_baseline_is_recorded_before_initial_read() -> None:
    factory = RotatingFactory()
    ObjectStoreClient(factory, lambda config: make_backend())
    assert factory.events == ["check", "load"]


def test_proactive_rotation_rebuilds_before_io() -> None:
    factory = RotatingFactory()
    first, second = make_backend(), make_backend()
    builder = Mock(side_effect=[first, second])
    client = ObjectStoreClient(factory, builder)
    factory.changed = True
    client.head_object("key")
    first.head.assert_not_called()
    second.head.assert_called_once()
    assert factory.calls == 2


def test_unchanged_binding_reuses_backend() -> None:
    factory = RotatingFactory()
    backend = make_backend()
    client = ObjectStoreClient(factory, lambda config: backend)
    client.head_object("key")
    client.head_object("key")
    assert factory.calls == 1


@pytest.mark.parametrize("error", [ConfigError("missing"), RuntimeError("load failed")])
def test_failed_load_stays_closed_after_change_is_consumed(error: Exception) -> None:
    factory = RotatingFactory()
    first, second = make_backend(), make_backend()
    client = ObjectStoreClient(factory, Mock(side_effect=[first, second]))
    factory.changed = True
    factory.error = error
    for _ in range(2):
        with pytest.raises(ConfigError):
            client.head_object("key")
    first.head.assert_not_called()
    factory.error = None
    client.head_object("key")
    second.head.assert_called_once()


def test_failed_backend_creation_does_not_reuse_old_backend() -> None:
    factory = RotatingFactory()
    first, second = make_backend(), make_backend()
    builder = Mock(side_effect=[first, ClientCreationError("failed"), second])
    client = ObjectStoreClient(factory, builder)
    factory.changed = True
    with pytest.raises(ClientCreationError):
        client.object_exists("key")
    client.object_exists("key")
    first.head.assert_not_called()
    second.head.assert_called_once()


def test_concurrent_rejections_share_one_rebuild() -> None:
    factory = RotatingFactory()
    first, second = make_backend(), make_backend()
    barrier = Barrier(4)

    def reject(name: str) -> None:
        barrier.wait(timeout=5)
        raise ProviderFailure(_ErrorKind.AUTH_REJECTED)

    first.head.side_effect = reject
    builder = Mock(side_effect=[first, second])
    client = ObjectStoreClient(factory, builder)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(client.head_object, ["key"] * 4))
    assert len(results) == 4
    assert builder.call_count == 2
    assert factory.calls == 2


def test_retry_occurs_once_and_next_call_refreshes_rejected_backend() -> None:
    factory = RotatingFactory()
    first, second, third = make_backend(), make_backend(), make_backend()
    first.head.side_effect = ProviderFailure(_ErrorKind.AUTH_REJECTED)
    second.head.side_effect = ProviderFailure(_ErrorKind.AUTH_REJECTED)
    client = ObjectStoreClient(factory, Mock(side_effect=[first, second, third]))
    with pytest.raises(ObjectOperationError):
        client.head_object("key")
    assert factory.calls == 2
    client.head_object("key")
    third.head.assert_called_once()


def test_error_is_classified_by_backend_that_produced_it() -> None:
    factory = RotatingFactory()
    first, second = make_backend(), make_backend()
    second.classify.return_value = _ErrorKind.NOT_FOUND
    second.classify.side_effect = None
    client = ObjectStoreClient(factory, Mock(side_effect=[first, second]))

    def fail_after_rotation(name: str) -> None:
        factory.changed = True
        client.head_object("other")
        raise ProviderFailure(_ErrorKind.OTHER)

    first.head.side_effect = fail_after_rotation
    with pytest.raises(ObjectOperationError):
        client.object_exists("key")
    first.classify.assert_called_once()
    second.classify.assert_not_called()


@pytest.mark.parametrize("mode", ["stream", "bytes", "file"])
def test_upload_retry_replays_original_payload(mode: str, tmp_path) -> None:
    first, second = make_backend(), make_backend()
    payloads: list[bytes] = []

    def reject(name, stream, size, content_type) -> None:
        assert stream.read(2) == b"pa"
        raise ProviderFailure(_ErrorKind.AUTH_REJECTED)

    first.put.side_effect = reject
    second.put.side_effect = lambda name, stream, size, content_type: payloads.append(
        stream.read(size)
    )
    client = ObjectStoreClient(lambda: CONFIG, Mock(side_effect=[first, second]))
    if mode == "stream":
        stream = io.BytesIO(b"prefixpayload")
        stream.seek(6)
        client.put_object("key", stream, 7, "text/plain")
        assert not stream.closed
    elif mode == "bytes":
        client.put_object_from_bytes("key", b"payload", "text/plain")
    else:
        path = tmp_path / "payload"
        path.write_bytes(b"payload")
        client.put_object_from_file("key", str(path), "text/plain")
    assert payloads == [b"payload"]


@pytest.mark.parametrize("failure", ["tell", "seek"])
def test_unreplayable_stream_is_never_retried(failure: str) -> None:
    class Stream(io.BytesIO):
        def tell(self) -> int:
            if failure == "tell":
                raise io.UnsupportedOperation("tell")
            return super().tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            raise io.UnsupportedOperation("seek")

    first, second = make_backend(), make_backend()
    first.put.side_effect = ProviderFailure(_ErrorKind.AUTH_REJECTED)
    client = ObjectStoreClient(lambda: CONFIG, Mock(side_effect=[first, second]))
    with pytest.raises(ObjectOperationError):
        client.put_object("key", Stream(b"payload"), 7, "text/plain")
    second.put.assert_not_called()


def test_failed_reactive_rebuild_propagates_config_error() -> None:
    factory = RotatingFactory()
    backend = make_backend()
    backend.head.side_effect = ProviderFailure(_ErrorKind.AUTH_REJECTED)
    client = ObjectStoreClient(factory, lambda config: backend)
    factory.error = ConfigError("missing credentials")
    with pytest.raises(ConfigError):
        client.head_object("key")
    with pytest.raises(ConfigError):
        client.head_object("key")
    backend.head.assert_called_once()


def test_watch_failure_blocks_io_and_requires_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = RotatingFactory()
    backend = make_backend()
    client = ObjectStoreClient(factory, lambda config: backend)
    original = factory.has_changed
    monkeypatch.setattr(
        factory, "has_changed", Mock(side_effect=PermissionError("denied"))
    )
    with pytest.raises(ConfigError):
        client.head_object("key")
    backend.head.assert_not_called()
    monkeypatch.setattr(factory, "has_changed", original)
    client.head_object("key")
    assert factory.calls == 2


def test_backend_builder_failure_becomes_creation_error() -> None:
    with pytest.raises(ClientCreationError):
        ObjectStoreClient(
            lambda: CONFIG, Mock(side_effect=RuntimeError("fake-sensitive-message"))
        )
