"""Real-service BDD fixtures with bounded, credential-free failure simulations."""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from azure.storage.blob import ContainerClient
from dotenv import load_dotenv
from minio import Minio
from urllib3 import PoolManager, Timeout

from sap_cloud_sdk.object_storage import (
    AzureConfig,
    GcsConfig,
    ObjectStoreClient,
    S3Config,
    create_client,
)

_TEST_ROOT = "sdk-python-integration-tests/object-storage/"
_DEAD_HOST = "127.0.0.1:1"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "integration: requires external service bindings"
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "/integration/" in str(item.path):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session", autouse=True)
def integration_env() -> None:
    env_file = Path(__file__).parents[3] / ".env_integration_tests"
    if env_file.exists():
        load_dotenv(env_file)


def _cleanup_stale(client: ObjectStoreClient) -> None:
    # Preserve concurrently running scenarios; clean only this module's objects
    # that have been abandoned for more than a day.
    cutoff = datetime.now(UTC) - timedelta(days=1)
    for metadata in client.list_objects(_TEST_ROOT):
        if metadata.last_modified < cutoff:
            client.delete_object(metadata.key)


def build_live_client(provider: str) -> ObjectStoreClient:
    instance = "default" if provider == "s3" else provider
    required = {
        "s3": ("HOST", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET"),
        "azure": ("CONTAINER_NAME", "CONTAINER_URI", "SAS_TOKEN"),
        "gcs": ("BASE64ENCODEDPRIVATEKEYDATA", "PROJECTID", "BUCKET"),
    }[provider]
    prefix = f"CLOUD_SDK_CFG_OBJECTSTORE_{instance.upper()}_"
    values = {key: os.getenv(prefix + key, "") for key in required}
    if not all(values.values()):
        pytest.skip(f"No live {provider} binding configured")
    if provider == "s3":
        config = S3Config(
            values["ACCESS_KEY_ID"],
            values["SECRET_ACCESS_KEY"],
            values["BUCKET"],
            values["HOST"],
            os.getenv(prefix + "SSL_ENABLED", "true").lower() in ("false", "0"),
        )
    elif provider == "azure":
        config = AzureConfig(
            values["CONTAINER_NAME"], values["CONTAINER_URI"], values["SAS_TOKEN"]
        )
    else:
        config = GcsConfig(
            values["BASE64ENCODEDPRIVATEKEYDATA"], values["PROJECTID"], values["BUCKET"]
        )
    client = create_client(config=config)
    _cleanup_stale(client)
    return client


@pytest.fixture(scope="session", autouse=True)
def live_clients(integration_env: None) -> Iterator[dict[str, ObjectStoreClient]]:
    clients: dict[str, ObjectStoreClient] = {}
    yield clients
    for client in clients.values():
        _cleanup_stale(client)


@pytest.fixture
def failure_simulation() -> Iterator[dict[str, ObjectStoreClient]]:
    # Tune provider transports at construction, rather than replacing private
    # fields on facade instances. These endpoints use only dummy credentials.
    pool = PoolManager(retries=False, timeout=Timeout(connect=1, read=1))
    azure_constructor = ContainerClient.from_container_url

    def minio_constructor(*args, **kwargs):
        return Minio(*args, **kwargs, http_client=pool)

    def container_constructor(*args, **kwargs):
        return azure_constructor(
            *args, **kwargs, retry_total=0, connection_timeout=1, read_timeout=1
        )

    try:
        with (
            patch(
                "sap_cloud_sdk.object_storage._s3.Minio", side_effect=minio_constructor
            ),
            patch(
                "sap_cloud_sdk.object_storage._azure.ContainerClient.from_container_url",
                side_effect=container_constructor,
            ),
        ):
            yield {
                "s3": create_client(
                    config=S3Config(
                        "fake-access", "fake-secret", "bucket", _DEAD_HOST, True
                    )
                ),
                "azure": create_client(
                    config=AzureConfig(
                        "container", f"http://{_DEAD_HOST}/container", "sv=fake-sas"
                    )
                ),
            }
    finally:
        pool.clear()


@pytest.fixture
def object_prefix() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return f"{_TEST_ROOT}{timestamp}-{uuid.uuid4()}/"
