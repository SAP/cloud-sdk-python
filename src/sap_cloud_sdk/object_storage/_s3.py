"""Thin S3-compatible provider adapter backed by MinIO."""

from datetime import UTC, datetime
from types import TracebackType
from typing import BinaryIO, Self

from minio import Minio
from minio.datatypes import Object
from minio.error import S3Error
from urllib3.response import BaseHTTPResponse

from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage.config import S3Config
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError

_AUTH_CODES = frozenset({"InvalidAccessKeyId", "SignatureDoesNotMatch"})
_MISSING_CODES = frozenset({"NoSuchKey", "NoSuchObject"})


class _S3ObjectReader:
    def __init__(self, response: BaseHTTPResponse) -> None:
        self._response = response
        self._closed = False

    def read(self, size: int = -1, /) -> bytes:
        if self._closed:
            raise ValueError("I/O operation on closed object reader")
        return self._response.read(None if size < 0 else size)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._response.close()
        finally:
            self._response.release_conn()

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


class _S3Backend:
    def __init__(self, config: S3Config) -> None:
        self._bucket = config.bucket
        host = config.host
        if host.startswith("s3-") and host.endswith(".amazonaws.com"):
            host = host.replace("s3-", "s3.", 1)
        try:
            self._client = Minio(
                host,
                access_key=config.access_key_id,
                secret_key=config.secret_access_key,
                secure=not config.disable_ssl,
            )
        except Exception as exception:
            raise ClientCreationError(
                "Failed to create S3 object storage client"
            ) from exception

    def put(self, name: str, stream: BinaryIO, size: int, content_type: str) -> None:
        self._client.put_object(
            self._bucket, name, stream, size, content_type=content_type
        )

    def get(self, name: str) -> ObjectReader:
        return _S3ObjectReader(self._client.get_object(self._bucket, name))

    def delete(self, name: str) -> None:
        self._client.remove_object(self._bucket, name)

    def list(self, prefix: str) -> list[ObjectMetadata]:
        return [
            self._metadata(obj)
            for obj in self._client.list_objects(
                self._bucket, prefix=prefix, recursive=True
            )
        ]

    def head(self, name: str) -> ObjectMetadata:
        return self._metadata(self._client.stat_object(self._bucket, name))

    @staticmethod
    def _metadata(obj: Object) -> ObjectMetadata:
        return ObjectMetadata(
            key=obj.object_name or "",
            last_modified=obj.last_modified or datetime.min.replace(tzinfo=UTC),
            etag=(obj.etag or "").strip('"'),
            size=obj.size or 0,
            storage_class=obj.storage_class,
            owner=obj.owner_name,
        )

    def classify(self, exception: Exception) -> _ErrorKind:
        if isinstance(exception, S3Error):
            if exception.code in _AUTH_CODES:
                return _ErrorKind.AUTH_REJECTED
            if exception.code in _MISSING_CODES:
                return _ErrorKind.NOT_FOUND
        return _ErrorKind.OTHER
