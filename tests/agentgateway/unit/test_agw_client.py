"""Unit tests for Agent Gateway client."""

from unittest.mock import patch, AsyncMock, MagicMock

import pytest

from sap_cloud_sdk.agentgateway import (
    create_client,
    AgentGatewayClient,
    Agent,
    AgentCard,
    AgentCardFilter,
    AuthResult,
    MCPTool,
    MCPToolFilter,
    AgentGatewaySDKError,
)
from sap_cloud_sdk.core.telemetry import Module


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def mock_tool():
    """Create a mock MCPTool."""
    return MCPTool(
        name="test-tool",
        server_name="test-server",
        description="A test tool",
        input_schema={},
        url="https://example.com/mcp",
        fragment_name="test-fragment",
    )


def _client_tenant_cache(client: AgentGatewayClient):
    """Access the client-owned system/tenant-scoped cache for white-box tests."""
    return getattr(client, "_tenant_cache")


def _client_user_cache(client: AgentGatewayClient):
    """Access the client-owned user-scoped cache for white-box tests."""
    return getattr(client, "_user_cache")


@pytest.fixture(autouse=True)
def no_transparent_credentials():
    """Prevent transparent mode from activating in tests that don't opt in."""
    with patch(
        "sap_cloud_sdk.agentgateway.agw_client.detect_transparent_credentials",
        return_value=False,
    ):
        yield


# ============================================================
# Test: create_client factory
# ============================================================


class TestCreateClient:
    """Tests for create_client factory function."""

    def test_returns_agentgatewayclient(self):
        """create_client should return an AgentGatewayClient instance."""
        agw_client = create_client(tenant_subdomain="my-tenant")
        assert isinstance(agw_client, AgentGatewayClient)

    def test_accepts_callable_tenant(self):
        """create_client should accept callable for tenant_subdomain."""
        get_tenant = lambda: "my-tenant"
        agw_client = create_client(tenant_subdomain=get_tenant)
        assert isinstance(agw_client, AgentGatewayClient)

    def test_accepts_none_tenant(self):
        """create_client should accept None for tenant_subdomain."""
        agw_client = create_client()
        assert isinstance(agw_client, AgentGatewayClient)

    def test_builds_tenant_and_user_caches_with_matching_strategies(self):
        """The client owns two caches: TENANT for system, TENANT_USER for user."""
        from sap_cloud_sdk.core.resilience.cache._isolation import IsolationStrategy

        agw_client = create_client(tenant_subdomain="my-tenant")
        tenant_cache = _client_tenant_cache(agw_client)
        user_cache = _client_user_cache(agw_client)

        assert tenant_cache is not user_cache
        assert tenant_cache._config.isolation_strategy is IsolationStrategy.TENANT
        assert user_cache._config.isolation_strategy is IsolationStrategy.TENANT_USER


# ============================================================
# Test: AgentGatewayClient._resolve_value
# ============================================================


class TestResolveValue:
    """Tests for AgentGatewayClient._resolve_value static method."""

    def test_resolves_string(self):
        """_resolve_value should return string as-is."""
        result = AgentGatewayClient._resolve_value("my-value", "error")
        assert result == "my-value"

    def test_resolves_callable(self):
        """_resolve_value should call callable and return result."""
        get_value = lambda: "from-callable"
        result = AgentGatewayClient._resolve_value(get_value, "error")
        assert result == "from-callable"

    def test_raises_on_none(self):
        """_resolve_value should raise on None."""
        with pytest.raises(AgentGatewaySDKError, match="test error"):
            AgentGatewayClient._resolve_value(None, "test error")

    def test_raises_on_empty_string(self):
        """_resolve_value should raise on empty string."""
        with pytest.raises(AgentGatewaySDKError, match="test error"):
            AgentGatewayClient._resolve_value("", "test error")

    def test_raises_on_whitespace_string(self):
        """_resolve_value should raise on whitespace-only string."""
        with pytest.raises(AgentGatewaySDKError, match="test error"):
            AgentGatewayClient._resolve_value("   ", "test error")

    def test_raises_on_callable_returning_empty(self):
        """_resolve_value should raise if callable returns empty."""
        get_empty = lambda: ""
        with pytest.raises(AgentGatewaySDKError, match="test error"):
            AgentGatewayClient._resolve_value(get_empty, "test error")


# ============================================================
# Test: AgentGatewayClient._resolve_tenant_subdomain
# ============================================================


class TestResolveTenantSubdomain:
    """Tests for AgentGatewayClient._resolve_tenant_subdomain."""

    def test_valid_string_subdomain_returns_value(self):
        client = AgentGatewayClient(tenant_subdomain="tenant-123")
        assert client._resolve_tenant_subdomain() == "tenant-123"

    def test_callable_subdomain_is_resolved_then_validated(self):
        client = AgentGatewayClient(tenant_subdomain=lambda: "dynamic-tenant")
        assert client._resolve_tenant_subdomain() == "dynamic-tenant"

    def test_invalid_subdomain_raises_value_error(self):
        client = AgentGatewayClient(tenant_subdomain="-bad-subdomain")
        with pytest.raises(ValueError, match="Invalid tenant_subdomain"):
            client._resolve_tenant_subdomain()

    def test_invalid_subdomain_from_callable_raises_value_error(self):
        client = AgentGatewayClient(tenant_subdomain=lambda: "has.dot")
        with pytest.raises(ValueError, match="Invalid tenant_subdomain"):
            client._resolve_tenant_subdomain()

    def test_none_subdomain_raises_sdk_error(self):
        client = AgentGatewayClient(tenant_subdomain=None)
        with pytest.raises(AgentGatewaySDKError, match="tenant_subdomain is required"):
            client._resolve_tenant_subdomain()

    @patch("sap_cloud_sdk.agentgateway.agw_client._validate_tenant_subdomain")
    def test_validator_is_called_with_resolved_value(self, mock_validate):
        client = AgentGatewayClient(tenant_subdomain="tenant-abc")
        client._resolve_tenant_subdomain()
        mock_validate.assert_called_once_with("tenant-abc")

    @patch("sap_cloud_sdk.agentgateway.agw_client._validate_tenant_subdomain")
    def test_validator_called_with_result_of_callable(self, mock_validate):
        client = AgentGatewayClient(tenant_subdomain=lambda: "from-callable")
        client._resolve_tenant_subdomain()
        mock_validate.assert_called_once_with("from-callable")


# ============================================================
# Test: get_system_auth
# ============================================================


class TestGetSystemAuth:
    """Tests for get_system_auth async method."""

    @pytest.mark.asyncio
    async def test_lob_flow_returns_auth_result(self):
        """Return AuthResult from LoB flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
            new_callable=AsyncMock,
            return_value=("raw-system-jwt-token", "https://agw.example.com"),
        ) as mock_auth:
            agw_client = create_client(tenant_subdomain="my-tenant")
            token_cache = _client_tenant_cache(agw_client)

            result = await agw_client.get_system_auth()

            assert isinstance(result, AuthResult)
            assert result.access_token == "raw-system-jwt-token"
            assert result.gateway_url == "https://agw.example.com"
            mock_auth.assert_called_once_with(
                "my-tenant",
                token_cache=token_cache,
            )

    @pytest.mark.asyncio
    async def test_customer_flow_returns_auth_result(self):
        """Return AuthResult from customer flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value="/path/to/credentials",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
        ) as mock_load, patch(
            "sap_cloud_sdk.agentgateway.agw_client.get_system_token_mtls",
            return_value="customer-system-token",
        ) as mock_mtls:
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()
            token_cache = _client_tenant_cache(agw_client)

            result = await agw_client.get_system_auth()

            assert isinstance(result, AuthResult)
            assert result.access_token == "customer-system-token"
            assert result.gateway_url == "https://agw.customer.com"
            mock_load.assert_called_once_with("/path/to/credentials")
            mock_mtls.assert_called_once_with(
                mock_creds, 60.0, token_cache
            )

    @pytest.mark.asyncio
    async def test_missing_tenant_raises_for_lob(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is missing for LoB."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client()

            with pytest.raises(AgentGatewaySDKError, match="tenant_subdomain is required"):
                await agw_client.get_system_auth()

    @pytest.mark.asyncio
    async def test_callable_tenant_subdomain(self):
        """Accept callable for tenant_subdomain in LoB flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
            new_callable=AsyncMock,
            return_value=("token", "https://agw.example.com"),
        ) as mock_auth:
            get_tenant = lambda: "dynamic-tenant"
            agw_client = create_client(tenant_subdomain=get_tenant)
            token_cache = _client_tenant_cache(agw_client)

            await agw_client.get_system_auth()

            mock_auth.assert_called_once_with(
                "dynamic-tenant",
                token_cache=token_cache,
            )

    @pytest.mark.asyncio
    async def test_wraps_unexpected_errors(self):
        """Wrap unexpected errors in AgentGatewaySDKError."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
            new_callable=AsyncMock,
            side_effect=RuntimeError("unexpected"),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            with pytest.raises(AgentGatewaySDKError, match="System auth acquisition failed"):
                await agw_client.get_system_auth()


# ============================================================
# Test: get_user_auth
# ============================================================


class TestGetUserAuth:
    """Tests for get_user_auth async method."""

    @pytest.mark.asyncio
    async def test_lob_flow_returns_auth_result(self):
        """Return AuthResult from LoB flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
            new_callable=AsyncMock,
            return_value=("raw-user-jwt-token", "https://agw.example.com"),
        ) as mock_auth:
            agw_client = create_client(tenant_subdomain="my-tenant")
            token_cache = _client_user_cache(agw_client)

            result = await agw_client.get_user_auth(user_token="user-jwt")

            assert isinstance(result, AuthResult)
            assert result.access_token == "raw-user-jwt-token"
            assert result.gateway_url == "https://agw.example.com"
            mock_auth.assert_called_once_with(
                "user-jwt",
                "my-tenant",
                token_cache=token_cache,
            )

    @pytest.mark.asyncio
    async def test_customer_flow_exchanges_token(self):
        """Exchange token via customer flow and return AuthResult."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value="/path/to/credentials",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
        ) as mock_load, patch(
            "sap_cloud_sdk.agentgateway.agw_client.exchange_user_token",
            return_value="exchanged-token",
        ) as mock_exchange:
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()
            token_cache = _client_user_cache(agw_client)

            result = await agw_client.get_user_auth(
                user_token="user-jwt"
            )

            assert isinstance(result, AuthResult)
            assert result.access_token == "exchanged-token"
            assert result.gateway_url == "https://agw.customer.com"
            mock_exchange.assert_called_once_with(
                mock_creds, "user-jwt", 60.0, token_cache
            )

    @pytest.mark.asyncio
    async def test_missing_user_token_raises(self):
        """Raise AgentGatewaySDKError when user_token is empty."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            with pytest.raises(AgentGatewaySDKError, match="user_token is required"):
                await agw_client.get_user_auth(user_token="")

    @pytest.mark.asyncio
    async def test_callable_user_token(self):
        """Accept callable for user_token."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
            new_callable=AsyncMock,
            return_value=("token", "https://agw.example.com"),
        ) as mock_auth:
            agw_client = create_client(tenant_subdomain="my-tenant")
            get_token = lambda: "dynamic-user-jwt"
            token_cache = _client_user_cache(agw_client)

            await agw_client.get_user_auth(user_token=get_token)

            mock_auth.assert_called_once_with(
                "dynamic-user-jwt",
                "my-tenant",
                token_cache=token_cache,
            )

    @pytest.mark.asyncio
    async def test_missing_tenant_raises_for_lob(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is missing for LoB."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client()

            with pytest.raises(AgentGatewaySDKError, match="tenant_subdomain is required"):
                await agw_client.get_user_auth(user_token="user-jwt")

    @pytest.mark.asyncio
    async def test_wraps_unexpected_errors(self):
        """Wrap unexpected errors in AgentGatewaySDKError."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
            new_callable=AsyncMock,
            side_effect=RuntimeError("unexpected"),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            with pytest.raises(AgentGatewaySDKError, match="User auth exchange failed"):
                await agw_client.get_user_auth(user_token="user-jwt")


# ============================================================
# Test: list_mcp_tools
# ============================================================


class TestListMcpTools:
    """Tests for list_mcp_tools async method."""

    @pytest.mark.asyncio
    async def test_missing_tenant_subdomain_raises(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is missing for LoB flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client()

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.list_mcp_tools()

    @pytest.mark.asyncio
    async def test_empty_tenant_subdomain_raises(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is empty."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client(tenant_subdomain="")

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.list_mcp_tools()

    @pytest.mark.asyncio
    async def test_whitespace_tenant_subdomain_raises(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is whitespace only."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client(tenant_subdomain="   ")

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.list_mcp_tools()

    @pytest.mark.asyncio
    async def test_with_callable_tenant(self):
        """Accept callable for tenant_subdomain."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            get_tenant = lambda: "my-tenant"
            agw_client = create_client(tenant_subdomain=get_tenant)

            await agw_client.list_mcp_tools()

            mock_lob.assert_called_once_with(
                "my-tenant", "system-token", 60.0, "https://agw.example.com", filter=None, max_concurrent_tasks=15, allowed_tool_hosts=()
            )

    @pytest.mark.asyncio
    async def test_forwards_gtids_from_filter_to_lob(self):
        """MCPToolFilter.gtids should reach get_mcp_tools_lob."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_transparent_credentials",
                return_value=False,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            await agw_client.list_mcp_tools(
                filter=MCPToolFilter(gtids=["gtid-a", "gtid-b"]),
            )

            mock_lob.assert_called_once_with(
                "my-tenant",
                "system-token",
                60.0,
                "https://agw.example.com",
                filter=MCPToolFilter(gtids=["gtid-a", "gtid-b"]),
                max_concurrent_tasks=15,
                allowed_tool_hosts=(),
            )

    @pytest.mark.asyncio
    async def test_empty_filter_is_equivalent_to_no_filter(self):
        """MCPToolFilter() with no fields set should not restrict results."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_transparent_credentials",
                return_value=False,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            await agw_client.list_mcp_tools(filter=MCPToolFilter())

            mock_lob.assert_called_once_with(
                "my-tenant", "system-token", 60.0, "https://agw.example.com", filter=MCPToolFilter(), max_concurrent_tasks=15, allowed_tool_hosts=()
            )

    @pytest.mark.asyncio
    async def test_calls_lob_flow_with_system_token(self):
        """list_mcp_tools should call LoB flow with system token."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token-xyz", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            await agw_client.list_mcp_tools()

            mock_lob.assert_called_once_with(
                "my-tenant", "system-token-xyz", 60.0, "https://agw.example.com", filter=None, max_concurrent_tasks=15, allowed_tool_hosts=()
            )

    @pytest.mark.asyncio
    async def test_returns_tools_from_lob_flow(self):
        """Return tools from LoB flow."""
        mock_tools = [
            MCPTool(
                name="tool1",
                server_name="server",
                description="Tool 1",
                input_schema={},
                url="https://example.com",
                fragment_name="fragment",
            )
        ]

        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=mock_tools,
            ),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.list_mcp_tools()

            assert result == mock_tools
            assert len(result) == 1
            assert result[0].name == "tool1"

    @pytest.mark.asyncio
    async def test_customer_flow_passes_system_token(self):
        """Customer flow passes pre-fetched system token to get_mcp_tools_customer."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value="/path/to/credentials",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
        ) as mock_load, patch(
            "sap_cloud_sdk.agentgateway.agw_client.get_system_token_mtls",
            return_value="customer-system-token",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_customer",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_customer:
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()

            await agw_client.list_mcp_tools()

            mock_customer.assert_called_once_with(
                mock_creds, "customer-system-token", 60.0, filter=None, max_concurrent_tasks=15
            )

    @pytest.mark.asyncio
    async def test_lob_flow_with_user_token_uses_user_auth(self):
        """LoB flow uses user auth when user_token is provided."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
                return_value=("user-token-xyz", "https://agw.example.com"),
            ) as mock_user_auth,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            await agw_client.list_mcp_tools(user_token="user-jwt")

            assert mock_user_auth.call_count == 1
            mock_lob.assert_called_once_with(
                "my-tenant", "user-token-xyz", 60.0, "https://agw.example.com", filter=None, max_concurrent_tasks=15, allowed_tool_hosts=()
            )

    @pytest.mark.asyncio
    async def test_customer_flow_with_user_token_uses_user_auth(self):
        """Customer flow uses user auth when user_token is provided."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value="/path/to/credentials",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
        ) as mock_load, patch(
            "sap_cloud_sdk.agentgateway.agw_client.exchange_user_token",
            return_value="exchanged-user-token",
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_customer",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_customer:
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()

            await agw_client.list_mcp_tools(user_token="user-jwt")

            mock_customer.assert_called_once_with(
                mock_creds, "exchanged-user-token", 60.0, filter=None, max_concurrent_tasks=15
            )

    @pytest.mark.asyncio
    async def test_passes_filter_arguments_lob(self):
        """Pass the MCPToolFilter object through to get_mcp_tools_lob."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            f = MCPToolFilter(
                names=["get-sales-order"],
                ord_ids=["sap.s4:apiAccess:salesOrder:v1"],
            )
            await agw_client.list_mcp_tools(filter=f)

        mock_lob.assert_called_once_with(
            "my-tenant",
            "token",
            60.0,
            "https://agw.example.com",
            filter=f,
            max_concurrent_tasks=15,
            allowed_tool_hosts=(),
        )

    @pytest.mark.asyncio
    async def test_empty_filter_passes_through_to_lob(self):
        """MCPToolFilter() with empty lists is still passed through as-is."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            f = MCPToolFilter()
            await agw_client.list_mcp_tools(filter=f)

        mock_lob.assert_called_once_with(
            "my-tenant", "token", 60.0, "https://agw.example.com", filter=f, max_concurrent_tasks=15, allowed_tool_hosts=()
        )

    @pytest.mark.asyncio
    async def test_passes_filter_arguments_customer(self):
        """Pass the MCPToolFilter object through to get_mcp_tools_customer."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value="/path/to/credentials",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
            ) as mock_load,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_system_token_mtls",
                return_value="customer-system-token",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_mcp_tools_customer",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_customer,
        ):
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()
            f = MCPToolFilter(
                names=["get-cost-center"],
                ord_ids=["sap.s4:apiAccess:finance:v1"],
            )
            await agw_client.list_mcp_tools(filter=f)

        mock_customer.assert_called_once_with(
            mock_creds,
            "customer-system-token",
            60.0,
            filter=f,
            max_concurrent_tasks=15,
        )


# ============================================================
# Test: call_mcp_tool
# ============================================================


class TestCallMcpTool:
    """Tests for call_mcp_tool method on AgentGatewayClient."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_token", [None, ""])
    async def test_lob_without_user_token_uses_system_auth(
        self, mock_tool, user_token
    ):
        """Use system auth (no token exchange) when user_token is omitted for LoB flow."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ) as mock_system,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
            ) as mock_user,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="result",
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.call_mcp_tool(
                tool=mock_tool, user_token=user_token, param1="value1"
            )

            assert result == "result"
            mock_system.assert_awaited_once()
            mock_user.assert_not_called()
            mock_lob.assert_called_once_with(
                mock_tool,
                "system-token",
                60.0,
                "https://agw.example.com",
                (),
                param1="value1",
            )

    @pytest.mark.asyncio
    async def test_lob_without_user_token_omitted_kwarg(self, mock_tool):
        """call_mcp_tool can be called without passing user_token at all (LoB)."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="result",
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            assert await agw_client.call_mcp_tool(tool=mock_tool) == "result"
            assert mock_lob.call_args.args[1] == "system-token"

    @pytest.mark.asyncio
    async def test_lob_without_user_token_missing_tenant_raises(self, mock_tool):
        """System-auth fallback still fails closed when tenant_subdomain is missing."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client()

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.call_mcp_tool(tool=mock_tool)

    @pytest.mark.asyncio
    async def test_whitespace_user_token_raises(self, mock_tool):
        """Raise AgentGatewaySDKError when user_token is whitespace only."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ), patch(
            "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
            new_callable=AsyncMock,
            return_value=("system-token", "https://agw.example.com"),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            with pytest.raises(AgentGatewaySDKError, match="user_token is required"):
                await agw_client.call_mcp_tool(tool=mock_tool, user_token="   ")

    @pytest.mark.asyncio
    async def test_missing_tenant_subdomain_raises(self, mock_tool):
        """Raise AgentGatewaySDKError when tenant_subdomain is missing for LoB flow."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client()

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.call_mcp_tool(tool=mock_tool, user_token="jwt-token")

    @pytest.mark.asyncio
    async def test_empty_tenant_subdomain_raises(self, mock_tool):
        """Raise AgentGatewaySDKError when tenant_subdomain is empty."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            agw_client = create_client(tenant_subdomain="")

            with pytest.raises(
                AgentGatewaySDKError, match="tenant_subdomain is required"
            ):
                await agw_client.call_mcp_tool(tool=mock_tool, user_token="jwt-token")

    @pytest.mark.asyncio
    async def test_with_callable_user_token(self, mock_tool):
        """Accept callable for user_token."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
                return_value=("exchanged-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="result",
            ) as mock_lob,
        ):
            get_token = lambda: "my-jwt"
            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token=get_token,
                param1="value1",
            )

            assert result == "result"
            mock_lob.assert_called_once_with(
                mock_tool, "exchanged-token", 60.0, "https://agw.example.com", (), param1="value1"
            )

    @pytest.mark.asyncio
    async def test_with_callable_tenant_subdomain(self, mock_tool):
        """Accept callable for tenant_subdomain."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
                return_value=("exchanged-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="result",
            ) as mock_lob,
        ):
            get_tenant = lambda: "my-tenant"
            agw_client = create_client(tenant_subdomain=get_tenant)

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token="my-jwt",
            )

            assert result == "result"
            mock_lob.assert_called_once_with(mock_tool, "exchanged-token", 60.0, "https://agw.example.com", ())

    @pytest.mark.asyncio
    async def test_customer_credentials_calls_customer_flow(self, mock_tool):
        """Call customer flow when customer credentials are detected."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value="/path/to/credentials",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
            ) as mock_load,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.exchange_user_token",
                return_value="exchanged-token",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_customer",
                new_callable=AsyncMock,
                return_value="customer result",
            ) as mock_customer,
        ):
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token="jwt-token",
            )

            assert result == "customer result"
            # load_customer_credentials is called once in get_user_auth()
            mock_load.assert_called_once_with("/path/to/credentials")
            mock_customer.assert_called_once_with(
                mock_tool, "exchanged-token", 60.0, "https://agw.customer.com"
            )

    @pytest.mark.asyncio
    async def test_grouped_server_error_is_surfaced_bare(self, mock_tool):
        """Regression: an AgentGatewayServerError raised by the customer flow but
        re-wrapped in a BaseExceptionGroup (as anyio's task-group teardown does in
        the real streamable_http_client / ClientSession path) must reach the caller
        as a BARE AgentGatewayServerError — never as an ExceptionGroup, and never
        leaking the opaque 'NoneType' object has no attribute 'isError' crash string.

        This pins the behavior of the outer `_find_sdk_error` unwrap in call_mcp_tool.
        Without that unwrap the deployed-IBD malformed-result crash would surface as an
        opaque ExceptionGroup to the agent again.
        """
        from sap_cloud_sdk.agentgateway.exceptions import AgentGatewayServerError

        clean_error = AgentGatewayServerError(
            "Tool 'test-tool' on 'https://example.com/mcp' returned a malformed "
            "or empty result from the gateway"
        )
        # mimic the guard raising the clean error, then anyio re-bundling it on the
        # way out through the nested async-with task groups.
        grouped = BaseExceptionGroup("unhandled errors in a TaskGroup", [clean_error])

        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value="/path/to/credentials",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
            ) as mock_load,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.exchange_user_token",
                return_value="exchanged-token",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_customer",
                new_callable=AsyncMock,
                side_effect=grouped,
            ),
        ):
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client(tenant_subdomain="my-tenant")

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await agw_client.call_mcp_tool(tool=mock_tool, user_token="jwt-token")

            # bare, clean error — not the opaque crash, not an ExceptionGroup.
            raised = exc_info.value
            assert raised is clean_error
            assert "malformed or empty result" in str(raised)
            assert "NoneType" not in str(raised)
            assert "isError" not in str(raised)

    @pytest.mark.asyncio
    async def test_customer_flow_falls_back_to_system_token(self, mock_tool):
        """Customer flow falls back to system token when user_token is None."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value="/path/to/credentials",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials",
            ) as mock_load,
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_system_token_mtls",
                return_value="system-token",
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_customer",
                new_callable=AsyncMock,
                return_value="result with system token",
            ) as mock_customer,
        ):
            mock_creds = MagicMock()
            mock_creds.gateway_url = "https://agw.customer.com"
            mock_load.return_value = mock_creds

            agw_client = create_client()

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token=None,
            )

            assert result == "result with system token"
            mock_customer.assert_called_once_with(
                mock_tool, "system-token", 60.0, "https://agw.customer.com"
            )

    @pytest.mark.asyncio
    async def test_calls_lob_flow_with_exchanged_token(self, mock_tool):
        """call_mcp_tool should exchange user token and pass to LoB flow."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
                return_value=("exchanged-user-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="tool result",
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token="jwt-token",
                order_id="12345",
            )

            assert result == "tool result"
            mock_lob.assert_called_once_with(
                mock_tool, "exchanged-user-token", 60.0, "https://agw.example.com", (), order_id="12345"
            )

    @pytest.mark.asyncio
    async def test_returns_result_from_lob_flow(self, mock_tool):
        """Return result from LoB flow."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_user_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.call_mcp_tool_lob",
                new_callable=AsyncMock,
                return_value="Success: Order created",
            ),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")

            result = await agw_client.call_mcp_tool(
                tool=mock_tool,
                user_token="jwt-token",
            )

            assert result == "Success: Order created"


# ============================================================
# Test: list_agent_cards
# ============================================================


class TestListAgentCards:
    """Tests for list_agent_cards async method."""

    @pytest.mark.asyncio
    async def test_returns_agents_from_lob_flow(self):
        """Return list of Agent objects from LoB flow."""
        card = AgentCard(raw={"name": "TestAgent"})
        agent = Agent(ord_id="sap.s4:agent:v1", agent_card=card)

        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("system-token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_agent_cards_lob",
                new_callable=AsyncMock,
                return_value=[agent],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            result = await agw_client.list_agent_cards()

        assert result == [agent]
        mock_lob.assert_called_once_with(
            "my-tenant",
            "system-token",
            60.0,
            filter=None,
            max_concurrent_tasks=15,
        )

    @pytest.mark.asyncio
    async def test_passes_filter_arguments(self):
        """Pass names and ord_ids from AgentCardFilter through to get_agent_cards_lob."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_agent_cards_lob",
                new_callable=AsyncMock,
                return_value=[],
            ) as mock_lob,
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            await agw_client.list_agent_cards(
                filter=AgentCardFilter(agent_names=["Billing Agent"], ord_ids=["sap.s4:agent:v1"])
            )

        mock_lob.assert_called_once_with(
            "my-tenant",
            "token",
            60.0,
            filter=AgentCardFilter(
                agent_names=["Billing Agent"], ord_ids=["sap.s4:agent:v1"]
            ),
            max_concurrent_tasks=15,
        )

    @pytest.mark.asyncio
    async def test_raises_for_customer_agent_flow(self):
        """Raise AgentGatewaySDKError when called from a customer agent (not yet supported)."""
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value="/path/to/credentials",
        ):
            agw_client = create_client()
            with pytest.raises(AgentGatewaySDKError, match="not yet supported for customer agents"):
                await agw_client.list_agent_cards()

    @pytest.mark.asyncio
    async def test_raises_when_tenant_subdomain_missing(self):
        """Raise AgentGatewaySDKError when tenant_subdomain is not provided."""
        agw_client = create_client()
        with patch(
            "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
            return_value=None,
        ):
            with pytest.raises(AgentGatewaySDKError, match="tenant_subdomain"):
                await agw_client.list_agent_cards()

    @pytest.mark.asyncio
    async def test_propagates_sdk_error(self):
        """Re-raise AgentGatewaySDKError from get_agent_cards_lob."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_agent_cards_lob",
                new_callable=AsyncMock,
                side_effect=AgentGatewaySDKError("fragment discovery failed"),
            ),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            with pytest.raises(AgentGatewaySDKError, match="fragment discovery failed"):
                await agw_client.list_agent_cards()

    @pytest.mark.asyncio
    async def test_wraps_unexpected_error(self):
        """Wrap unexpected errors in AgentGatewaySDKError."""
        with (
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials",
                return_value=None,
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.fetch_system_auth",
                new_callable=AsyncMock,
                return_value=("token", "https://agw.example.com"),
            ),
            patch(
                "sap_cloud_sdk.agentgateway.agw_client.get_agent_cards_lob",
                new_callable=AsyncMock,
                side_effect=RuntimeError("unexpected"),
            ),
        ):
            agw_client = create_client(tenant_subdomain="my-tenant")
            with pytest.raises(AgentGatewaySDKError, match="Agent card discovery failed"):
                await agw_client.list_agent_cards()


# ============================================================
# Test: _telemetry_source wiring
# ============================================================


class TestCreateClientTelemetrySource:
    """Verify _telemetry_source kwarg is stored on the AgentGatewayClient."""

    def test_default_source_is_none(self):
        agw_client = create_client(tenant_subdomain="my-tenant")
        assert agw_client._telemetry_source is None

    def test_explicit_source_is_stored(self):
        agw_client = create_client(
            tenant_subdomain="my-tenant",
            _telemetry_source=Module.EXTENSIBILITY,
        )
        assert agw_client._telemetry_source is Module.EXTENSIBILITY


# ============================================================
# Test: get_ias_client_id
# ============================================================

_DEST_CREATE_PATCH = "sap_cloud_sdk.destination.create_client"
_IAS_DEST_NAME_PATCH = "sap_cloud_sdk.agentgateway._lob._ias_dest_name"
_GET_IAS_CLIENT_ID_LOB_PATCH = "sap_cloud_sdk.agentgateway.agw_client.get_ias_client_id_lob"
_DETECT_CREDS_PATCH = "sap_cloud_sdk.agentgateway.agw_client.detect_customer_agent_credentials"
_LOAD_CREDS_PATCH = "sap_cloud_sdk.agentgateway.agw_client.load_customer_credentials"

_NO_CUSTOMER_CREDS = patch(_DETECT_CREDS_PATCH, return_value=None)


class TestGetIasClientId:
    """Tests for AgentGatewayClient.get_ias_client_id()."""

    # --- Customer flow ---

    def test_customer_returns_client_id_from_credentials(self):
        mock_creds = MagicMock()
        mock_creds.client_id = "customer-client-id"

        with (
            patch(_DETECT_CREDS_PATCH, return_value="/etc/ums/credentials/credentials"),
            patch(_LOAD_CREDS_PATCH, return_value=mock_creds),
        ):
            result = create_client().get_ias_client_id()

        assert result == "customer-client-id"

    def test_customer_raises_on_load_failure(self):
        with (
            patch(_DETECT_CREDS_PATCH, return_value="/etc/ums/credentials/credentials"),
            patch(_LOAD_CREDS_PATCH, side_effect=Exception("parse error")),
        ):
            with pytest.raises(AgentGatewaySDKError, match="Could not resolve IAS client ID"):
                create_client().get_ias_client_id()

    def test_customer_raises_when_client_id_empty(self):
        mock_creds = MagicMock()
        mock_creds.client_id = ""

        with (
            patch(_DETECT_CREDS_PATCH, return_value="/etc/ums/credentials/credentials"),
            patch(_LOAD_CREDS_PATCH, return_value=mock_creds),
        ):
            with pytest.raises(AgentGatewaySDKError, match="client_id"):
                create_client().get_ias_client_id()

    # --- LoB flow ---

    @_NO_CUSTOMER_CREDS
    def test_lob_returns_client_id_from_destination_properties(self, _mock_detect):
        with patch(_GET_IAS_CLIENT_ID_LOB_PATCH, return_value="lob-client-id"):
            result = create_client(tenant_subdomain="my-tenant").get_ias_client_id()

        assert result == "lob-client-id"

    @_NO_CUSTOMER_CREDS
    def test_lob_raises_when_destination_not_found(self, _mock_detect):
        with patch(_GET_IAS_CLIENT_ID_LOB_PATCH, side_effect=AgentGatewaySDKError("IAS destination 'sap-managed-runtime-ias-eu10' not found")):
            with pytest.raises(AgentGatewaySDKError, match="IAS destination"):
                create_client(tenant_subdomain="my-tenant").get_ias_client_id()

    @_NO_CUSTOMER_CREDS
    def test_lob_raises_when_client_id_property_absent(self, _mock_detect):
        with patch(_GET_IAS_CLIENT_ID_LOB_PATCH, side_effect=AgentGatewaySDKError("does not contain a 'clientId' property")):
            with pytest.raises(AgentGatewaySDKError, match="clientId"):
                create_client(tenant_subdomain="my-tenant").get_ias_client_id()

    @_NO_CUSTOMER_CREDS
    def test_lob_raises_on_exception(self, _mock_detect):
        with patch(_GET_IAS_CLIENT_ID_LOB_PATCH, side_effect=EnvironmentError("APPFND_CONHOS_LANDSCAPE not set")):
            with pytest.raises(AgentGatewaySDKError, match="Could not resolve IAS client ID"):
                create_client(tenant_subdomain="my-tenant").get_ias_client_id()


class TestFindSdkError:
    """Tests for _find_sdk_error (preserves a clean SDK error buried in a group)."""

    def test_returns_bare_sdk_error(self):
        from sap_cloud_sdk.agentgateway.agw_client import _find_sdk_error
        from sap_cloud_sdk.agentgateway.exceptions import AgentGatewayServerError

        err = AgentGatewayServerError("boom", error_code=-32602)
        assert _find_sdk_error(err) is err

    def test_finds_sdk_error_in_nested_group(self):
        from sap_cloud_sdk.agentgateway.agw_client import _find_sdk_error
        from sap_cloud_sdk.agentgateway.exceptions import AgentGatewayServerError

        err = AgentGatewayServerError("boom", error_code=-32602)
        group = BaseExceptionGroup("outer", [BaseExceptionGroup("inner", [err])])
        found = _find_sdk_error(group)
        assert found is err
        assert found.error_code == -32602

    def test_returns_none_without_sdk_error(self):
        from sap_cloud_sdk.agentgateway.agw_client import _find_sdk_error

        group = BaseExceptionGroup("eg", [ValueError("x"), RuntimeError("y")])
        assert _find_sdk_error(group) is None
