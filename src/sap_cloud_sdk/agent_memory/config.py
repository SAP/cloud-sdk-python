"""Configuration and secret resolution for the Agent Memory service.

Loads service binding secrets from a mounted volume with environment fallback,
then normalises into an ``AgentMemoryConfig``.

Two service plans use **different BTP service-name folders** in the mount path::

    XSUAA (old plan, instance="" / omitted):
        /etc/secrets/appfnd/hana-agent-memory/default/application_url
        /etc/secrets/appfnd/hana-agent-memory/default/uaa

    Serverless / IAS (new plan, instance=<name>):
        /etc/secrets/appfnd/hana-cloud/<name>/credentials  (JSON blob {"url": "..."})

``application_url`` is the Agent Memory service base URL (plain string).
``uaa`` is a JSON string with OAuth2 credentials containing at minimum:
``clientid``, ``clientsecret``, and ``url`` (UAA base URL). Absent in IAS mode.

Env fallback conventions::

    XSUAA:      CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_APPLICATION_URL
                CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_UAA
    Serverless: CLOUD_SDK_CFG_HANA_CLOUD_{INSTANCE_UPPER}_APPLICATION_URL
"""

import json
from dataclasses import dataclass
from typing import Literal, Optional, TYPE_CHECKING

from sap_cloud_sdk.agent_memory.exceptions import AgentMemoryConfigError

_SERVICE_NAME_XSUAA = "hana-agent-memory"  # old plan: .../hana-agent-memory/default/
_SERVICE_NAME_SERVERLESS = "hana-cloud"  # new plan: .../hana-cloud/<instance>/


def _service_module(instance: str) -> str:
    """Return the BTP service-name folder for the mount path.

    Empty instance → XSUAA legacy path (hana-agent-memory/default/).
    Any non-empty value → Serverless IAS path (hana-cloud/<instance>/).
    """
    return _SERVICE_NAME_XSUAA if not instance else _SERVICE_NAME_SERVERLESS


if TYPE_CHECKING:
    from sap_cloud_sdk.core.secret_resolver import ConfigFactory


@dataclass
class AgentMemoryConfig:
    """Configuration for the Agent Memory service.

    Attributes:
        base_url: The base URL of the Agent Memory service.
        token_url: The OAuth2 token endpoint URL. Optional — if not provided,
                   requests are sent without authentication (useful for local development).
        client_id: The OAuth2 client ID. Optional.
        client_secret: The OAuth2 client secret. Optional.
        identityzone: The provider tenant identity zone subdomain. Required when using
                      ``SUBSCRIBER`` access strategy so the subscriber token URL
                      can be derived by replacing this value in ``token_url``.
        timeout: Timeout in seconds for HTTP requests. Default is 30.0.

    The authentication mode is exposed as the derived :pyattr:`auth_mode`
    property (``"xsuaa"`` or ``"ias"``) rather than a stored field: it is
    computed from the credentials so it can never contradict them, and callers
    dispatch on ``config.auth_mode`` instead of inspecting ``token_url``.

    Example — deployed BTP service::

        config = AgentMemoryConfig(
            base_url="https://<service-host>",
            token_url="https://<tenant>.authentication.<region>/oauth/token",
            client_id="<client-id>",
            client_secret="<client-secret>",
            identityzone="<provider-subdomain>",
        )

    Example — local development (no auth)::

        config = AgentMemoryConfig(base_url="http://localhost:3000")
    """

    base_url: str
    token_url: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    identityzone: Optional[str] = None
    timeout: float = 30.0

    def __post_init__(self) -> None:
        if not self.base_url:
            raise AgentMemoryConfigError("base_url must be a non-empty string")
        if self.token_url is not None and not self.token_url:
            raise AgentMemoryConfigError(
                "token_url must be a non-empty string when provided"
            )
        if self.client_id is not None and not self.client_id:
            raise AgentMemoryConfigError(
                "client_id must be a non-empty string when provided"
            )
        if self.client_secret is not None and not self.client_secret:
            raise AgentMemoryConfigError(
                "client_secret must be a non-empty string when provided"
            )
        if self.identityzone is not None and not self.identityzone:
            raise AgentMemoryConfigError(
                "identityzone must be a non-empty string when provided"
            )
        xsuaa_creds = (self.token_url, self.client_id, self.client_secret)
        if any(xsuaa_creds) and not all(xsuaa_creds):
            missing = [
                name
                for name, value in (
                    ("token_url", self.token_url),
                    ("client_id", self.client_id),
                    ("client_secret", self.client_secret),
                )
                if not value
            ]
            raise AgentMemoryConfigError(
                "Partial XSUAA credentials provided — all three (token_url, client_id, "
                "client_secret) must be set together. Missing: " + ", ".join(missing)
            )
        if self.identityzone and not self.token_url:
            raise AgentMemoryConfigError(
                "identityzone applies only to XSUAA (it derives the subscriber token URL); "
                "it must not be set without token_url/client_id/client_secret."
            )

    @property
    def auth_mode(self) -> Literal["ias", "xsuaa"]:
        """Authentication mode derived from the configured credentials.

        ``"xsuaa"`` when OAuth2 credentials are present (``token_url`` set, which
        ``__post_init__`` guarantees implies ``client_id``/``client_secret`` too),
        ``"ias"`` otherwise. This is the single source of truth for auth dispatch —
        callers branch on ``config.auth_mode`` instead of inspecting ``token_url``.
        Computed, never stored, so it can never contradict the credentials.
        """
        return "xsuaa" if self.token_url else "ias"


@dataclass
class BindingData:
    """Raw binding secrets read by the secret resolver.

    All fields must be plain ``str`` to satisfy the resolver contract.

    Two secret formats are supported:

    *Flat format* (XSUAA / legacy plan):
        Files ``application_url`` and ``uaa`` live directly in the secret.

    *BTP Service Binding operator format* (Serverless / IAS plan):
        A single ``credentials`` file contains a JSON blob
        ``{"url": "<service-url>"}`` — no ``uaa`` needed (IAS mode).
        :meth:`_normalize` promotes ``credentials["url"]`` → ``application_url``
        before validation so the rest of the pipeline is format-agnostic.
    """

    application_url: str = ""
    # uaa absent → IAS mode: token provided per-request via ContextVar, no OAuth2 needed.
    uaa: Optional[str] = None
    # credentials present → BTP Service Binding operator format (Serverless plan).
    credentials: Optional[str] = None

    def _normalize(self) -> None:
        """Promote ``credentials["url"]`` to ``application_url`` when flat field is absent.

        Idempotent — a no-op once ``application_url`` is already set.
        """
        if self.application_url or not self.credentials:
            return
        try:
            creds = json.loads(self.credentials)
            if url := creds.get("url"):
                self.application_url = url
        except json.JSONDecodeError:
            pass  # let validate() surface the missing application_url

    def validate(self) -> None:
        """Raise ``AgentMemoryConfigError`` if any required field is empty."""
        self._normalize()
        if not self.application_url:
            raise AgentMemoryConfigError(
                "Agent Memory binding is missing required field: application_url"
            )
        # uaa is optional — absence means IAS mode (token provided per-request via ContextVar).

    def extract_config(self) -> AgentMemoryConfig:
        """Parse the UAA JSON string and return an ``AgentMemoryConfig``.

        When ``uaa`` is absent (URL-only IAS binding), returns a config with
        only ``base_url`` set. OAuth2 credentials are not required in IAS mode
        because the token is provided per-request via the RuntimeContext.
        """
        self._normalize()
        if not self.uaa:
            return AgentMemoryConfig(base_url=self.application_url)

        try:
            uaa_data = json.loads(self.uaa, strict=False)
        except json.JSONDecodeError as e:
            raise AgentMemoryConfigError(f"Failed to parse uaa JSON: {e}")

        try:
            return AgentMemoryConfig(
                base_url=self.application_url,
                token_url=uaa_data["url"].rstrip("/") + "/oauth/token",
                client_id=uaa_data["clientid"],
                client_secret=uaa_data["clientsecret"],
                identityzone=uaa_data.get("identityzone"),
            )
        except KeyError as e:
            raise AgentMemoryConfigError(f"Missing required field in uaa JSON: {e}")


def _load_config_from_env(instance: str = "") -> Optional[AgentMemoryConfig]:
    """Load Agent Memory configuration from a mounted volume or environment variables.

    Uses the secret resolver with fallback order:

    - ``instance=""`` (default, XSUAA):
      1. Mount at ``$SERVICE_BINDING_ROOT/hana-agent-memory/default/``
      2. Env vars ``CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_*``
    - ``instance=<name>`` (Serverless / IAS):
      1. Mount at ``$SERVICE_BINDING_ROOT/hana-cloud/<name>/``
      2. Env vars ``CLOUD_SDK_CFG_HANA_CLOUD_{NAME_UPPER}_*``

    ``SERVICE_BINDING_ROOT`` defaults to ``/etc/secrets/appfnd`` when unset.

    Args:
        instance: Binding instance name declared in ``app.yaml``. Empty string
            (default) discovers the XSUAA-backed HANA Agent Memory binding.
            Serverless agents pass the name they declared in ``requires:``.

    Returns:
        A validated ``AgentMemoryConfig``, or ``None`` if no binding is found.

    Raises:
        AgentMemoryConfigError: If a binding is found but is incomplete or malformed.
    """
    from sap_cloud_sdk.core.secret_resolver import (
        read_from_mount_and_fallback_to_env_var,
    )
    from sap_cloud_sdk.core.secret_resolver.resolver import resolve_base_mount

    _instance = instance or "default"
    binding = BindingData()
    try:
        read_from_mount_and_fallback_to_env_var(
            base_volume_mount=resolve_base_mount(),
            base_var_name="CLOUD_SDK_CFG",
            module=_service_module(instance),
            instance=_instance,
            target=binding,
        )
    except RuntimeError:
        return None

    # If no field was filled, no binding is configured anywhere.
    if not binding.application_url and not binding.uaa and not binding.credentials:
        return None

    binding.validate()
    try:
        return binding.extract_config()
    except AgentMemoryConfigError:
        raise
    except Exception as exc:
        raise AgentMemoryConfigError(
            f"Failed to load Agent Memory configuration: {exc}"
        ) from exc


def _make_config_factory(instance: str) -> "ConfigFactory[AgentMemoryConfig]":
    """Return a :class:`~sap_cloud_sdk.core.secret_resolver.ConfigFactory` for the given instance.

    The factory re-reads the binding on every call and tracks the secret
    directory mtime for proactive rotation detection.

    Args:
        instance: Binding instance name (``"default"`` or a tenant subdomain).

    Returns:
        A callable that produces a fresh :class:`AgentMemoryConfig`.
    """
    from sap_cloud_sdk.core.secret_resolver import ConfigFactory

    def _extract(binding: BindingData) -> AgentMemoryConfig:
        try:
            return binding.extract_config()
        except AgentMemoryConfigError:
            raise
        except Exception as exc:
            raise AgentMemoryConfigError(
                f"Failed to load Agent Memory configuration for instance '{instance}': {exc}"
            ) from exc

    _instance = instance or "default"
    return ConfigFactory(
        module=_service_module(instance),
        instance=_instance,
        binding_cls=BindingData,
        extract=_extract,
    )
