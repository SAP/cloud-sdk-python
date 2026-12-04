"""Portable object storage with private S3, Azure and GCS provider backends.

Use create_client(instance=...) to load a BTP binding, or pass an explicit config.
All providers return the concrete ObjectStoreClient.
"""

from sap_cloud_sdk.object_storage._client import ObjectStoreClient
from sap_cloud_sdk.object_storage._factory import create_client
from sap_cloud_sdk.object_storage._models import ObjectMetadata
from sap_cloud_sdk.object_storage._protocol import ObjectReader
from sap_cloud_sdk.object_storage.config import AzureConfig, GcsConfig, S3Config
from sap_cloud_sdk.object_storage.exceptions import (
    ClientCreationError,
    ConfigError,
    ListObjectsError,
    ObjectNotFoundError,
    ObjectOperationError,
    ObjectStoreError,
)

__all__ = [
    "ObjectStoreClient",
    "ObjectReader",
    "S3Config",
    "AzureConfig",
    "GcsConfig",
    "ObjectMetadata",
    "create_client",
    "ObjectStoreError",
    "ConfigError",
    "ClientCreationError",
    "ObjectOperationError",
    "ObjectNotFoundError",
    "ListObjectsError",
]
