"""Unit tests for ClientConfig."""

import warnings
import pytest

from sap_cloud_sdk.agentgateway import ClientConfig, create_client


class TestClientConfig:
    """Tests for ClientConfig dataclass."""

    def test_default_values(self):
        """ClientConfig has sensible defaults."""
        config = ClientConfig()
        assert config.timeout == 60.0
        assert config.fallback_token_ttl_seconds == 300.0
        assert config.token_expiry_buffer_seconds == 30.0
        assert config.max_system_token_cache_size == 32
        assert config.max_user_token_cache_size == 256

    def test_custom_timeout(self):
        """ClientConfig accepts custom timeout."""
        config = ClientConfig(timeout=120.0)
        assert config.timeout == 120.0

    def test_create_client_with_config(self):
        """create_client accepts a ClientConfig."""
        config = ClientConfig(timeout=90.0, max_concurrent_tasks=5)
        client = create_client(config=config)
        assert client._config.timeout == 90.0
        assert client._config.max_concurrent_tasks == 5

    def test_default_config_does_not_warn(self):
        """Defaults and non-deprecated overrides emit no DeprecationWarning."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            ClientConfig()
            ClientConfig(timeout=90.0, max_concurrent_tasks=5)

    @pytest.mark.parametrize(
        "field, value",
        [
            ("fallback_token_ttl_seconds", 600.0),
            ("token_expiry_buffer_seconds", 60.0),
            ("max_system_token_cache_size", 8),
            ("max_user_token_cache_size", 8),
        ],
    )
    def test_deprecated_cache_field_warns(self, field, value):
        """Setting a deprecated cache field to a non-default value warns."""
        with pytest.warns(DeprecationWarning, match=field):
            ClientConfig(**{field: value})

    def test_create_client_without_config_uses_defaults(self):
        """create_client uses default config when none provided."""
        client = create_client()
        assert client._config.timeout == 60.0
