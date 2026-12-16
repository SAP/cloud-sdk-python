"""Object storage factory with lazy, private provider selection."""

from sap_cloud_sdk.core.secret_resolver import ConfigFactory
from sap_cloud_sdk.object_storage._backend import _Backend
from sap_cloud_sdk.object_storage._client import ObjectStoreClient
from sap_cloud_sdk.object_storage._detect import detect_provider, read_binding_keys
from sap_cloud_sdk.object_storage.config import (
    AzureConfig,
    GcsConfig,
    S3Config,
    _ProviderConfig,
    _BINDING_TYPES,
)
from sap_cloud_sdk.object_storage.exceptions import ClientCreationError


def _build_backend(config: _ProviderConfig) -> _Backend:
    # Load only the selected SDK. Avoid coupling facade imports to provider SDKs.
    if isinstance(config, S3Config):
        from sap_cloud_sdk.object_storage._s3 import _S3Backend

        return _S3Backend(config)
    if isinstance(config, AzureConfig):
        from sap_cloud_sdk.object_storage._azure import _AzureBackend

        return _AzureBackend(config)
    if isinstance(config, GcsConfig):
        from sap_cloud_sdk.object_storage._gcs import _GcsBackend

        return _GcsBackend(config)
    raise ClientCreationError("Unsupported object storage configuration type")


def create_client(
    *, instance: str | None = None, config: _ProviderConfig | None = None
) -> ObjectStoreClient:
    """Create the portable client from a binding or an explicit provider config.

    Args:
        instance: Binding instance; None means "default". Ignored with config.
        config: Explicit S3, Azure or GCS configuration. Disables discovery and
            proactive rotation tracking; reactive rebuilding remains available.

    Returns:
        A concrete ObjectStoreClient, independent of the chosen provider.

    Raises:
        ValueError: If the binding instance is not a safe path component.
        ConfigError: If credentials cannot be loaded or validated.
        ClientCreationError: If detection or provider construction fails.
    """
    if config is not None:
        if not isinstance(config, (S3Config, AzureConfig, GcsConfig)):
            raise ClientCreationError("Unsupported object storage configuration type")
        return ObjectStoreClient(lambda: config, _build_backend)
    resolved_instance = "default" if instance is None else instance
    keys = read_binding_keys(resolved_instance)
    try:
        provider = detect_provider(keys)
    except ValueError as exception:
        raise ClientCreationError(
            "Binding must contain exactly one complete provider signature"
        ) from exception
    factory: ConfigFactory[_ProviderConfig] = ConfigFactory(
        module="objectstore",
        instance=resolved_instance,
        binding_cls=_BINDING_TYPES[provider],
        extract=lambda binding: binding.to_config(),
    )
    return ObjectStoreClient(factory, _build_backend)
