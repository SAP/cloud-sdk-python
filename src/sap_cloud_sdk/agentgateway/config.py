"""Configuration for Agent Gateway client."""

import warnings
from dataclasses import dataclass

DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_FALLBACK_TOKEN_TTL_SECONDS = 300.0
DEFAULT_TOKEN_EXPIRY_BUFFER_SECONDS = 30.0
DEFAULT_MAX_SYSTEM_TOKEN_CACHE_SIZE = 32
DEFAULT_MAX_USER_TOKEN_CACHE_SIZE = 256
DEFAULT_MAX_CONCURRENT_TASKS = 15


@dataclass
class ClientConfig:
    """Configuration options for the Agent Gateway client.

    Attributes:
        timeout: HTTP timeout in seconds for token requests and MCP server calls.
            Defaults to 60 seconds.
        fallback_token_ttl_seconds: Deprecated / no-op: the shared cache owns
            buffering, sizing, and fallback TTL. Kept for backwards compatibility.
        token_expiry_buffer_seconds: Deprecated / no-op: the shared cache owns
            the expiry buffer. Kept for backwards compatibility.
        max_system_token_cache_size: Deprecated / no-op: the shared cache owns
            backend sizing. Kept for backwards compatibility.
        max_user_token_cache_size: Deprecated / no-op: the shared cache owns
            backend sizing. Kept for backwards compatibility.
        max_concurrent_tasks: Maximum number of MCP and Agent fetches (MCP tool
            discovery or A2A agent card fetches) that run concurrently.
            Defaults to 15.
        allowed_tool_hosts: Additional hostnames (``host`` or ``host:port``),
            beyond the gateway origin, permitted as MCP tool/fragment
            destinations in the LoB flow. Tool URLs are otherwise pinned to the
            gateway origin before the bearer token is attached. Default empty
            (strict pin); add a host here only if a legitimate LoB destination
            is served from a different origin than the discovered gateway URL.
    """

    timeout: float = DEFAULT_TIMEOUT_SECONDS
    fallback_token_ttl_seconds: float = DEFAULT_FALLBACK_TOKEN_TTL_SECONDS
    token_expiry_buffer_seconds: float = DEFAULT_TOKEN_EXPIRY_BUFFER_SECONDS
    max_system_token_cache_size: int = DEFAULT_MAX_SYSTEM_TOKEN_CACHE_SIZE
    max_user_token_cache_size: int = DEFAULT_MAX_USER_TOKEN_CACHE_SIZE
    max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS
    allowed_tool_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.token_expiry_buffer_seconds >= self.fallback_token_ttl_seconds:
            raise ValueError(
                f"token_expiry_buffer_seconds ({self.token_expiry_buffer_seconds}) "
                f"must be less than fallback_token_ttl_seconds ({self.fallback_token_ttl_seconds})"
            )

        deprecated = {
            "fallback_token_ttl_seconds": DEFAULT_FALLBACK_TOKEN_TTL_SECONDS,
            "token_expiry_buffer_seconds": DEFAULT_TOKEN_EXPIRY_BUFFER_SECONDS,
            "max_system_token_cache_size": DEFAULT_MAX_SYSTEM_TOKEN_CACHE_SIZE,
            "max_user_token_cache_size": DEFAULT_MAX_USER_TOKEN_CACHE_SIZE,
        }
        ignored = [n for n, d in deprecated.items() if getattr(self, n) != d]
        if ignored:
            warnings.warn(
                f"ClientConfig fields {', '.join(ignored)} are deprecated and "
                "ignored. Use the `cache_config` parameter of create_client() "
                "to tune caching.",
                DeprecationWarning,
                stacklevel=3,
            )
