"""Map streaming read failures without replaying an already opened download."""

from types import TracebackType
from typing import Self

from sap_cloud_sdk.object_storage._backend import _Backend
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage.exceptions import ObjectOperationError


class _ObjectReader:
    def __init__(self, reader: ObjectReader, backend: _Backend) -> None:
        self._reader = reader
        # Keep the backend alive when the facade rotates during a download.
        self._backend: _Backend | None = backend
        self._closed = False

    def read(self, size: int = -1, /) -> bytes:
        if self._closed:
            raise ValueError("I/O operation on closed object reader")
        try:
            return self._reader.read(size)
        except Exception as exception:
            raise ObjectOperationError("Failed to read object") from exception

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._reader.close()
        except Exception as exception:
            raise ObjectOperationError("Failed to close object reader") from exception
        finally:
            self._backend = None

    def __enter__(self) -> Self:
        if self._closed:
            raise ValueError("I/O operation on closed object reader")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None:
        self.close()
