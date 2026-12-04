"""Public API BDD scenarios for every configured real storage provider."""

import io
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from sap_cloud_sdk.object_storage import ObjectStoreClient
from sap_cloud_sdk.object_storage.exceptions import (
    ListObjectsError,
    ObjectNotFoundError,
    ObjectOperationError,
)

from .conftest import build_live_client

scenarios("object_storage.feature")
_T = TypeVar("_T")
_ERRORS = {
    "ObjectNotFoundError": ObjectNotFoundError,
    "ObjectOperationError": ObjectOperationError,
    "ListObjectsError": ListObjectsError,
    "ValueError": ValueError,
}


@dataclass
class ScenarioContext:
    client: ObjectStoreClient | None = None
    prefix: str = ""
    error: Exception | None = None
    live: bool = False
    created: list[str] = field(default_factory=list)

    def key(self, name: str) -> str:
        return f"{self.prefix}{name}" if name else name


@pytest.fixture
def context(object_prefix: str) -> Iterator[ScenarioContext]:
    ctx = ScenarioContext(prefix=object_prefix)
    yield ctx
    if ctx.client is not None:
        for key in ctx.created:
            ctx.client.delete_object(key)


def _client(context: ScenarioContext) -> ObjectStoreClient:
    assert context.client is not None
    return context.client


def _run(context: ScenarioContext, action: Callable[[], _T]) -> _T | None:
    context.error = None
    try:
        return action()
    except Exception as exception:
        context.error = exception
        return None


def _upload(context: ScenarioContext, name: str, action: Callable[[], None]) -> None:
    if context.live:
        # Register before upload so cleanup also covers partial-success failures.
        context.created.append(context.key(name))
        _run(context, lambda: _client(context).delete_object(context.key(name)))
        assert context.error is None
    _run(context, action)


@given(parsers.parse('a live "{provider}" object storage client'))
def live(
    context: ScenarioContext, provider: str, live_clients: dict[str, ObjectStoreClient]
) -> None:
    if provider not in live_clients:
        live_clients[provider] = build_live_client(provider)
    context.client = live_clients[provider]
    context.live = True


@given(parsers.parse('an unreachable "{provider}" object storage client'))
def unreachable(
    context: ScenarioContext,
    provider: str,
    failure_simulation: dict[str, ObjectStoreClient],
) -> None:
    context.client = failure_simulation[provider]


@when(parsers.parse('I upload "{content}" as bytes to "{name}"'))
def upload_bytes(context: ScenarioContext, content: str, name: str) -> None:
    _upload(
        context,
        name,
        lambda: _client(context).put_object_from_bytes(
            context.key(name), content.encode(), "text/plain"
        ),
    )


@when(parsers.parse('I upload a 5-byte stream to "{name}"'))
def upload_stream(context: ScenarioContext, name: str) -> None:
    _upload(
        context,
        name,
        lambda: _client(context).put_object(
            context.key(name), io.BytesIO(b"abcde"), 5, "application/octet-stream"
        ),
    )


@when(parsers.parse('I upload a temporary file to "{name}"'))
def upload_file(context: ScenarioContext, name: str, tmp_path: Path) -> None:
    source = tmp_path / "payload.txt"
    source.write_text("file-content")
    _upload(
        context,
        name,
        lambda: _client(context).put_object_from_file(
            context.key(name), str(source), "text/plain"
        ),
    )


@when(parsers.parse('I upload the missing file "{path}" to "{name}"'))
def upload_missing_file(context: ScenarioContext, path: str, name: str) -> None:
    _run(
        context,
        lambda: _client(context).put_object_from_file(
            context.key(name), path, "text/plain"
        ),
    )


@when(parsers.parse('I download the missing object "{name}"'))
def download_missing(context: ScenarioContext, name: str) -> None:
    def action() -> None:
        with _client(context).get_object(context.key(name)):
            pass

    _run(context, action)


@when("I download an object with an empty name")
def download_empty(context: ScenarioContext) -> None:
    _run(context, lambda: _client(context).get_object(""))


@when(parsers.parse('I fetch metadata for "{name}"'))
def head(context: ScenarioContext, name: str) -> None:
    _run(context, lambda: _client(context).head_object(context.key(name)))


@when(parsers.parse('I check whether "{name}" exists'))
def check_exists(context: ScenarioContext, name: str) -> None:
    _run(context, lambda: _client(context).object_exists(context.key(name)))


@when(parsers.parse('I delete "{name}"'))
def delete(context: ScenarioContext, name: str) -> None:
    _run(context, lambda: _client(context).delete_object(context.key(name)))


@when("I list the test prefix")
def list_prefix(context: ScenarioContext) -> None:
    _run(context, lambda: _client(context).list_objects(context.prefix))


@then(parsers.parse('downloading "{name}" returns "{expected}"'))
def download_matches(context: ScenarioContext, name: str, expected: str) -> None:
    def action() -> bytes:
        with _client(context).get_object(context.key(name)) as stream:
            first = stream.read(2)
            assert stream.read(0) == b""
            return first + stream.read()

    result = _run(context, action)
    assert context.error is None
    assert result == expected.encode()


@then(parsers.parse('the metadata size of "{name}" is {size:d}'))
def metadata_size(context: ScenarioContext, name: str, size: int) -> None:
    result = _run(context, lambda: _client(context).head_object(context.key(name)))
    assert context.error is None and result is not None
    assert result.size == size


@then(parsers.parse('listing the test prefix includes "{name}"'))
def list_includes(context: ScenarioContext, name: str) -> None:
    result = _run(context, lambda: _client(context).list_objects(context.prefix))
    assert context.error is None and result is not None
    assert context.key(name) in {metadata.key for metadata in result}


@then(parsers.parse('the object "{name}" exists'))
def exists(context: ScenarioContext, name: str) -> None:
    result = _run(context, lambda: _client(context).object_exists(context.key(name)))
    assert context.error is None
    assert result is True


@then(parsers.parse('the object "{name}" does not exist'))
def not_exists(context: ScenarioContext, name: str) -> None:
    result = _run(context, lambda: _client(context).object_exists(context.key(name)))
    assert context.error is None
    assert result is False


@then(parsers.parse('the operation fails with "{error_name}"'))
def fails_with(context: ScenarioContext, error_name: str) -> None:
    assert isinstance(context.error, _ERRORS[error_name])


@then("no error is raised")
def no_error(context: ScenarioContext) -> None:
    assert context.error is None
