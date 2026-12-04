"""Private provider contract for the rotation-aware object storage facade.

Backends wrap provider SDK operations only. Public validation, metrics, retry,
rotation and exception mapping belong to ObjectStoreClient. Future optional
capabilities must use that executor, and uploads must use its shared put path.
"""

from enum import Enum, auto
from typing import BinaryIO, Protocol

from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader


class _ErrorKind(Enum):
    AUTH_REJECTED = auto()
    NOT_FOUND = auto()
    OTHER = auto()


class _Backend(Protocol):
    def put(
        self, name: str, stream: BinaryIO, size: int, content_type: str
    ) -> None: ...
    def get(self, name: str) -> ObjectReader: ...
    def delete(self, name: str) -> None: ...
    def list(self, prefix: str) -> list[ObjectMetadata]: ...
    def head(self, name: str) -> ObjectMetadata: ...
    def classify(self, exception: Exception) -> _ErrorKind: ...
