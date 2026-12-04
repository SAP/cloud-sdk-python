"""Public contract for managed binary readers returned by object storage."""

from types import TracebackType
from typing import Protocol, Self


class ObjectReader(Protocol):
    """Binary object reader; use a context manager or close it after reading."""

    def read(self, size: int = -1, /) -> bytes: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None: ...
