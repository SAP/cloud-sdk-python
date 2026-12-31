"""Agent Gateway client implementation.

Framework-agnostic discovery and execution of MCP tools. Automatically
detects agent type (LoB vs Customer) based on credential file presence.

- LoB agents: Use BTP Destination Service for credentials
- Customer agents: Use file-based credentials mounted on pod with mTLS auth
"""

import asyncio
import logging
from typing import Callable

from sap_cloud_sdk.agentgateway.config import ClientConfig
from sap_cloud_sdk.agentgateway._customer import (
    call_mcp_tool_customer,
    detect_customer_agent_credentials,
    detect_transparent_credentials,
    exchange_user_token,
    get_mcp_tools_customer,
    get_system_token_mtls,
    load_customer_credentials,
    load_customer_credentials_from_env,
)
from sap_cloud_sdk.agentgateway._lob import (
    call_mcp_tool_lob,
    fetch_system_auth,
    fetch_user_auth,
    get_agent_cards_lob,
    get_ias_client_id_lob,
    get_mcp_tools_lob,
)
from sap_cloud_sdk.agentgateway._fragments import ConnectedSystem
from sap_cloud_sdk.agentgateway._models import (
    Agent,
    AgentCardFilter,
    AuthResult,
    MCPTool,
    MCPToolFilter,
)
from sap_cloud_sdk.core._tenant import _validate_tenant_subdomain
from sap_cloud_sdk.agentgateway.exceptions import AgentGatewaySDKError
from sap_cloud_sdk.agentgateway import _fragments
from sap_cloud_sdk.core.telemetry import Module, Operation, record_metrics
from sap_cloud_sdk.core.resilience.cache._cache import Cache
from sap_cloud_sdk.core.resilience.cache._config import CacheConfig
from sap_cloud_sdk.core.resilience.cache._isolation import IsolationStrategy
from dataclasses import replace

logger = logging.getLogger(__name__)

_LOG_TRANSPARENT_MODE = "Transparent mode credentials detected"


class AgentGatewayClient:
    """Client for discovering and invoking MCP tools via SAP Agent Gateway.

    Automatically detects agent type (LoB vs Customer) based on the
    presence of credential files.

    - LoB agents: Requires tenant_subdomain, uses BTP Destination Service
    - Customer agents: Uses file-based credentials with mTLS authentication.
      MCP servers are read from integrationDependencies in the credentials file.

    Example (LoB agent):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client(tenant_subdomain="my-tenant")

        # Discover tools
        tools = await agw_client.list_mcp_tools()

        # Invoke a tool
        result = await agw_client.call_mcp_tool(
            tool=tools[0],
            user_token="user-jwt",
            order_id="12345",
        )
        ```

    Example (Customer agent):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client()

        # Discover tools (reads all servers from credentials integrationDependencies)
        tools = await agw_client.list_mcp_tools()

        # Invoke a tool
        result = await agw_client.call_mcp_tool(
            tool=tools[0],
            user_token="user-jwt",
            cost_center="1000",
        )
        ```

    Example (auth for external use):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client(tenant_subdomain="my-tenant")

        # Get system-scoped auth (token + gateway URL)
        auth = await agw_client.get_system_auth()
        print(auth.access_token)  # raw JWT
        print(auth.gateway_url)   # "https://agw.example.com"

        # Get user-scoped auth (token exchange + gateway URL)
        auth = await agw_client.get_user_auth(user_token="user-jwt")
        print(auth.access_token)  # exchanged JWT with user identity
        print(auth.gateway_url)   # "https://agw.example.com"
        ```
    """

    def __init__(
        self,
        tenant_subdomain: str | Callable[[], str] | None = None,
        config: ClientConfig | None = None,
        cache_config: CacheConfig | None = None,
        _telemetry_source: Module | None = None,
    ):
        """Initialize the Agent Gateway client.

        Args:
            tenant_subdomain: Tenant subdomain for multi-tenant lookup.
                Can be a string or a callable returning a string.
                Required for LoB agents, ignored for Customer agents.
            config: Client configuration. Uses defaults if not provided.
            cache_config: Optional cache configuration. When provided the
                isolation_strategy is always overridden per cache (TENANT for
                system tokens, TENANT_USER for user tokens); AGW carries the
                authoritative isolation anchor in the cache key.
            _telemetry_source: Internal telemetry source identifier. Not intended for external use.
        """
        self._tenant_subdomain = tenant_subdomain
        self._config = config or ClientConfig()
        self._tenant_cache = Cache(
            self._build_cache_config(cache_config, IsolationStrategy.TENANT),
            module=Module.AGENTGATEWAY,
        )
        self._user_cache = Cache(
            self._build_cache_config(cache_config, IsolationStrategy.TENANT_USER),
            module=Module.AGENTGATEWAY,
        )
        self._telemetry_source = _telemetry_source

    @staticmethod
    def _build_cache_config(
        cache_config: CacheConfig | None, strategy: IsolationStrategy
    ) -> CacheConfig:
        return replace(cache_config or CacheConfig(), isolation_strategy=strategy)

    @staticmethod
    def _resolve_value(
        value: str | Callable[[], str] | None,
        error_message: str,
    ) -> str:
        """Resolve a value from string or callable.

        Args:
            value: String, callable returning string, or None.
            error_message: Error message if value is empty.

        Returns:
            Resolved string value.

        Raises:
            AgentGatewaySDKError: If resolved value is empty.
        """
        resolved = value() if not isinstance(value, str) and callable(value) else value

        if not resolved or not resolved.strip():
            raise AgentGatewaySDKError(error_message)

        return resolved

    def _resolve_tenant_subdomain(self) -> str:
        """Resolve tenant subdomain from string or callable."""
        resolved_tenant_subdomain = self._resolve_value(
            self._tenant_subdomain,
            "tenant_subdomain is required for LoB agent flow.",
        )
        _validate_tenant_subdomain(resolved_tenant_subdomain)
        return resolved_tenant_subdomain

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_GET_SYSTEM_AUTH)
    async def get_system_auth(self) -> AuthResult:
        """Get system-scoped authentication (client_credentials flow).

        Automatically detects agent type (LoB vs Customer) based on
        credential file presence.

        Returns:
            AuthResult with raw access token (JWT) and Agent Gateway URL.

        Raises:
            AgentGatewaySDKError: If tenant_subdomain is required but not
                provided (LoB), or if token acquisition fails.

        Example:
            ```python
            auth = await agw_client.get_system_auth()
            headers = {"Authorization": f"Bearer {auth.access_token}"}
            # auth.gateway_url is the Agent Gateway base URL
            ```
        """
        try:
            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                logger.info(
                    "Customer agent credentials detected at '%s'", credentials_path
                )
                credentials = load_customer_credentials(credentials_path)
                loop = asyncio.get_running_loop()
                token = await loop.run_in_executor(
                    None,
                    get_system_token_mtls,
                    credentials,
                    self._config.timeout,
                    self._tenant_cache,
                )
                return AuthResult(
                    access_token=token,
                    gateway_url=credentials.gateway_url,
                )

            # Check for transparent mode
            if detect_transparent_credentials():
                logger.info(_LOG_TRANSPARENT_MODE)
                credentials = load_customer_credentials_from_env()
                loop = asyncio.get_running_loop()
                token = await loop.run_in_executor(
                    None,
                    get_system_token_mtls,
                    credentials,
                    self._config.timeout,
                    self._tenant_cache,
                )
                return AuthResult(
                    access_token=token,
                    gateway_url=credentials.gateway_url,
                )

            tenant = self._resolve_tenant_subdomain()
            token, gateway_url = await fetch_system_auth(
                tenant,
                token_cache=self._tenant_cache,
            )
            return AuthResult(access_token=token, gateway_url=gateway_url)

        except AgentGatewaySDKError:
            raise
        except Exception as e:
            logger.exception("Unexpected error during system auth acquisition")
            raise AgentGatewaySDKError(f"System auth acquisition failed: {e}") from e

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_GET_USER_AUTH)
    async def get_user_auth(
        self, user_token: str | Callable[[], str] | None
    ) -> AuthResult:
        """Exchange a user token for AGW-scoped authentication (token exchange).

        Automatically detects agent type (LoB vs Customer) based on
        credential file presence.

        Args:
            user_token: User's JWT for principal propagation.
                Can be a string or a callable returning a string.

        Returns:
            AuthResult with raw access token (JWT, user identity embedded)
            and Agent Gateway URL.

        Raises:
            AgentGatewaySDKError: If user_token is empty, or tenant_subdomain
                is required but not provided (LoB), or if token exchange fails.

        Example:
            ```python
            auth = await agw_client.get_user_auth(user_token="user-jwt")
            headers = {"Authorization": f"Bearer {auth.access_token}"}
            # auth.gateway_url is the Agent Gateway base URL
            ```
        """
        try:
            resolved_user_token = self._resolve_value(
                user_token,
                "user_token is required for token exchange.",
            )

            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                logger.info(
                    "Customer agent credentials detected at '%s'", credentials_path
                )
                credentials = load_customer_credentials(credentials_path)
                loop = asyncio.get_running_loop()
                token = await loop.run_in_executor(
                    None,
                    exchange_user_token,
                    credentials,
                    resolved_user_token,
                    self._config.timeout,
                    self._user_cache,
                )
                result = AuthResult(
                    access_token=token,
                    gateway_url=credentials.gateway_url,
                )
                logger.info(
                    "User auth token obtained — gateway: '%s'", result.gateway_url
                )
                return result

            # Check for transparent mode
            if detect_transparent_credentials():
                logger.info(_LOG_TRANSPARENT_MODE)
                credentials = load_customer_credentials_from_env()
                loop = asyncio.get_running_loop()
                token = await loop.run_in_executor(
                    None,
                    exchange_user_token,
                    credentials,
                    resolved_user_token,
                    self._config.timeout,
                    self._user_cache,
                )
                result = AuthResult(
                    access_token=token,
                    gateway_url=credentials.gateway_url,
                )
                logger.info(
                    "User auth token obtained — gateway: '%s'", result.gateway_url
                )
                return result

            tenant = self._resolve_tenant_subdomain()
            token, gateway_url = await fetch_user_auth(
                resolved_user_token,
                tenant,
                token_cache=self._user_cache,
            )
            result = AuthResult(access_token=token, gateway_url=gateway_url)
            logger.info("User auth token obtained — gateway: '%s'", result.gateway_url)
            return result

        except AgentGatewaySDKError:
            raise
        except Exception as e:
            logger.exception("Unexpected error during user auth exchange")
            raise AgentGatewaySDKError(f"User auth exchange failed: {e}") from e

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_GET_IAS_CLIENT_ID)
    def get_ias_client_id(self) -> str:
        """Read the IAS client ID.

        Automatically detects agent type (LoB vs Customer) based on
        credential file presence.

        - Customer agents: Returns ``client_id`` directly from the credentials file.
        - LoB agents: Fetches the IAS destination
          (``sap-managed-runtime-ias-{landscape}``) at provider subaccount level
          and returns the ``clientId`` destination property.

        Returns:
            The IAS client ID string.

        Raises:
            AgentGatewaySDKError: If the IAS client ID cannot be resolved.
        """
        try:
            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                logger.info(
                    "Customer agent credentials detected at '%s'", credentials_path
                )
                credentials = load_customer_credentials(credentials_path)
                if not credentials.client_id:
                    raise AgentGatewaySDKError(
                        "Customer agent credentials file does not contain a 'client_id'"
                    )
                return credentials.client_id

            # LoB flow — read clientId from the IAS destination properties
            return get_ias_client_id_lob()
        except AgentGatewaySDKError:
            raise
        except Exception as e:
            raise AgentGatewaySDKError(f"Could not resolve IAS client ID: {e}") from e

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_LIST_MCP_TOOLS)
    async def list_mcp_tools(
        self,
        user_token: str | Callable[[], str] | None = None,
        filter: MCPToolFilter | None = None,
    ) -> list[MCPTool]:
        """List all MCP tools from MCP servers.

        Automatically detects agent type (LoB vs Customer) based on
        credential file presence.

        For LoB agents: Uses Phase 1 auth (client-scoped) via BTP Destination Service.
            Tools are auto-discovered from destination fragments.
            If user_token is provided, uses Phase 2 auth (user-scoped) instead.
        For Customer agents: Uses mTLS client credentials.
            Tools are discovered from all servers in credentials integrationDependencies.
            If user_token is provided, uses token exchange (jwt-bearer) instead of
            system token.

        Args:
            user_token: User's JWT for principal propagation.
                Can be a string or a callable returning a string.
                If provided, uses user-scoped auth instead of system auth.
            filter: Optional filter to narrow results by tool name, ORD ID, or
                global tenant ID. If None or empty, all tools are included.
                See :class:`MCPToolFilter` for supported fields.

        Returns:
            List of MCPTool objects from all MCP servers.

        Raises:
            AgentGatewaySDKError: If credential loading or token acquisition fails.

        Example:
            ```python
            tools = await agw_client.list_mcp_tools()
            for tool in tools:
                print(f"{tool.name}: {tool.description}")

            # With user token for principal propagation:
            tools = await agw_client.list_mcp_tools(user_token="user-jwt")

            # With filters
            from sap_cloud_sdk.agentgateway import MCPToolFilter
            tools = await agw_client.list_mcp_tools(
                filter=MCPToolFilter(
                    names=["get-sales-order"],
                    ord_ids=["sap.s4:apiAccess:salesOrder:v1"],
                    gtids=["<gtid>"],
                )
            )
            ```
        """
        try:
            if user_token:
                auth = await self.get_user_auth(user_token)
            else:
                auth = await self.get_system_auth()

            # Check for customer agent credentials
            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                logger.info(
                    "Customer agent credentials detected at '%s'", credentials_path
                )
                credentials = load_customer_credentials(credentials_path)
                return await get_mcp_tools_customer(
                    credentials,
                    auth.access_token,
                    self._config.timeout,
                    filter=filter,
                    max_concurrent_tasks=self._config.max_concurrent_tasks,
                )

            # Check for transparent mode
            if detect_transparent_credentials():
                logger.info(_LOG_TRANSPARENT_MODE)
                credentials = load_customer_credentials_from_env()
                return await get_mcp_tools_customer(
                    credentials,
                    auth.access_token,
                    self._config.timeout,
                    filter=filter,
                    max_concurrent_tasks=self._config.max_concurrent_tasks,
                )

            # LoB flow - requires tenant_subdomain
            tenant = self._resolve_tenant_subdomain()
            return await get_mcp_tools_lob(
                tenant,
                auth.access_token,
                self._config.timeout,
                auth.gateway_url,
                filter=filter,
                max_concurrent_tasks=self._config.max_concurrent_tasks,
                allowed_tool_hosts=self._config.allowed_tool_hosts,
            )

        except AgentGatewaySDKError:
            raise
        except Exception as e:
            logger.exception("Unexpected error during tool discovery")
            cause = _unwrap_exception_group(e)
            raise AgentGatewaySDKError(f"Tool discovery failed: {cause}") from e

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_LIST_AGENT_CARDS)
    async def list_agent_cards(
        self,
        filter: AgentCardFilter | None = None,
    ) -> list[Agent]:
        """List A2A agents and their agent cards from Agent Gateway.

        Discovers destination fragments labelled as A2A agents and fetches the
        agent card from each agent's well-known endpoint. Only available for
        LoB agents.

        Args:
            filter: Optional filter to narrow results by fragment name or ORD ID.
                If None or empty, all A2A fragments are included.

        Returns:
            List of Agent objects, each containing the fragment name, ORD ID,
            and the fetched AgentCard.

        Raises:
            AgentGatewaySDKError: If tenant_subdomain is not provided,
                or if fragment discovery or agent card fetch fails.

        Example:
            ```python
            from sap_cloud_sdk.agentgateway import AgentCardFilter

            # All agents
            agents = await agw_client.list_agent_cards()

            # With filters
            agents = await agw_client.list_agent_cards(
                filter=AgentCardFilter(
                    agent_names=["Sample Agent"],
                    ord_ids=["sap.s4:apiAccess:agent:v1"],
                )
            )
            ```
        """
        try:
            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                # TODO: Add customer agent flow for list_agent_cards.
                # Customer agents should discover A2A agents from integrationDependencies
                # in the credentials file (similar to get_mcp_tools_customer) and fetch
                # agent cards using the credentials gateway_url.
                raise AgentGatewaySDKError(
                    "list_agent_cards is not yet supported for customer agents."
                )

            tenant = self._resolve_tenant_subdomain()
            auth = await self.get_system_auth()
            return await get_agent_cards_lob(
                tenant,
                auth.access_token,
                self._config.timeout,
                filter=filter,
                max_concurrent_tasks=self._config.max_concurrent_tasks,
            )
        except AgentGatewaySDKError:
            raise
        except Exception as e:
            logger.exception("Unexpected error during agent card discovery")
            raise AgentGatewaySDKError(f"Agent card discovery failed: {e}") from e

    @record_metrics(
        Module.AGENTGATEWAY, Operation.AGENTGATEWAY_LIST_ACTIVE_INTEGRATIONS
    )
    def list_active_integrations(self) -> list[ConnectedSystem]:
        """List all active backend system integrations for the current tenant.

        Returns the connected backend systems (e.g. SAP PCE, SAP S/4HANA) that
        are currently active for this tenant. Use this to determine which systems
        are connected and which GTIDs to pass when loading MCP tools.

        Only available for LoB agents. Customer agents should use the
        ``integrationDependencies`` field in their credentials file instead.

        Requires tenant_subdomain to be configured on the client.

        Returns:
            List of ConnectedSystem dicts, each with:
                - global_tenant_id: GTID of the connected partner system.
                - system_type: Application namespace (e.g. "sap.pce", "sap.s4").
                - integration_dependency: ORD ID fulfilled by this integration.
            Returns empty list if no active integrations exist.

        Raises:
            AgentGatewaySDKError: If tenant_subdomain is not configured, or
                if called from a customer agent context.

        Example:
            ```python
            integrations = agw_client.list_active_integrations()
            gtids = [i["global_tenant_id"] for i in integrations]
            tools = await agw_client.list_mcp_tools(
                filter=MCPToolFilter(gtids=gtids)
            )
            ```
        """
        credentials_path = detect_customer_agent_credentials()
        if credentials_path:
            raise AgentGatewaySDKError(
                "list_active_integrations is not supported for customer agents."
            )
        if detect_transparent_credentials():
            raise AgentGatewaySDKError(
                "list_active_integrations is not supported for customer agents."
            )
        tenant = self._resolve_tenant_subdomain()
        return _fragments._list_active_integrations(tenant)

    @record_metrics(Module.AGENTGATEWAY, Operation.AGENTGATEWAY_CALL_MCP_TOOL)
    async def call_mcp_tool(
        self,
        tool: MCPTool,
        user_token: str | Callable[[], str] | None = None,
        **kwargs,
    ) -> str:
        """Invoke an MCP tool.

        Automatically detects agent type (LoB vs Customer) based on
        credential file presence.

        For LoB agents: If user_token is provided, uses Phase 2 auth (user-scoped)
            via BTP Destination Service token exchange, so LoB systems see the user
            identity. Otherwise uses Phase 1 auth (client-scoped, no principal
            propagation).
        For Customer agents: If user_token is provided, uses mTLS + jwt-bearer grant
            to exchange it for an AGW-scoped token with user identity preserved.
            Otherwise uses the mTLS system token (no principal propagation).

        Args:
            tool: MCPTool object (from list_mcp_tools).
            user_token: Optional user JWT for principal propagation.
                Can be a string or a callable returning a string.
                If omitted, the tool is invoked with system auth.
            **kwargs: Tool input parameters (passed directly to the tool).

        Returns:
            Tool execution result as string.

        Raises:
            AgentGatewaySDKError: If tenant_subdomain is required but not provided
                (LoB flow), or if token acquisition/exchange or tool invocation fails.

        Example:
            ```python
            # Note: kwargs are tool-specific input parameters.
            tools = await agw_client.list_mcp_tools()

            # With principal propagation:
            result = await agw_client.call_mcp_tool(
                tool=tools[0],
                user_token="user-jwt",
                order_id="12345",
            )

            # With system auth (no user context):
            result = await agw_client.call_mcp_tool(tool=tools[0], order_id="12345")
            ```
        """
        try:
            # Resolve user_token if provided
            if user_token:
                auth = await self.get_user_auth(user_token)
            else:
                auth = await self.get_system_auth()

            # Check for customer agent credentials
            credentials_path = detect_customer_agent_credentials()
            if credentials_path:
                logger.debug(
                    "Customer agent credentials detected at '%s'", credentials_path
                )

                return await call_mcp_tool_customer(
                    tool,
                    auth.access_token,
                    self._config.timeout,
                    auth.gateway_url,
                    **kwargs,
                )

            # Check for transparent mode
            if detect_transparent_credentials():
                logger.debug(_LOG_TRANSPARENT_MODE)

                return await call_mcp_tool_customer(
                    tool,
                    auth.access_token,
                    self._config.timeout,
                    auth.gateway_url,
                    **kwargs,
                )

            return await call_mcp_tool_lob(
                tool,
                auth.access_token,
                self._config.timeout,
                auth.gateway_url,
                self._config.allowed_tool_hosts,
                **kwargs,
            )

        except AgentGatewaySDKError:
            raise
        except Exception as e:
            tool_label = tool if isinstance(tool, str) else tool.name
            sdk_error = _find_sdk_error(e)
            if sdk_error is not None:
                logger.info(
                    "Surfacing Agent Gateway error for tool '%s': %s",
                    tool_label,
                    sdk_error,
                )
                raise sdk_error from e
            logger.exception("Unexpected error during tool invocation")
            cause = _unwrap_exception_group(e)
            raise AgentGatewaySDKError(
                f"Tool invocation failed for '{tool_label}': {cause}"
            ) from e


def _find_sdk_error(exc: BaseException) -> AgentGatewaySDKError | None:
    """Return the first AgentGatewaySDKError carried by exc (bare or inside a
    possibly-nested ExceptionGroup), or None."""
    if isinstance(exc, AgentGatewaySDKError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            found = _find_sdk_error(inner)
            if found is not None:
                return found
    return None


def _unwrap_exception_group(exc: BaseException) -> BaseException:
    """Unwrap nested ExceptionGroups to present meaningful error messages."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def create_client(
    tenant_subdomain: str | Callable[[], str] | None = None,
    config: ClientConfig | None = None,
    cache_config: CacheConfig | None = None,
    *,
    _telemetry_source: Module | None = None,
) -> AgentGatewayClient:
    """Create an Agent Gateway client for discovering and invoking MCP tools.

    Automatically detects agent type (LoB vs Customer) based on
    credential file presence.

    Args:
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
            Can be a string or a callable returning a string.
            Required for LoB agents, ignored for Customer agents.
        config: Client configuration. Uses defaults if not provided.
        cache_config: Optional cache configuration. The isolation_strategy
            is always forced per cache (TENANT for system tokens, TENANT_USER
            for user tokens) regardless of what is provided.
        _telemetry_source: Internal telemetry source identifier. Not intended for external use.

    Returns:
        AgentGatewayClient instance.

    Example (LoB agent):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client(tenant_subdomain="my-tenant")

        # Discover tools
        tools = await agw_client.list_mcp_tools()

        # Invoke a tool
        # Note: kwargs are tool-specific input parameters.
        # Check tool.input_schema for expected parameters.
        result = await agw_client.call_mcp_tool(
            tool=tools[0],
            user_token="user-jwt",
            order_id="12345",  # example tool-specific parameter
        )
        ```

    Example (Customer agent):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client()

        # Discover tools (reads all servers from credentials integrationDependencies)
        tools = await agw_client.list_mcp_tools()

        # Invoke a tool
        # Note: kwargs are tool-specific input parameters.
        # Check tool.input_schema for expected parameters.
        result = await agw_client.call_mcp_tool(
            tool=tools[0],
            user_token="user-jwt",
            cost_center="1000",  # example tool-specific parameter
        )
        ```

    Example (auth fetching):
        ```python
        from sap_cloud_sdk.agentgateway import create_client

        agw_client = create_client(tenant_subdomain="my-tenant")

        # Get auth for external use
        auth = await agw_client.get_system_auth()
        user_auth = await agw_client.get_user_auth(user_token="user-jwt")
        ```
    """
    return AgentGatewayClient(
        tenant_subdomain=tenant_subdomain,
        config=config,
        cache_config=cache_config,
        _telemetry_source=_telemetry_source,
    )
