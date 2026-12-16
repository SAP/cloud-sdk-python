"""Public facade construction, config validation, typing and lazy imports."""

import subprocess
import sys
from unittest.mock import Mock, create_autospec, patch

import pytest

import sap_cloud_sdk.object_storage as object_storage
from sap_cloud_sdk.object_storage import (
    AzureConfig,
    GcsConfig,
    ObjectStoreClient,
    S3Config,
    create_client,
)
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError, ConfigError
from sap_cloud_sdk.object_storage.config import S3BindingData

from .conftest import CONFIG, make_backend


@pytest.mark.parametrize(
    "config",
    [
        CONFIG,
        AzureConfig("container", "https://example.invalid/container", "fake-sas"),
        GcsConfig("fake-base64", "project", "bucket"),
    ],
)
def test_explicit_config_returns_same_concrete_facade_without_discovery(config) -> None:
    with (
        patch("sap_cloud_sdk.object_storage._factory.ConfigFactory") as discovery,
        patch("sap_cloud_sdk.object_storage._factory.read_binding_keys") as read,
        patch(
            "sap_cloud_sdk.object_storage._factory._build_backend",
            return_value=make_backend(),
        ) as builder,
    ):
        client = create_client(instance="ignored/invalid", config=config)
    assert type(client) is ObjectStoreClient
    discovery.assert_not_called()
    read.assert_not_called()
    builder.assert_called_once_with(config)


def test_default_instance_and_rotation_factory_are_preserved() -> None:
    factory = Mock(return_value=CONFIG)
    factory.has_changed.return_value = False
    with (
        patch(
            "sap_cloud_sdk.object_storage._factory.ConfigFactory",
            return_value=factory,
        ) as ctor,
        patch(
            "sap_cloud_sdk.object_storage._factory.read_binding_keys",
            return_value={"access_key_id", "secret_access_key", "host", "bucket"},
        ),
        patch(
            "sap_cloud_sdk.object_storage._factory._build_backend",
            return_value=make_backend(),
        ),
    ):
        client = create_client()
        client.head_object("key")
    ctor.assert_called_once()
    assert ctor.call_args.kwargs["module"] == "objectstore"
    assert ctor.call_args.kwargs["instance"] == "default"
    assert ctor.call_args.kwargs["binding_cls"] is S3BindingData
    assert factory.has_changed.call_count == 2


@pytest.mark.parametrize(
    "config",
    [
        S3Config("", "fake-secret", "bucket", "example.invalid"),
        S3Config("fake-access", " ", "bucket", "example.invalid"),
        AzureConfig("container", "https://example.invalid/container", ""),
        AzureConfig("container", "https://example.invalid/other-container", "fake-sas"),
        AzureConfig(
            "container", "https://example.invalid/container?sig=fake-secret", "fake-sas"
        ),
        AzureConfig(
            "container",
            "https://user:fake-secret@example.invalid/container",
            "fake-sas",
        ),
        GcsConfig("fake-base64", "", "bucket"),
    ],
)
def test_invalid_explicit_credentials_fail_before_sdk_creation(config) -> None:
    with patch("sap_cloud_sdk.object_storage._factory._build_backend") as builder:
        with pytest.raises(ConfigError):
            create_client(config=config)
    builder.assert_not_called()


def test_unsupported_config_is_client_creation_error() -> None:
    with pytest.raises(ClientCreationError):
        create_client(config=object())  # ty: ignore[invalid-argument-type]


def test_public_exports_and_autospec_have_concrete_client_contract() -> None:
    assert all(hasattr(object_storage, name) for name in object_storage.__all__)
    fake = create_autospec(ObjectStoreClient, instance=True)
    fake.put_object_from_bytes("key", b"data", "text/plain")
    with pytest.raises(TypeError):
        fake.put_object_from_bytes("key", b"data")


@pytest.mark.parametrize("provider", ["s3", "azure", "gcs"])
def test_only_selected_provider_sdk_is_imported(provider: str) -> None:
    script = """
import base64, sys
from unittest.mock import patch
from sap_cloud_sdk.object_storage import create_client, S3Config, AzureConfig, GcsConfig
assert not any(name in sys.modules for name in ("minio", "azure.storage.blob", "google.cloud.storage"))
provider = sys.argv[1]
if provider == "s3":
    with patch("sap_cloud_sdk.object_storage._s3.Minio"):
        create_client(config=S3Config("fake-access", "fake-secret", "bucket", "example.invalid"))
elif provider == "azure":
    with patch("sap_cloud_sdk.object_storage._azure.ContainerClient.from_container_url"):
        create_client(config=AzureConfig("container", "https://example.invalid/container", "fake-sas"))
else:
    with patch("sap_cloud_sdk.object_storage._gcs.service_account.Credentials.from_service_account_info"), patch("sap_cloud_sdk.object_storage._gcs.storage.Client"):
        create_client(config=GcsConfig(base64.b64encode(b"{}").decode(), "project", "bucket"))
modules = {"s3": "minio", "azure": "azure.storage.blob", "gcs": "google.cloud.storage"}
for kind, module in modules.items():
    assert (module in sys.modules) == (kind == provider), (kind, module)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, provider],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "config,secrets",
    [
        (CONFIG, ("fake-access", "fake-secret")),
        (
            AzureConfig("container", "https://example.invalid/container", "fake-sas"),
            ("fake-sas",),
        ),
        (GcsConfig("fake-base64", "project", "bucket"), ("fake-base64",)),
    ],
)
def test_config_repr_omits_credentials(config, secrets: tuple[str, ...]) -> None:
    assert all(secret not in repr(config) for secret in secrets)
