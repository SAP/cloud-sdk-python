"""Explicit provider configurations and raw BTP credential-binding models."""

from dataclasses import dataclass, field
from typing import Union
from urllib.parse import unquote, urlsplit

from sap_cloud_sdk.object_storage._models import ObjectStoreProvider
from sap_cloud_sdk.object_storage.exceptions import ConfigError


def _require_fields(config: object, names: tuple[str, ...]) -> None:
    missing = [
        name
        for name in names
        if not isinstance(getattr(config, name), str)
        or not getattr(config, name).strip()
    ]
    if missing:
        raise ConfigError(
            f"Missing required configuration fields: {', '.join(missing)}"
        )


@dataclass
class S3Config:
    """S3-compatible credentials, bucket and endpoint (host[:port]).

    TLS is enabled unless disable_ssl is explicitly set for an HTTP endpoint.
    Credential values are excluded from the generated representation.
    """

    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    bucket: str
    host: str
    disable_ssl: bool = False


@dataclass
class AzureConfig:
    """Azure container URI and its SAS token, supplied separately.

    container_uri must not contain a query, fragment or embedded credentials.
    """

    container_name: str
    container_uri: str = field(repr=False)
    sas_token: str = field(repr=False)


@dataclass
class GcsConfig:
    """GCS bucket, project and base64-encoded service-account JSON.

    The service-account data is excluded from the generated representation.
    """

    base64_encoded_private_key_data: str = field(repr=False)
    project_id: str
    bucket: str


_ProviderConfig = Union[S3Config, AzureConfig, GcsConfig]


def _validate_config(config: _ProviderConfig) -> None:
    if isinstance(config, S3Config):
        _require_fields(
            config, ("access_key_id", "secret_access_key", "bucket", "host")
        )
        if not isinstance(config.disable_ssl, bool):
            raise ConfigError("disable_ssl must be a boolean")
    elif isinstance(config, AzureConfig):
        _require_fields(config, ("container_name", "container_uri", "sas_token"))
        try:
            uri = urlsplit(config.container_uri)
            valid = (
                uri.scheme in ("http", "https")
                and uri.hostname
                and not uri.query
                and not uri.fragment
                and not uri.username
                and unquote(uri.path.rstrip("/").rsplit("/", 1)[-1])
                == config.container_name
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError(
                "container_uri must identify container_name in an HTTP(S) URL "
                "without credentials or query"
            )
    elif isinstance(config, GcsConfig):
        _require_fields(
            config, ("base64_encoded_private_key_data", "project_id", "bucket")
        )
    else:
        raise ConfigError("Unsupported object storage configuration type")


@dataclass
class S3BindingData:
    """String fields loaded from an S3 BTP service binding."""

    access_key_id: str = field(default="", repr=False)
    secret_access_key: str = field(default="", repr=False)
    bucket: str = ""
    host: str = ""

    def validate(self) -> None:
        """Refuse missing credentials before constructing a backend."""
        _validate_config(self.to_config())

    def to_config(self) -> S3Config:
        """Create the runtime configuration with TLS enabled."""
        return S3Config(
            self.access_key_id, self.secret_access_key, self.bucket, self.host
        )


@dataclass
class AzureBindingData:
    """String fields loaded from an Azure BTP service binding."""

    container_name: str = ""
    container_uri: str = field(default="", repr=False)
    sas_token: str = field(default="", repr=False)

    def validate(self) -> None:
        """Refuse missing credentials before constructing a backend."""
        _validate_config(self.to_config())

    def to_config(self) -> AzureConfig:
        """Create the runtime configuration."""
        return AzureConfig(self.container_name, self.container_uri, self.sas_token)


@dataclass
class GcsBindingData:
    """String fields loaded from a GCS BTP service binding."""

    base64EncodedPrivateKeyData: str = field(
        default="", repr=False, metadata={"secret": "base64EncodedPrivateKeyData"}
    )
    projectId: str = field(default="", metadata={"secret": "projectId"})
    bucket: str = ""

    def validate(self) -> None:
        """Refuse missing credentials before constructing a backend."""
        _validate_config(self.to_config())

    def to_config(self) -> GcsConfig:
        """Map service-binding camelCase fields to the runtime configuration."""
        return GcsConfig(self.base64EncodedPrivateKeyData, self.projectId, self.bucket)


_BINDING_TYPES: dict[
    ObjectStoreProvider,
    type[S3BindingData] | type[AzureBindingData] | type[GcsBindingData],
] = {
    ObjectStoreProvider.AZURE: AzureBindingData,
    ObjectStoreProvider.GCS: GcsBindingData,
    ObjectStoreProvider.S3: S3BindingData,
}
