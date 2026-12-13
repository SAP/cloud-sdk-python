"""LoB agent flow - BTP Destination Service based.

LoB agents use BTP Destination Service for credential management:
- Phase 1 (discovery): Client credentials from destination (subscriber.ias fragment)
- Phase 2 (execution): Token exchange with user_token (subscriber.ias.user fragment)
"""

import asyncio
import logging
import os
import uuid

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

try:
    from mcp.shared.exceptions import McpError
except ImportError:
    from mcp.shared.exceptions import MCPError as McpError  # type: ignore[no-redef]  # ty: ignore[unresolved-import]
from sap_cloud_sdk.agentgateway.config import DEFAULT_MAX_CONCURRENT_TASKS
from sap_cloud_sdk.destination import (
    create_client as create_destination_client,
    ConsumptionLevel,
    ConsumptionOptions,
    Destination,
)
from sap_cloud_sdk.core.telemetry import Module

from sap_cloud_sdk.agentgateway._fragments import (
    LABEL_KEY,
    FragmentLabel,
    get_ias_fragment_name,
    get_ias_user_fragment_name,
    list_a2a_fragments,
    list_mcp_fragments,
)
from sap_cloud_sdk.agentgateway._compat import (
    find_malformed_result_error,
    find_mcp_error,
    mcp_input_schema,
    mcp_is_error,
    mcp_output_schema,
    mcp_read_timeout,
    mcp_server_name,
)
from sap_cloud_sdk.agentgateway._models import (
    Agent,
    AgentCard,
    AgentCardFilter,
    JsonRpcError,
    MCPTool,
    MCPToolFilter,
)
from sap_cloud_sdk.agentgateway._token_cache import _GatewayUrlCache, _TokenCache
from sap_cloud_sdk.agentgateway._url import _require_same_origin
from sap_cloud_sdk.agentgateway.exceptions import (
    AgentGatewaySDKError,
    AgentGatewayServerError,
    MCPServerNotFoundError,
)

logger = logging.getLogger(__name__)

_DESTINATION_INSTANCE = "default"


def _system_scope_key(tenant_subdomain: str) -> str:
    """Build the cache scope key for tenant-scoped system auth."""
    return f"lob-system::{tenant_subdomain}"


def _user_scope_key(tenant_subdomain: str) -> str:
    """Build the cache scope key for tenant-scoped user auth."""
    return f"lob-user::{tenant_subdomain}"


def _ias_dest_name() -> str:
    """Get IAS destination name based on landscape.

    Returns:
        Destination name in format: sap-managed-runtime-ias-{landscape}

    Raises:
        EnvironmentError: If APPFND_CONHOS_LANDSCAPE is not set.
    """
    landscape = os.environ.get("APPFND_CONHOS_LANDSCAPE")
    if not landscape:
        raise EnvironmentError(
            "APPFND_CONHOS_LANDSCAPE environment variable is not set"
        )
    return f"sap-managed-runtime-ias-{landscape}"


def _fetch_auth_token(
    dest_name: str,
    tenant_subdomain: str,
    options: ConsumptionOptions | None = None,
) -> tuple[str, str]:
    """Fetch auth token and gateway URL from destination service.

    Extracts the raw JWT from the Authorization header value returned by the
    destination service (e.g. strips the "Bearer " prefix from "Bearer <jwt>"),
    and the gateway URL from the destination's URL property.

    Args:
        dest_name: Destination name.
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
        options: Consumption options (fragment_name, user_token).

    Returns:
        Tuple of (raw_jwt, gateway_url).

    Raises:
        MCPServerNotFoundError: If no auth token is returned.
    """
    client = create_destination_client(
        instance=_DESTINATION_INSTANCE,
        _telemetry_source=Module.AGENTGATEWAY,
    )
    dest = client.get_destination(
        dest_name,
        level=ConsumptionLevel.PROVIDER_SUBACCOUNT,
        options=options,
        tenant=tenant_subdomain,
    )

    if not dest or not isinstance(dest, Destination) or not dest.auth_tokens:
        raise MCPServerNotFoundError(
            f"No auth token returned for destination '{dest_name}'"
        )

    auth_token = dest.auth_tokens[0]
    header_value = auth_token.http_header.get("value") or ""
    if not header_value:
        raise MCPServerNotFoundError(f"Empty auth header for destination '{dest_name}'")

    # Strip "Bearer " prefix — AuthResult.access_token is always a raw JWT
    raw_token = header_value.removeprefix("Bearer ").strip()

    gateway_url = (dest.url or "").rstrip("/")

    return raw_token, gateway_url


def get_ias_client_id_lob() -> str:
    """Read the IAS client ID from the IAS destination properties (LoB flow).

    Fetches the IAS destination (``sap-managed-runtime-ias-{landscape}``)
    at provider subaccount level with ``$skipTokenRetrieval=true`` so only
    destination properties are returned — no auth token exchange is performed.

    Returns:
        The IAS client ID string, or ``""`` if the ``clientId`` property is absent.

    Raises:
        EnvironmentError: If ``APPFND_CONHOS_LANDSCAPE`` is not set.
        AgentGatewaySDKError: If the IAS destination is not found.
        Any exception raised by the destination client.
    """
    dest_name = _ias_dest_name()
    client = create_destination_client(
        instance=_DESTINATION_INSTANCE,
        _telemetry_source=Module.AGENTGATEWAY,
    )
    dest = client.get_destination(
        dest_name,
        level=ConsumptionLevel.PROVIDER_SUBACCOUNT,
        options=ConsumptionOptions(skip_token_retrieval=True),
    )
    if not dest or not isinstance(dest, Destination):
        raise AgentGatewaySDKError(f"IAS destination '{dest_name}' not found")
    client_id = dest.properties.get("clientId", "")
    if not client_id:
        raise AgentGatewaySDKError(
            f"IAS destination '{dest_name}' does not contain a 'clientId' property"
        )
    return client_id


async def fetch_system_auth(
    tenant_subdomain: str,
    token_cache: _TokenCache | None = None,
    gateway_url_cache: _GatewayUrlCache | None = None,
) -> tuple[str, str]:
    """Fetch system-scoped auth (Phase 1 - client credentials).

    Looks up the IAS fragment (subscriber.ias label) and uses it to acquire
    a client-credentials token via BTP Destination Service.

    Args:
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
        token_cache: Optional token cache used to reuse still-valid system
            tokens.
        gateway_url_cache: Optional cache for gateway URLs associated with the
            cached system-token scope.

    Returns:
        Tuple of `(raw_access_token, gateway_url)`, fetched or served from cache.

    Raises:
        MCPServerNotFoundError: If no IAS fragment or auth token is found.
    """
    scope_key = _system_scope_key(tenant_subdomain)
    if (token_cache is None) != (gateway_url_cache is None):
        raise ValueError(
            "token_cache and gateway_url_cache must both be provided or both be None"
        )
    if token_cache and gateway_url_cache is not None:
        cached_token = token_cache.get_system_token(scope_key)
        cached_gateway_url = gateway_url_cache.get(scope_key)
        if cached_token and cached_gateway_url:
            logger.debug("Using cached system auth for tenant '%s'", tenant_subdomain)
            return cached_token, cached_gateway_url

    loop = asyncio.get_running_loop()

    def _fetch_system_auth_sync():
        ias_fragment_name = get_ias_fragment_name(tenant_subdomain)
        dest_name = _ias_dest_name()
        logger.debug(
            "Fetching system auth — destination: '%s', fragment: '%s', tenant: '%s'",
            dest_name,
            ias_fragment_name,
            tenant_subdomain,
        )

        options = ConsumptionOptions(
            fragment_name=ias_fragment_name,
            fragment_level=ConsumptionLevel.INSTANCE,
        )

        return _fetch_auth_token(dest_name, tenant_subdomain, options)

    token, gateway_url = await loop.run_in_executor(None, _fetch_system_auth_sync)

    if token_cache:
        token_cache.set_system_token(
            token,
            token_cache.compute_expires_at_from_bearer(token),
            scope_key,
        )
    if gateway_url_cache is not None:
        gateway_url_cache[scope_key] = gateway_url

    return token, gateway_url


async def fetch_user_auth(
    user_token: str,
    tenant_subdomain: str,
    token_cache: _TokenCache | None = None,
    gateway_url_cache: _GatewayUrlCache | None = None,
) -> tuple[str, str]:
    """Fetch user-scoped auth (Phase 2 - token exchange).

    Looks up the IAS user fragment (subscriber.ias.user label) and uses it
    together with the user_token to perform a token exchange via BTP
    Destination Service.

    Args:
        user_token: User's JWT for principal propagation.
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
        token_cache: Optional token cache used to reuse still-valid exchanged
            user tokens.
        gateway_url_cache: Optional cache for gateway URLs associated with the
            cached user-token scope.

    Returns:
        Tuple of `(raw_access_token, gateway_url)`, fetched or served from cache.

    Raises:
        MCPServerNotFoundError: If no IAS user fragment or auth token is found.
    """
    scope_key = _user_scope_key(tenant_subdomain)
    if (token_cache is None) != (gateway_url_cache is None):
        raise ValueError(
            "token_cache and gateway_url_cache must both be provided or both be None"
        )
    if token_cache and gateway_url_cache is not None:
        cached_token = token_cache.get_user_token(user_token, scope_key)
        cached_gateway_url = gateway_url_cache.get(scope_key)
        if cached_token and cached_gateway_url:
            logger.debug("Using cached user auth for tenant '%s'", tenant_subdomain)
            return cached_token, cached_gateway_url

    loop = asyncio.get_running_loop()

    def _fetch_user_auth_sync():
        ias_user_fragment_name = get_ias_user_fragment_name(tenant_subdomain)
        dest_name = _ias_dest_name()

        logger.info(
            "Exchanging user auth — destination: '%s', fragment: '%s', tenant: '%s'",
            dest_name,
            ias_user_fragment_name,
            tenant_subdomain,
        )

        options = ConsumptionOptions(
            user_token=user_token,
            fragment_name=ias_user_fragment_name,
            fragment_level=ConsumptionLevel.INSTANCE,
        )

        return _fetch_auth_token(dest_name, tenant_subdomain, options)

    token, gateway_url = await loop.run_in_executor(None, _fetch_user_auth_sync)

    if token_cache:
        token_cache.set_user_token(
            user_token,
            token,
            token_cache.compute_expires_at_from_bearer(token),
            scope_key,
        )
    if gateway_url_cache is not None:
        gateway_url_cache[scope_key] = gateway_url

    return token, gateway_url


def _log_mcp_server_error(fragment_name: str, exc: BaseException) -> None:
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            _log_mcp_server_error(fragment_name, inner)
        return
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.text
        except httpx.ResponseNotRead:
            body = None
        rpc_error = JsonRpcError.parse(body) if body else None
        if rpc_error:
            logger.error(
                "Failed to load tools from fragment '%s' — %s returned HTTP %d [JSON-RPC %d]: %s",
                fragment_name,
                exc.request.url,
                exc.response.status_code,
                rpc_error.code,
                rpc_error.message,
            )
        else:
            logger.error(
                "Failed to load tools from fragment '%s' — %s returned HTTP %d: %s",
                fragment_name,
                exc.request.url,
                exc.response.status_code,
                body[:500] if body else "(response body not available)",
            )
    elif isinstance(exc, McpError):
        logger.error(
            "Failed to load tools from fragment '%s' — JSON-RPC %d: %s",
            fragment_name,
            exc.error.code,
            exc.error.message,
        )
    else:
        logger.error(
            "Failed to load tools from fragment '%s' — %s: %s",
            fragment_name,
            type(exc).__name__,
            exc,
            exc_info=exc,
        )


async def list_server_tools(
    dest_url: str,
    auth_token: str,
    fragment_name: str,
    timeout: float,
    gateway_url: str,
    allowed_tool_hosts: tuple[str, ...] = (),
) -> list[MCPTool]:
    """List tools from a single MCP server.

    Args:
        dest_url: MCP endpoint URL.
        auth_token: Raw access token for the request.
        fragment_name: Fragment name for reference.
        timeout: HTTP timeout in seconds for the MCP server call.
        gateway_url: Trusted gateway origin; dest_url is pinned to it before the
            token is attached.
        allowed_tool_hosts: Additional permitted hosts (LoB escape hatch).

    Returns:
        List of MCPTool objects from this server.

    Raises:
        AgentGatewaySDKError: If dest_url is not pinned to the gateway origin.
    """
    _require_same_origin(dest_url, gateway_url, extra_allowed_hosts=allowed_tool_hosts)
    async with httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {auth_token}",
            "x-correlation-id": str(uuid.uuid4()),
        },
        timeout=timeout,
    ) as http_client:
        async with streamable_http_client(dest_url, http_client=http_client) as (
            read,
            write,
            *_,
        ):
            async with ClientSession(
                read,
                write,
                read_timeout_seconds=mcp_read_timeout(timeout),  # ty: ignore[invalid-argument-type]
            ) as session:
                init_result = await session.initialize()
                server_name = mcp_server_name(init_result) or fragment_name
                result = await session.list_tools()
                tools = result.tools or []
                if not tools:
                    logger.info(
                        "No tools returned by AGW for fragment '%s'", fragment_name
                    )
                return [
                    MCPTool(
                        name=t.name,
                        server_name=server_name,
                        description=t.description or "",
                        input_schema=mcp_input_schema(t),
                        output_schema=mcp_output_schema(t),
                        url=dest_url,
                        fragment_name=fragment_name,
                    )
                    for t in tools
                ]


async def get_mcp_tools_lob(
    tenant_subdomain: str,
    system_token: str,
    timeout: float,
    gateway_url: str,
    filter: MCPToolFilter | None = None,
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
    allowed_tool_hosts: tuple[str, ...] = (),
) -> list[MCPTool]:
    """List all MCP tools using LoB flow (destination-based).

    Uses a pre-fetched system token for authentication against MCP servers.

    Args:
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
        system_token: Pre-fetched raw system token (from get_system_auth).
        timeout: HTTP timeout in seconds for MCP server calls.
        gateway_url: Trusted gateway origin; each fragment URL is pinned to it
            before the token is attached.
        filter: Optional MCPToolFilter narrowing results by tool name or ORD ID.
            If None or empty, all tools are included.
        max_concurrent_tasks: Maximum number of fragment fetches that run
            concurrently. Defaults to 15.
        allowed_tool_hosts: Additional permitted hosts (LoB escape hatch).

    Returns:
        List of MCPTool objects from all MCP servers.
    """
    start_time = asyncio.get_event_loop().time()
    f = filter or MCPToolFilter()
    tools: list[MCPTool] = []
    loop = asyncio.get_running_loop()

    logger.info("Listing MCP fragments for tenant '%s'", tenant_subdomain)

    fragments = await loop.run_in_executor(None, list_mcp_fragments, tenant_subdomain)

    if not fragments:
        logger.debug(
            "No MCP fragments found (label %s=%s)", LABEL_KEY, FragmentLabel.MCP.value
        )
        return tools

    # Pre-fetch filter: ORD ID is extractable from the URL without fetching tools
    if f.ord_ids:
        ord_ids_set = set(f.ord_ids)
        fragments = [
            fr
            for fr in fragments
            if _ord_id_from_url(
                fr.properties.get("URL") or fr.properties.get("url") or ""
            )
            in ord_ids_set
        ]

    # Collect fragments that have a valid URL; skip and warn the rest up front
    tasks: list[tuple[str, str]] = []
    for fragment in fragments:
        fragment_name = fragment.name
        mcp_url = fragment.properties.get("URL") or fragment.properties.get("url")
        if not mcp_url:
            logger.warning(
                "Fragment '%s' has no URL property — skipping", fragment_name
            )
            continue
        try:
            _require_same_origin(
                mcp_url, gateway_url, extra_allowed_hosts=allowed_tool_hosts
            )
        except AgentGatewaySDKError as exc:
            logger.warning(
                "Fragment '%s' URL is not pinned to the gateway origin — skipping: %s",
                fragment_name,
                exc,
            )
            continue
        tasks.append((fragment_name, mcp_url))

    # Fetch all fragments concurrently; isolate per-fragment failures
    semaphore = asyncio.Semaphore(max_concurrent_tasks)

    async def _guarded_mcp(mcp_url: str, fragment_name: str) -> list[MCPTool]:
        async with semaphore:
            return await list_server_tools(
                mcp_url,
                system_token,
                fragment_name,
                timeout,
                gateway_url,
                allowed_tool_hosts,
            )

    results = await asyncio.gather(
        *(_guarded_mcp(mcp_url, fragment_name) for fragment_name, mcp_url in tasks),
        return_exceptions=True,
    )

    for (fragment_name, _), result in zip(tasks, results):
        if isinstance(result, BaseException):
            _log_mcp_server_error(fragment_name, result)
        else:
            tools.extend(result)
            logger.debug(
                "Loaded %d tool(s) from fragment '%s'", len(result), fragment_name
            )

    # Post-fetch filter: tool names are only known after fetching
    if f.names:
        names_set = set(f.names)
        tools = [t for t in tools if t.name in names_set]

    elapsed = asyncio.get_event_loop().time() - start_time
    logger.info(
        "Loaded %d MCP tool(s) from %d fragment(s) in %.2fs",
        len(tools),
        len(tasks),
        elapsed,
    )
    return tools


async def call_mcp_tool_lob(
    tool: MCPTool,
    user_auth_token: str,
    timeout: float,
    gateway_url: str,
    allowed_tool_hosts: tuple[str, ...] = (),
    **kwargs,
) -> str:
    """Invoke an MCP tool using LoB flow (destination-based).

    Uses a pre-fetched user token for principal propagation.

    Args:
        tool: MCPTool object (from list_mcp_tools).
        user_auth_token: Pre-fetched raw user token (from get_user_auth).
        timeout: HTTP timeout in seconds for the MCP server call.
        gateway_url: Trusted gateway origin; tool.url is pinned to it before the
            token is attached.
        allowed_tool_hosts: Additional permitted hosts (LoB escape hatch).
        **kwargs: Tool input parameters.

    Returns:
        Tool execution result as string.

    Raises:
        AgentGatewaySDKError: If tool.url is not pinned to the gateway origin.
    """
    _require_same_origin(tool.url, gateway_url, extra_allowed_hosts=allowed_tool_hosts)
    async with httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {user_auth_token}",
            "x-correlation-id": str(uuid.uuid4()),
        },
        timeout=timeout,
    ) as http_client:
        async with streamable_http_client(tool.url, http_client=http_client) as (
            read,
            write,
            *_,
        ):
            read_timeout = mcp_read_timeout(timeout)
            async with ClientSession(
                read,
                write,
                read_timeout_seconds=read_timeout,  # ty: ignore[invalid-argument-type]
            ) as session:
                await session.initialize()
                try:
                    result = await session.call_tool(
                        tool.name,
                        kwargs,
                        read_timeout_seconds=read_timeout,  # ty: ignore[invalid-argument-type]
                    )
                except (McpError, BaseExceptionGroup, AttributeError) as exc:
                    mcp_error = find_mcp_error(exc)
                    if mcp_error is not None:
                        logger.warning(
                            "Tool '%s' on '%s' (server '%s') failed with MCP protocol "
                            "error: code=%s message=%s",
                            tool.name,
                            tool.url,
                            tool.server_name,
                            mcp_error.error.code,
                            mcp_error.error.message,
                        )
                        raise AgentGatewayServerError(
                            mcp_error.error.message, error_code=mcp_error.error.code
                        ) from exc

                    malformed = find_malformed_result_error(exc)
                    if malformed is not None:
                        logger.warning(
                            "Tool '%s' on '%s' (server '%s') returned a malformed or "
                            "empty result from the gateway; the MCP client received no "
                            "parseable CallToolResult (raw cause: %s: %s)",
                            tool.name,
                            tool.url,
                            tool.server_name,
                            type(malformed).__name__,
                            malformed,
                        )
                        raise AgentGatewayServerError(
                            f"Tool '{tool.name}' on '{tool.url}' returned a malformed "
                            f"or empty result from the gateway"
                        ) from exc

                    logger.error(
                        "Tool '%s' on '%s' (server '%s') raised an unhandled error "
                        "during invocation: %s: %s",
                        tool.name,
                        tool.url,
                        tool.server_name,
                        type(exc).__name__,
                        exc,
                    )
                    raise
                if result is None:
                    raise AgentGatewayServerError(
                        f"Tool '{tool.name}' on '{tool.url}' returned None"
                    )

                text = (
                    str(getattr(result.content[0], "text", ""))
                    if result.content
                    else ""
                )

                if mcp_is_error(result):
                    logger.warning(
                        "Tool '%s' on '%s' returned an error: %s",
                        tool.name,
                        tool.url,
                        text,
                    )
                    raise AgentGatewayServerError(
                        f"Tool '{tool.name}' returned an error: {text}"
                    )

                if not result.content:
                    logger.warning(
                        "Tool '%s' on '%s' returned empty content", tool.name, tool.url
                    )
                    return ""

                return text


async def _fetch_agent_card(
    fragment_url: str,
    auth_token: str,
    timeout: float,
) -> AgentCard:
    """Fetch agent card from the A2A well-known endpoint.

    URL: {fragment_url}/.well-known/agent-card.json

    Args:
        fragment_url: Base URL from the A2A fragment's URL property.
        auth_token: Raw access token for authentication.
        timeout: HTTP timeout in seconds.

    Returns:
        AgentCard with the full parsed response payload.

    Raises:
        AgentGatewaySDKError: If the request fails or returns a non-200 status.
    """
    url = f"{fragment_url.rstrip('/')}/.well-known/agent-card.json"
    logger.debug("Fetching agent card from '%s'", url)

    async with httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {auth_token}",
            "x-correlation-id": str(uuid.uuid4()),
        },
        timeout=timeout,
    ) as client:
        try:
            response = await client.get(url)
        except httpx.RequestError as e:
            raise AgentGatewaySDKError(
                f"Agent card request failed for '{fragment_url}': {e}"
            ) from e

    if response.status_code != 200:
        raise AgentGatewaySDKError(
            f"Agent card request returned status {response.status_code} "
            f"for '{fragment_url}': {response.text[:200]}"
        )

    try:
        payload = response.json()
    except Exception as e:
        raise AgentGatewaySDKError(
            f"Failed to parse agent card JSON for '{fragment_url}': {e}"
        ) from e

    return AgentCard(raw=payload)


def _ord_id_from_url(url: str) -> str:
    """Extract the ORD ID from an A2A fragment URL.

    A2A fragment URLs follow the pattern:
        https://{gateway-host}/v1/a2a/{ordId}/{globalTenantId}

    The ORD ID is the second-to-last non-empty path segment.

    Returns an empty string if the URL path has fewer than two segments.
    """
    from urllib.parse import urlparse

    path_segments = [s for s in urlparse(url).path.split("/") if s]
    return path_segments[-2] if len(path_segments) >= 2 else ""


async def get_agent_cards_lob(
    tenant_subdomain: str,
    system_token: str,
    timeout: float,
    filter: AgentCardFilter | None = None,
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
) -> list[Agent]:
    """List A2A agents and their agent cards using LoB flow.

    Discovers A2A fragments (label agw.a2a.server), optionally filters by
    ORD ID before fetching, fetches each agent card, then optionally filters
    by agent card name.

    Fragment properties used:
        URL: Base URL of the A2A agent (required).
            The agent card is fetched at {URL}/.well-known/agent-card.json.
            The ORD ID is extracted from the second-to-last URL path segment.

    Args:
        tenant_subdomain: Tenant subdomain for multi-tenant lookup.
        system_token: Pre-fetched raw system token for authentication.
        timeout: HTTP timeout in seconds.
        filter: Optional AgentCardFilter narrowing results by agent card name
            or ORD ID. If None or empty, all A2A fragments are included.
        max_concurrent_tasks: Maximum number of agent card fetches that run
            concurrently. Defaults to 15.

    Returns:
        List of Agent objects, each containing ORD ID and fetched AgentCard.
    """
    start_time = asyncio.get_event_loop().time()
    f = filter or AgentCardFilter()
    loop = asyncio.get_running_loop()

    logger.info("Listing A2A fragments for tenant '%s'", tenant_subdomain)
    fragments = await loop.run_in_executor(None, list_a2a_fragments, tenant_subdomain)

    if not fragments:
        logger.debug(
            "No A2A fragments found (label %s=%s)", LABEL_KEY, FragmentLabel.A2A.value
        )
        return []

    # Pre-fetch filter: ORD ID is extractable from the URL without fetching the card
    if f.ord_ids:
        ord_ids_set = set(f.ord_ids)
        fragments = [
            fr
            for fr in fragments
            if _ord_id_from_url(
                {k.lower(): v for k, v in fr.properties.items()}.get("url", "")
            )
            in ord_ids_set
        ]

    # Collect fragments that have a valid URL and extractable ORD ID; skip the rest
    tasks: list[tuple[str, str, str]] = []
    for fragment in fragments:
        fragment_name = fragment.name
        props_lower = {k.lower(): v for k, v in fragment.properties.items()}
        fragment_url = props_lower.get("url")

        if not fragment_url:
            logger.warning(
                "A2A fragment '%s' missing 'URL' property — skipping (properties: %s)",
                fragment_name,
                list(fragment.properties.keys()),
            )
            continue

        ord_id = _ord_id_from_url(fragment_url)
        if not ord_id:
            logger.warning(
                "A2A fragment '%s' could not extract ordId from URL '%s' — skipping",
                fragment_name,
                fragment_url,
            )
            continue

        tasks.append((fragment_name, fragment_url, ord_id))

    # Fetch all agent cards concurrently; isolate per-fragment failures
    semaphore = asyncio.Semaphore(max_concurrent_tasks)

    async def _guarded_card(fragment_url: str) -> AgentCard:
        async with semaphore:
            return await _fetch_agent_card(fragment_url, system_token, timeout)

    card_results = await asyncio.gather(
        *(_guarded_card(fragment_url) for _, fragment_url, _ in tasks),
        return_exceptions=True,
    )
    elapsed = asyncio.get_event_loop().time() - start_time

    agents: list[Agent] = []
    for (fragment_name, _, ord_id), result in zip(tasks, card_results):
        if isinstance(result, BaseException):
            logger.exception(
                "Failed to fetch agent card for fragment '%s' — skipping",
                fragment_name,
                exc_info=result,
            )
        else:
            agents.append(Agent(ord_id=ord_id, agent_card=result))
            logger.debug("Fetched agent card for fragment '%s'", fragment_name)

    # Post-fetch filter: agent card name is only known after fetching
    if f.agent_names:
        agent_names_set = set(f.agent_names)
        agents = [a for a in agents if a.agent_card.raw.get("name") in agent_names_set]

    logger.info(
        "Fetched %d agent card(s) from %d A2A fragment(s) in %.2fs",
        len(agents),
        len(tasks),
        elapsed,
    )
    return agents
