"""OAuth token endpoint stub for the LiteLLM SAP provider tests.

The stub replaces ``litellm.llms.sap.credentials._get_httpx_client``, the HTTP
client the provider uses to mint a client-secret token. That name exists in
every supported LiteLLM version. ``credentials._request_token`` does not: in
LiteLLM 1.81 it is a closure inside ``get_token_creator``, and it became a
module-level function only later. Patching the client keeps the real token
creator, its cache, and its error wrapping under test in both versions.
"""

from __future__ import annotations

from typing import Any, Callable, Optional
from unittest.mock import patch

import httpx

_INVALID_CLIENT_BODY = {
    "error": "invalid_client",
    "error_description": "Bad credentials",
}


class TokenEndpoint:
    """Fake XSUAA token endpoint.

    Records the ``client_secret`` of every mint in :attr:`secrets`, and rejects
    :attr:`reject_secret` with ``401 invalid_client``. ``token_format`` builds
    the access token from ``(secret, mint_number)``.
    """

    def __init__(
        self,
        reject_secret: Optional[str] = None,
        expires_in: int = 43200,
        token_format: Callable[[str, int], str] = lambda secret, n: f"tok-{secret}",
    ) -> None:
        self.reject_secret = reject_secret
        self.expires_in = expires_in
        self.token_format = token_format
        self.secrets: list[Optional[str]] = []

    def post(self, url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        data = kwargs.get("data") or {}
        secret = data.get("client_secret")
        self.secrets.append(secret)
        request = httpx.Request("POST", url)
        if self.reject_secret is not None and secret == self.reject_secret:
            return httpx.Response(401, json=_INVALID_CLIENT_BODY, request=request)
        token = self.token_format(secret or "", len(self.secrets))
        return httpx.Response(
            200,
            json={"access_token": token, "expires_in": self.expires_in},
            request=request,
        )

    def patch(self) -> Any:
        """Context manager that routes token mints to this stub."""
        return patch(
            "litellm.llms.sap.credentials._get_httpx_client",
            lambda *args, **kwargs: self,
        )
