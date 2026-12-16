"""Portable object storage operations for S3, Azure Blob Storage, and GCS."""

import io
import os
import threading
from typing import BinaryIO, Callable, TypeVar, final

from sap_cloud_sdk.core.telemetry import Module, Operation, record_metrics
from sap_cloud_sdk.object_storage._backend import _Backend, _ErrorKind
from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage._reader import _ObjectReader
from sap_cloud_sdk.object_storage._validation import (
    validate_object_name,
    validate_prefix,
    validate_put_from_bytes,
    validate_put_from_file,
    validate_put_object,
)
from sap_cloud_sdk.object_storage.config import _ProviderConfig, _validate_config
from sap_cloud_sdk.object_storage.exceptions import (
    ClientCreationError,
    ConfigError,
    ListObjectsError,
    ObjectNotFoundError,
    ObjectOperationError,
)

_T = TypeVar("_T")


@final
class ObjectStoreClient:
    """Upload, download, inspect, list, and delete objects across providers.

    Use create_client() to configure the client from a service binding or an
    explicit S3Config, AzureConfig, or GcsConfig. Downloads return managed readers
    that must be closed explicitly or used with a context manager.

    Credential rejection triggers at most one SDK-level retry. Stream uploads
    can be retried only if they can be rewound. Downloads are retried while opening
    the reader, never after it has been returned. Provider SDKs may also apply
    their own transport retries.
    """

    def __init__(
        self,
        config_factory: Callable[[], _ProviderConfig],
        backend_builder: Callable[[_ProviderConfig], _Backend],
    ) -> None:
        """Use create_client() to construct a configured client."""
        self._config_factory = config_factory
        self._backend_builder = backend_builder
        self._lock = threading.Lock()
        self._generation = 0
        self._needs_refresh = True
        with self._lock:
            self._check_changed()
            self._rebuild()

    def _check_changed(self) -> bool:
        has_changed = getattr(self._config_factory, "has_changed", None)
        try:
            return bool(has_changed()) if callable(has_changed) else False
        except ConfigError:
            self._needs_refresh = True
            raise
        except Exception as exception:
            self._needs_refresh = True
            raise ConfigError("Failed to check object storage binding") from exception

    def _rebuild(self) -> None:
        """Build then publish a backend; caller holds the lock."""
        self._needs_refresh = True
        try:
            config = self._config_factory()
            _validate_config(config)
        except (ConfigError, ClientCreationError):
            raise
        except Exception as exception:
            raise ConfigError(
                "Failed to load object storage configuration"
            ) from exception
        try:
            backend = self._backend_builder(config)
        except (ConfigError, ClientCreationError):
            raise
        except Exception as exception:
            raise ClientCreationError(
                "Failed to create object storage backend"
            ) from exception
        self._backend = backend
        self._generation += 1
        self._needs_refresh = False

    def _snapshot(self) -> tuple[_Backend, int]:
        with self._lock:
            if self._check_changed() or self._needs_refresh:
                self._rebuild()
            return self._backend, self._generation

    @staticmethod
    def _classify(backend: _Backend, exception: Exception) -> _ErrorKind:
        try:
            return backend.classify(exception)
        except Exception:
            return _ErrorKind.OTHER

    def _execute(
        self,
        operation: Callable[[_Backend], _T],
        *,
        message: str,
        missing_ok: bool = False,
        not_found: bool = False,
        listing: bool = False,
        prepare_retry: Callable[[], bool] | None = None,
    ) -> _T | None:
        backend, generation = self._snapshot()
        for attempt in range(2):
            try:
                return operation(backend)
            except Exception as exception:
                kind = self._classify(backend, exception)
                if kind is _ErrorKind.AUTH_REJECTED and attempt == 0:
                    with self._lock:
                        changed = self._check_changed()
                        if (
                            changed
                            or self._needs_refresh
                            or generation == self._generation
                        ):
                            self._rebuild()
                        backend, generation = self._backend, self._generation
                    if prepare_retry is None or prepare_retry():
                        continue
                elif kind is _ErrorKind.AUTH_REJECTED:
                    with self._lock:
                        if generation == self._generation:
                            self._needs_refresh = True
                if kind is _ErrorKind.NOT_FOUND:
                    if missing_ok:
                        return None
                    if not_found:
                        raise ObjectNotFoundError("Object not found") from exception
                error_type = ListObjectsError if listing else ObjectOperationError
                raise error_type(message) from exception
        raise AssertionError("Unreachable execution state")

    def _put(self, name: str, stream: BinaryIO, size: int, content_type: str) -> None:
        try:
            position = stream.tell()
        except Exception:
            position = None

        def rewind() -> bool:
            if position is None:
                return False
            try:
                stream.seek(position)
                return stream.tell() == position
            except Exception:
                return False

        self._execute(
            lambda backend: backend.put(name, stream, size, content_type),
            message="Failed to upload object",
            prepare_retry=rewind,
        )

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_PUT_OBJECT_FROM_BYTES)
    def put_object_from_bytes(self, name: str, data: bytes, content_type: str) -> None:
        """Upload bytes, replacing an existing object with the same key.

        Args:
            name: Non-empty object key.
            data: Bytes to upload, including an empty byte string.
            content_type: Non-empty MIME type.

        Raises:
            ValueError: If operation arguments are invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectOperationError: If the upload fails.
        """
        validate_put_from_bytes(name, data, content_type)
        with io.BytesIO(data) as stream:
            self._put(name, stream, len(data), content_type)

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_PUT_OBJECT)
    def put_object(
        self, name: str, stream: BinaryIO, size: int, content_type: str
    ) -> None:
        """Upload size bytes from the current position; the caller owns the stream.

        Args:
            name: Non-empty object key.
            stream: Readable binary stream. Retry requires a restorable position.
            size: Non-negative number of bytes to upload.
            content_type: Non-empty MIME type.

        Raises:
            ValueError: If operation arguments are invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectOperationError: If the upload fails.
        """
        validate_put_object(name, stream, size, content_type)
        self._put(name, stream, size, content_type)

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_PUT_OBJECT_FROM_FILE)
    def put_object_from_file(
        self, name: str, file_path: str, content_type: str
    ) -> None:
        """Upload a local file and close it, including on failure.

        Args:
            name: Non-empty object key.
            file_path: Local binary file to open and upload.
            content_type: Non-empty MIME type.

        Raises:
            ValueError: If operation arguments are invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectOperationError: If opening the file or uploading fails.
        """
        validate_put_from_file(name, file_path, content_type)
        try:
            with open(file_path, "rb") as stream:
                self._put(name, stream, os.fstat(stream.fileno()).st_size, content_type)
        except OSError as exception:
            raise ObjectOperationError("Failed to open upload file") from exception

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_GET_OBJECT)
    def get_object(self, name: str) -> ObjectReader:
        """Open a managed binary reader; retries stop when the reader is returned.

        Args:
            name: Non-empty object key.

        Returns:
            A reader to close explicitly or use with a context manager.

        Raises:
            ValueError: If name is invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectNotFoundError: If the object is absent in available storage.
            ObjectOperationError: If the download cannot be opened.
        """
        validate_object_name(name)

        def get(backend: _Backend) -> ObjectReader:
            return _ObjectReader(backend.get(name), backend)

        result = self._execute(get, message="Failed to download object", not_found=True)
        assert result is not None
        return result

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_DELETE_OBJECT)
    def delete_object(self, name: str) -> None:
        """Delete an object; absence is successful, unavailable storage is an error.

        Args:
            name: Non-empty object key.

        Raises:
            ValueError: If name is invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectOperationError: If deletion fails.
        """
        validate_object_name(name)
        self._execute(
            lambda backend: backend.delete(name),
            message="Failed to delete object",
            missing_ok=True,
        )

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_LIST_OBJECTS)
    def list_objects(self, prefix: str) -> list[ObjectMetadata]:
        """Return all objects whose keys start with prefix, including nested keys.

        Args:
            prefix: Key prefix; an empty string selects every object.

        Returns:
            Fully materialized object metadata, with pagination handled internally.

        Raises:
            ValueError: If prefix is not a string.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ListObjectsError: If any listing page fails.
        """
        validate_prefix(prefix)
        result = self._execute(
            lambda backend: backend.list(prefix),
            message="Failed to list objects",
            listing=True,
        )
        assert result is not None
        return result

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_HEAD_OBJECT)
    def head_object(self, name: str) -> ObjectMetadata:
        """Return metadata without downloading the object body.

        Args:
            name: Non-empty object key.

        Returns:
            Metadata for the requested object.

        Raises:
            ValueError: If name is invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectNotFoundError: If the object is absent in available storage.
            ObjectOperationError: If the metadata request fails.
        """
        validate_object_name(name)
        result = self._execute(
            lambda backend: backend.head(name),
            message="Failed to get object metadata",
            not_found=True,
        )
        assert result is not None
        return result

    @record_metrics(Module.OBJECTSTORE, Operation.OBJECTSTORE_OBJECT_EXISTS)
    def object_exists(self, name: str) -> bool:
        """Return False only for a confirmed missing object; other failures raise.

        Args:
            name: Non-empty object key.

        Returns:
            Whether the object exists in available storage.

        Raises:
            ValueError: If name is invalid.
            ConfigError: If binding refresh fails.
            ClientCreationError: If backend rebuilding fails.
            ObjectOperationError: If existence cannot be established.
        """
        validate_object_name(name)
        return (
            self._execute(
                lambda backend: backend.head(name),
                message="Failed to check object existence",
                missing_ok=True,
            )
            is not None
        )
