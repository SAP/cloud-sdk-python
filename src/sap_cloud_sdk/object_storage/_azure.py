"""Thin Azure Blob Storage adapter using a container-scoped SAS token."""

from datetime import UTC, datetime
from types import TracebackType
from typing import BinaryIO, Self

from azure.core.exceptions import ClientAuthenticationError, ResourceNotFoundError
from azure.storage.blob import (
    BlobProperties,
    ContainerClient,
    ContentSettings,
    StorageStreamDownloader,
)

from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage.config import AzureConfig
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError


class _AzureObjectReader:
    def __init__(self, downloader: StorageStreamDownloader[bytes]) -> None:
        self._downloader: StorageStreamDownloader[bytes] | None = downloader

    def read(self, size: int = -1, /) -> bytes:
        if self._downloader is None:
            raise ValueError("I/O operation on closed object reader")
        return self._downloader.read(size)

    def close(self) -> None:
        # The downloader has no close method; drop its buffered state.
        self._downloader = None

    def __enter__(self) -> Self:
        if self._downloader is None:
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


class _AzureBackend:
    def __init__(self, config: AzureConfig) -> None:
        try:
            self._container = ContainerClient.from_container_url(
                config.container_uri, credential=config.sas_token
            )
        except Exception as exception:
            raise ClientCreationError(
                "Failed to create Azure object storage client"
            ) from exception

    def put(self, name: str, stream: BinaryIO, size: int, content_type: str) -> None:
        self._container.get_blob_client(name).upload_blob(
            stream,
            length=size,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
        )

    def get(self, name: str) -> ObjectReader:
        return _AzureObjectReader(self._container.get_blob_client(name).download_blob())

    def delete(self, name: str) -> None:
        self._container.get_blob_client(name).delete_blob()

    def list(self, prefix: str) -> list[ObjectMetadata]:
        return [
            self._metadata(blob)
            for blob in self._container.list_blobs(name_starts_with=prefix)
        ]

    def head(self, name: str) -> ObjectMetadata:
        return self._metadata(
            self._container.get_blob_client(name).get_blob_properties()
        )

    @staticmethod
    def _metadata(blob: BlobProperties) -> ObjectMetadata:
        return ObjectMetadata(
            key=blob.name,
            last_modified=blob.last_modified or datetime.min.replace(tzinfo=UTC),
            etag=(blob.etag or "").strip('"'),
            size=blob.size or 0,
            storage_class=str(blob.blob_tier) if blob.blob_tier else None,
        )

    def classify(self, exception: Exception) -> _ErrorKind:
        if isinstance(exception, ClientAuthenticationError):
            return _ErrorKind.AUTH_REJECTED
        if (
            isinstance(exception, ResourceNotFoundError)
            and getattr(exception, "error_code", None) == "BlobNotFound"
        ):
            return _ErrorKind.NOT_FOUND
        return _ErrorKind.OTHER
