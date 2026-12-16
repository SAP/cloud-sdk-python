"""Thin Google Cloud Storage adapter using explicit service-account credentials."""

import base64
import json
from datetime import UTC, datetime
from typing import BinaryIO, cast

from google.api_core.exceptions import NotFound, Unauthenticated
from google.auth.exceptions import RefreshError
from google.cloud import storage
from google.oauth2 import service_account

from sap_cloud_sdk.object_storage._backend import _ErrorKind
from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage.config import GcsConfig
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError


class _GcsBackend:
    def __init__(self, config: GcsConfig) -> None:
        try:
            info = json.loads(
                base64.b64decode(config.base64_encoded_private_key_data, validate=True)
            )
            credentials = service_account.Credentials.from_service_account_info(info)
            self._client = storage.Client(
                project=config.project_id, credentials=credentials
            )
            self._bucket = self._client.bucket(config.bucket)
        except Exception as exception:
            raise ClientCreationError(
                "Failed to create GCS object storage client"
            ) from exception

    def put(self, name: str, stream: BinaryIO, size: int, content_type: str) -> None:
        self._bucket.blob(name).upload_from_file(
            stream, size=size, content_type=content_type
        )

    def get(self, name: str) -> ObjectReader:
        blob = self._bucket.blob(name)
        # Establish existence and pin the generation before returning a lazy reader.
        blob.reload()
        return cast(ObjectReader, blob.open("rb"))

    def delete(self, name: str) -> None:
        self._bucket.blob(name).delete()

    def list(self, prefix: str) -> list[ObjectMetadata]:
        return [
            self._metadata(blob)
            for blob in self._client.list_blobs(self._bucket, prefix=prefix)
        ]

    def head(self, name: str) -> ObjectMetadata:
        blob = self._bucket.blob(name)
        blob.reload()
        return self._metadata(blob)

    @staticmethod
    def _metadata(blob: storage.Blob) -> ObjectMetadata:
        return ObjectMetadata(
            key=blob.name or "",
            last_modified=blob.updated or datetime.min.replace(tzinfo=UTC),
            etag=(blob.etag or "").strip('"'),
            size=blob.size or 0,
            storage_class=blob.storage_class,
        )

    def classify(self, exception: Exception) -> _ErrorKind:
        if isinstance(exception, (RefreshError, Unauthenticated)):
            return _ErrorKind.AUTH_REJECTED
        if isinstance(exception, NotFound) and self._bucket.exists():
            return _ErrorKind.NOT_FOUND
        return _ErrorKind.OTHER
