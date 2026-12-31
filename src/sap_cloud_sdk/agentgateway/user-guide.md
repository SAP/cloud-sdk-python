# Agent Gateway User Guide

This module provides a framework-agnostic client for discovering and invoking MCP tools and A2A agent cards via SAP Agent Gateway. It automatically detects the agent type (LoB vs Customer) based on credential file presence and handles authentication accordingly.

## Installation

This package is part of the SAP Cloud SDK for Python. Import and use it directly in your application.

For LangChain integration, install the optional extra:

```bash
pip install sap-cloud-sdk[langchain]
```

## Quick Start

### Customer Agent Flow

Customer agents use file-based credentials with mTLS authentication. MCP servers are read from `integrationDependencies` in the credentials file.

```python
from sap_cloud_sdk.agentgateway import create_client

agw_client = create_client()

# Discover tools (reads all servers from credentials integrationDependencies)
tools = await agw_client.list_mcp_tools()

for tool in tools:
    print(f"{tool.name}: {tool.description}")

# Discover tools with user principal propagation
tools = await agw_client.list_mcp_tools(user_token="user-jwt")

# Invoke a tool with user principal propagation
result = await agw_client.call_mcp_tool(
    tool=tools[0],
    user_token="user-jwt",
    cost_center="1000",
)

# Invoke a tool with the system token (no user context)
result = await agw_client.call_mcp_tool(tool=tools[0], cost_center="1000")
```

### LoB Agent Flow

LoB agents use BTP Destination Service for credential management. Tools and A2A agents are auto-discovered from destination fragments.

```python
from sap_cloud_sdk.agentgateway import ClientConfig, MCPToolFilter, create_client

config = ClientConfig(timeout=30.0)
agw_client = create_client(tenant_subdomain="my-tenant", config=config)

# Discover MCP tools (auto-discovered from destination fragments)
# Pass user_token to use principal propagation when listing tools
tools = await agw_client.list_mcp_tools(user_token="user-jwt")

# Filter by tool name (post-fetch) or ORD ID (pre-fetch)
tools = await agw_client.list_mcp_tools(
    filter=MCPToolFilter(
        names=["get-sales-order"],
        ord_ids=["sap.s4:apiAccess:salesOrder:v1"],
    )
)

# Invoke a tool with user principal propagation
result = await agw_client.call_mcp_tool(
    tool=tools[0],
    user_token="user-jwt",
    order_id="12345",
)

# Invoke a tool with system auth (client-scoped, no user context)
result = await agw_client.call_mcp_tool(tool=tools[0], order_id="12345")
```

### Multi-System — List Connected Systems and Filter by GTID

When multiple backend systems are connected to the same agent, use `list_active_integrations()` to discover them and `MCPToolFilter(gtids=[...])` to load tools from only the chosen backend.

```python
from sap_cloud_sdk.agentgateway import MCPToolFilter, create_client

agw_client = create_client(tenant_subdomain="my-tenant")

# Discover connected backend systems
integrations = agw_client.list_active_integrations()
# [
#   {"global_tenant_id": "abc-123", "system_type": "...", "integration_dependency": "..."},
#   {"global_tenant_id": "def-456", "system_type": "...",  "integration_dependency": "..."},
# ]

# Pick the system to use (e.g. ask the user, or derive from the triggering event)
target_gtid = integrations[0]["global_tenant_id"]

# Load only that backend's MCP tools
tools = await agw_client.list_mcp_tools(
    filter=MCPToolFilter(gtids=[target_gtid])
)
```

### A2A Agent Cards (LoB only)

Discover A2A agents and their agent cards from destination fragments labelled `agw.a2a.server`. Each fragment must have a `URL` property; the agent card is fetched from `{URL}/.well-known/agent-card.json` and the ORD ID is extracted from the second-to-last URL path segment.

```python
from sap_cloud_sdk.agentgateway import AgentCardFilter, create_client

agw_client = create_client(tenant_subdomain="my-tenant")

# Discover all A2A agents
agents = await agw_client.list_agent_cards()

for agent in agents:
    print(agent.ord_id)
    print(agent.agent_card.raw)  # full agent card JSON payload

# Filter by agent card name (post-fetch) or ORD ID (pre-fetch)
agents = await agw_client.list_agent_cards(
    filter=AgentCardFilter(
        agent_names=["Sample Agent"],
        ord_ids=["sap.s4:apiAccess:purchaseOrderAI:agent:v1"],
    )
)
```

### LangChain Integration

Convert MCP tools to LangChain `StructuredTool` objects for use with LangChain agents:

```python
from sap_cloud_sdk.agentgateway import create_client
from sap_cloud_sdk.agentgateway.converters import mcp_tool_to_langchain

agw_client = create_client(tenant_subdomain="my-tenant")
tools = await agw_client.list_mcp_tools(user_token="user-jwt")

langchain_tools = [
    mcp_tool_to_langchain(
        t,
        agw_client.call_mcp_tool,
        get_user_token=lambda: request.headers["Authorization"],
    )
    for t in tools
]

# Use with LangChain agent
llm_with_tools = llm.bind_tools(langchain_tools)
```

By default, optional tool parameters that resolve to `None` are not forwarded to `call_mcp_tool`. Set `omit_none=False` to forward them explicitly:

```python
mcp_tool_to_langchain(
    t,
    agw_client.call_mcp_tool,
    get_user_token=lambda: request.headers["Authorization"],
    omit_none=False,
)
```

By default, a failed tool call raises the raw SDK exception, which propagates out of the agent. Set `handle_tool_error=True` to instead surface Agent Gateway failures to the LLM as a LangChain `ToolException`; LangChain converts it to an error `ToolMessage` the model can see and self-correct on, rather than crashing the agent loop:

```python
mcp_tool_to_langchain(
    t,
    agw_client.call_mcp_tool,
    get_user_token=lambda: request.headers["Authorization"],
    handle_tool_error=True,
)
```

With `handle_tool_error=True`, a tool error such as `Tool 'recalc' on '<url>' returned an error: backend unavailable` is delivered to the model as a tool result instead of being raised. You may also pass a fixed `str` to show the LLM a constant message, or a callable `(ToolException) -> str` to compute one; both are forwarded to LangChain's `StructuredTool.handle_tool_error`.

The converter maps each property's JSON Schema `"type"` to the corresponding Python type so Pydantic validates and forwards the correct native type to the MCP server:

| JSON Schema type | Python type |
| ---------------- | ----------- |
| `"string"`       | `str`       |
| `"integer"`      | `int`       |
| `"number"`       | `float`     |
| `"boolean"`      | `bool`      |
| `"array"`        | `list`      |
| `"object"`       | `dict`      |
| missing / other  | `Any`       |

Optional fields (not listed in `"required"`) are typed as `T | None` with a `None` default.

## Concepts

### Agent Types

- **LoB (Line of Business) Agent**: Uses BTP Destination Service for credentials. Requires `tenant_subdomain`. MCP tools and A2A agent cards are auto-discovered from destination fragments.
- **Customer Agent**: Uses file-based credentials mounted on the pod filesystem with mTLS authentication. MCP servers are defined in the credentials file's `integrationDependencies`. A2A agent card discovery is not yet supported.

The SDK automatically detects the agent type based on the presence of a credentials file.

### Fragments and Labels

The SDK discovers resources via BTP Destination Service fragments filtered by the `sap-managed-runtime-type` label:

| Label value           | Resource                                                                                                       |
| --------------------- | -------------------------------------------------------------------------------------------------------------- |
| `agw.mcp.server`      | MCP tool server — `URL` property points to the MCP endpoint                                                    |
| `agw.a2a.server`      | A2A agent — `URL` property is the agent base URL; ORD ID is extracted from the second-to-last URL path segment |
| `subscriber.ias`      | IAS credential fragment for system-scoped token acquisition                                                    |
| `subscriber.ias.user` | IAS credential fragment for user-scoped token exchange                                                         |

## Multi-tenancy

- **Supported:** Yes (LoB flow); N/A (Customer flow)
- **Authentication:** IAS (IAS via Destination Service for LoB flow; mTLS for Customer flow)
- **How to use:**
  - **LoB flow:** Pass `tenant_subdomain` to `create_client()`. All subsequent calls on that client instance use the subscriber tenant context. Tokens and the gateway URL are cached per tenant in a process-wide cache (see [Token Caching](#token-caching)).
  - **Customer flow:** N/A
- **Further reading:** N/A

## Performance

`list_mcp_tools` (LoB and Customer flows) and `list_agent_cards` (LoB only) fetch all fragments **concurrently** using `asyncio.gather`. Wall-clock time is bounded by the slowest single fragment regardless of how many fragments are registered.

The maximum number of concurrent fetches is controlled by `ClientConfig.max_concurrent_tasks` (default: `15`). Lower it if you need to reduce connection pressure on the gateway or increase it to improve performance when dealing with many fragments.

System and user tokens are cached across calls and across client instances. See [Token Caching](#token-caching).

## Token Caching

System tokens and exchanged user tokens are cached through the shared SDK cache (see the [Cache user guide](../core/resilience/cache/user-guide.md)). The Agent Gateway module uses a process-wide backend, so cached entries survive creating a new `AgentGatewayClient` for every request, which is the common pattern in request handlers. The LoB gateway URL is cached together with its token and expires with it.

| Token | Cache | Isolation strategy | Cache key |
| ----- | ----- | ------------------ | --------- |
| System (Customer flow) | tenant cache | `TENANT` | `client_id` |
| System (LoB flow) | tenant cache | `TENANT` | `tenant_subdomain` |
| User (Customer flow) | user cache | `TENANT_USER` | first 16 hex characters of `sha256(user_jwt\|client_id)` |
| User (LoB flow) | user cache | `TENANT_USER` | first 16 hex characters of `sha256(user_jwt\|tenant_subdomain)` |

- **Expiry:** taken from the token response (`expires_at`, `expires_in`) or from the `exp` claim of the token. If none is available, 300 seconds are used. User entries also never outlive the input user token (its `exp` claim). The cache subtracts its own expiry buffer (30 seconds by default, `CacheConfig.expiry_buffer_seconds`) once.
- **Isolation:** the key above always separates tenants and users. When the runtime context is populated (for example by `bootstrap()`), the tenant and user from that context are added to the key as an additional segment. Without runtime context, isolation relies on the key alone. The isolation strategy is set by the SDK for each cache and cannot be changed through `cache_config`. Raw user tokens are never part of a key.
- **Refreshed tokens:** a user token that is refreshed by the caller is a new cache entry, so the first call with it exchanges again.
- **Scope:** the default backend is in process memory. Every process or replica keeps its own entries and starts empty. To share entries between replicas, pass a custom backend through `cache_config` (see [Custom Backend](../core/resilience/cache/user-guide.md#custom-backend-multi-instance-deployments)). Tokens are stored in that backend, so it must be trusted and secured.
- **Disabling:** set `CLOUD_SDK_CACHE_DISABLED=true` to disable the cache for the whole SDK. The variable always wins over configuration. To disable caching for one client only, pass `CacheConfig(enabled=False)`.

```python
from sap_cloud_sdk.agentgateway import create_client
from sap_cloud_sdk.core.resilience.cache import CacheConfig

agw_client = create_client(
    tenant_subdomain="my-tenant",
    cache_config=CacheConfig(expiry_buffer_seconds=60),
)
```

## API

### Factory Function

```python
def create_client(
    tenant_subdomain: str | Callable[[], str] | None = None,
    config: ClientConfig | None = None,
    cache_config: CacheConfig | None = None,
) -> AgentGatewayClient
```

- `tenant_subdomain`: Required for LoB agents, ignored for Customer agents. Can be a string or callable.
- `config`: Optional `ClientConfig` used to control HTTP timeout and concurrency.
- `cache_config`: Optional `CacheConfig` for the token cache (expiry buffer, backend, enabled flag). The isolation strategy is always set by the SDK. See [Token Caching](#token-caching).

### ClientConfig

Use `ClientConfig` to tune request timeouts and concurrency for a client instance.

```python
from sap_cloud_sdk.agentgateway import ClientConfig, create_client

config = ClientConfig(
    timeout=30.0,
    max_concurrent_tasks=15,
)

agw_client = create_client(tenant_subdomain="my-tenant", config=config)
```

- `timeout`: HTTP timeout in seconds for token requests, MCP calls, and agent card fetches. Default: `60.0`.
- `max_concurrent_tasks`: Maximum number of MCP tool and agent card fetches that run concurrently during `list_mcp_tools` and `list_agent_cards`. Default: `15`.

The following fields are **deprecated and have no effect**. They are still accepted so that existing code keeps working, and they may be removed in a future major version. Token expiry, buffering and sizing are now handled by the shared cache; see [Token Caching](#token-caching) and `cache_config`.

- `fallback_token_ttl_seconds`: now fixed at `300.0` seconds, used when a token carries no expiry information.
- `token_expiry_buffer_seconds`: replaced by `CacheConfig.expiry_buffer_seconds` (default `30` seconds).
- `max_system_token_cache_size`: replaced by `CacheConfig.max_size`, which is fixed by the first client created in the process.
- `max_user_token_cache_size`: replaced by `CacheConfig.max_size`, which is fixed by the first client created in the process.

### AgentGatewayClient

```python
class AgentGatewayClient:
    async def list_mcp_tools(
        self,
        user_token: str | Callable[[], str] | None = None,
        filter: MCPToolFilter | None = None,
    ) -> list[MCPTool]

    async def call_mcp_tool(
        self,
        tool: MCPTool,
        user_token: str | Callable[[], str] | None = None,
        **kwargs,
    ) -> str

    async def list_agent_cards(
        self,
        filter: AgentCardFilter | None = None,
    ) -> list[Agent]

    def list_active_integrations(self) -> list[ConnectedSystem]

    def get_ias_client_id(self) -> str
```

`user_token` is optional on both `list_mcp_tools` and `call_mcp_tool`, for LoB and Customer agents alike. It can be a string or a callable returning a string. When it is provided, the SDK exchanges it for a user-scoped Agent Gateway token (principal propagation), so the backend system sees the end user's identity. When it is omitted, the SDK uses a system-scoped token (client credentials for LoB, mTLS client credentials for Customer agents), and the backend sees only the agent's technical identity. Pass `user_token` whenever the tool acts on behalf of a user.

#### `get_ias_client_id()`

Returns the IAS client ID. Automatically detects agent type:

- **Customer agents**: reads `client_id` directly from the mounted credentials file.
- **LoB agents**: fetches the IAS destination (`sap-managed-runtime-ias-{landscape}`) at provider subaccount level and returns the `clientId` destination property.

Raises `AgentGatewaySDKError` if the value cannot be resolved.

```python
agw_client = create_client(tenant_subdomain="my-tenant")
client_id = agw_client.get_ias_client_id()
```

#### `list_active_integrations()`

Returns the backend systems currently connected to the agent's tenant. Use this to discover which GTIDs are available before calling `list_mcp_tools` with a `gtids` filter.

Only available for LoB agents.

```python
from sap_cloud_sdk.agentgateway import create_client

agw_client = create_client(tenant_subdomain="my-tenant")
integrations = agw_client.list_active_integrations()
# [
#   {"global_tenant_id": "abc-123", "system_type": "...", "integration_dependency": "sap.pce:..."},
#   {"global_tenant_id": "def-456", "system_type": "...",  "integration_dependency": "sap.pc:..."},
# ]
```

Returns a list of `ConnectedSystem` dicts. Returns an empty list when no active integrations exist.

### AgentCardFilter

```python
from sap_cloud_sdk.agentgateway import AgentCardFilter

AgentCardFilter(
    agent_names=[],  # agent card names to include (matched against card JSON `name`); empty = no filter
    ord_ids=[],  # ORD IDs to include (extracted from fragment URL); empty = no filter
)
```

Both fields default to empty lists. `agent_names` is applied after fetching; `ord_ids` is applied before fetching (extracted from the fragment URL, no card request needed).

### MCPToolFilter

```python
from sap_cloud_sdk.agentgateway import MCPToolFilter

MCPToolFilter(
    names=[],    # tool names to include (matched against MCPTool.name); empty = no filter
    ord_ids=[],  # ORD IDs to include (extracted from fragment URL for LoB, or matched
                 # against IntegrationDependency.ord_id for customer agents); empty = no filter
    gtids=[],    # GTIDs of connected systems whose tools to include (LoB only); empty = no filter
)
```

All fields default to empty lists.

- `names` is applied after fetching.
- `ord_ids` is applied before fetching, skipping non-matching fragments.
- `gtids` is applied before fetching: filters fragments by the `sap-managed-runtime-gtid` label.

> All three filter classes use AND semantics: if multiple fields are set, a result must match all of them to be included.

### Data Models

```python
class ConnectedSystem(TypedDict):
    global_tenant_id: str | None   # GTID of the connected backend system
    system_type: str | None        # application namespace
    integration_dependency: str | None  # ORD ID fulfilled by this integration


@dataclass
class Agent:
    ord_id: str  # ORD ID from fragment ordId property
    agent_card: AgentCard


@dataclass
class AgentCard:
    raw: dict  # full parsed JSON from /.well-known/agent-card.json


@dataclass
class MCPTool:
    name: str
    server_name: str
    description: str
    input_schema: dict
    url: str
    fragment_name: str | None
```
