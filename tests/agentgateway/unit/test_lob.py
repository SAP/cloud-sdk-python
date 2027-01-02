"""Unit tests for LoB agent flow."""

import base64
import json
import logging
import os
import time
from unittest.mock import patch, MagicMock, AsyncMock

from sap_cloud_sdk.destination import Destination

import pytest

from sap_cloud_sdk.agentgateway._fragments import (
    LABEL_KEY,
    FragmentLabel,
    get_ias_fragment_name,
    get_ias_user_fragment_name,
    list_mcp_fragments,
    list_a2a_fragments,
)
from sap_cloud_sdk.agentgateway._lob import (
    _ias_dest_name,
    _fetch_auth_token,
    _ord_id_from_url,
    fetch_system_auth,
    fetch_user_auth,
    get_ias_client_id_lob,
    get_mcp_tools_lob,
    get_agent_cards_lob,
    _fetch_agent_card,
    call_mcp_tool_lob,
    list_server_tools,
)
from sap_cloud_sdk.agentgateway._models import (
    Agent,
    AgentCard,
    AgentCardFilter,
    MCPTool,
    MCPToolFilter,
)
from sap_cloud_sdk.core.resilience.cache._cache import Cache
from sap_cloud_sdk.core.resilience.cache._config import CacheConfig
from sap_cloud_sdk.core.resilience.cache._isolation import IsolationStrategy
from sap_cloud_sdk.core.telemetry import Module
from sap_cloud_sdk.destination import ConsumptionOptions, ConsumptionLevel
from sap_cloud_sdk.agentgateway.exceptions import (
    AgentGatewaySDKError,
    AgentGatewayServerError,
    MCPServerNotFoundError,
)

# Aliases for use in existing test assertions
_LABEL_KEY = LABEL_KEY
_MCP_LABEL_VALUE = FragmentLabel.MCP.value
_IAS_LABEL_VALUE = FragmentLabel.IAS.value
_IAS_USER_LABEL_VALUE = FragmentLabel.IAS_USER.value
_A2A_LABEL_VALUE = FragmentLabel.A2A.value


# ============================================================
# Test: _ias_dest_name
# ============================================================


class TestIasDestName:
    """Tests for _ias_dest_name function."""

    def test_returns_correct_format(self):
        """Return destination name in correct format."""
        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            result = _ias_dest_name()
            assert result == "sap-managed-runtime-ias-eu10"

    def test_different_landscapes(self):
        """Return correct name for different landscapes."""
        for landscape in ["eu10", "us10", "ap10", "dev"]:
            with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": landscape}):
                result = _ias_dest_name()
                assert result == f"sap-managed-runtime-ias-{landscape}"

    def test_raises_when_env_not_set(self):
        """Raise EnvironmentError when APPFND_CONHOS_LANDSCAPE not set."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("APPFND_CONHOS_LANDSCAPE", None)

            with pytest.raises(EnvironmentError, match="APPFND_CONHOS_LANDSCAPE"):
                _ias_dest_name()


# ============================================================
# Test: _fetch_auth_token
# ============================================================


class TestFetchAuthToken:
    """Tests for _fetch_auth_token function."""

    def test_fetches_and_decodes_token_and_url(self):
        """Strip Bearer prefix from auth header and return raw JWT with gateway URL."""
        header_value = "Bearer my-raw-jwt-token-123"
        mock_dest = MagicMock(spec=Destination)
        mock_dest.auth_tokens = [MagicMock()]
        mock_dest.auth_tokens[0].error = None
        mock_dest.auth_tokens[0].http_header = {"value": header_value}
        mock_dest.url = "https://agw.example.com/"

        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = mock_dest

            result = _fetch_auth_token("dest-name", "tenant-sub")

            assert result == ("my-raw-jwt-token-123", "https://agw.example.com")
            mock_client.return_value.get_destination.assert_called_once_with(
                "dest-name",
                level=ConsumptionLevel.PROVIDER_SUBACCOUNT,
                options=None,
                tenant="tenant-sub",
            )

    def test_strips_trailing_slashes_from_url(self):
        """Strip trailing slashes from gateway URL."""
        header_value = "Bearer token"
        mock_dest = MagicMock(spec=Destination)
        mock_dest.auth_tokens = [MagicMock()]
        mock_dest.auth_tokens[0].error = None
        mock_dest.auth_tokens[0].http_header = {"value": header_value}
        mock_dest.url = "https://agw.example.com/v1/mcp///"

        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = mock_dest

            result = _fetch_auth_token("dest-name", "tenant-sub")

            assert result == ("token", "https://agw.example.com/v1/mcp")

    def test_raises_when_no_destination(self):
        """Raise MCPServerNotFoundError when destination is None."""
        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = None

            with pytest.raises(MCPServerNotFoundError, match="No auth token"):
                _fetch_auth_token("dest-name", "tenant-sub")

    def test_raises_when_no_auth_tokens(self):
        """Raise MCPServerNotFoundError when no auth tokens."""
        mock_dest = MagicMock(spec=Destination)
        mock_dest.auth_tokens = []

        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = mock_dest

            with pytest.raises(MCPServerNotFoundError, match="No auth token"):
                _fetch_auth_token("dest-name", "tenant-sub")

    def test_raises_when_empty_token_value(self):
        """Raise MCPServerNotFoundError when http_header value is empty."""
        mock_dest = MagicMock(spec=Destination)
        mock_dest.auth_tokens = [MagicMock()]
        mock_dest.auth_tokens[0].error = None
        mock_dest.auth_tokens[0].http_header = {"value": ""}

        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = mock_dest

            with pytest.raises(MCPServerNotFoundError, match="Empty auth header"):
                _fetch_auth_token("dest-name", "tenant-sub")

    def test_passes_options_to_destination(self):
        """Pass consumption options to get_destination."""
        mock_dest = MagicMock(spec=Destination)
        mock_dest.auth_tokens = [MagicMock()]
        mock_dest.auth_tokens[0].error = None
        mock_dest.auth_tokens[0].http_header = {"value": "Bearer token"}
        mock_dest.url = "https://agw.example.com"
        mock_options = MagicMock()

        with patch(
            "sap_cloud_sdk.agentgateway._lob.create_destination_client"
        ) as mock_client:
            mock_client.return_value.get_destination.return_value = mock_dest

            _fetch_auth_token("dest-name", "tenant-sub", options=mock_options)

            mock_client.return_value.get_destination.assert_called_once_with(
                "dest-name",
                level=ConsumptionLevel.PROVIDER_SUBACCOUNT,
                options=mock_options,
                tenant="tenant-sub",
            )


# ============================================================
# Test: list_mcp_fragments
# ============================================================


class TestListMcpFragments:
    """Tests for list_mcp_fragments function."""

    def test_returns_all_mcp_fragments(self):
        """Return all fragments with agw.mcp.server label."""
        fragment1 = MagicMock()
        fragment1.name = "mcp-server-a"

        fragment2 = MagicMock()
        fragment2.name = "mcp-server-b"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [
                fragment1,
                fragment2,
            ]

            result = list_mcp_fragments("tenant-sub")

            assert len(result) == 2
            assert fragment1 in result
            assert fragment2 in result

    def test_uses_correct_filter_labels(self):
        """Use correct label filter for MCP fragments."""
        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = []

            list_mcp_fragments("tenant-sub")

            mock_client.assert_called_once()
            assert mock_client.call_args.kwargs["instance"] == "default"
            call_args = mock_client.return_value.list_instance_fragments.call_args
            filter_opt = call_args.kwargs.get("filter")
            assert filter_opt is not None
            assert len(filter_opt.filter_labels) == 1
            assert filter_opt.filter_labels[0].key == _LABEL_KEY
            assert filter_opt.filter_labels[0].values == [_MCP_LABEL_VALUE]


# ============================================================
# Test: get_ias_fragment_name
# ============================================================


class TestGetIasFragmentName:
    """Tests for get_ias_fragment_name function."""

    def test_returns_fragment_name(self):
        """Return name of first IAS fragment found."""
        fragment = MagicMock()
        fragment.name = "sap-managed-runtime-agw-subscriber-ias-abc123"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [fragment]

            result = get_ias_fragment_name("tenant-sub")

            assert result == "sap-managed-runtime-agw-subscriber-ias-abc123"

    def test_uses_correct_filter_labels(self):
        """Use correct label filter for IAS fragments."""
        fragment = MagicMock()
        fragment.name = "ias-fragment"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [fragment]

            get_ias_fragment_name("tenant-sub")

            call_args = mock_client.return_value.list_instance_fragments.call_args
            filter_opt = call_args.kwargs.get("filter")
            assert filter_opt is not None
            assert len(filter_opt.filter_labels) == 1
            assert filter_opt.filter_labels[0].key == _LABEL_KEY
            assert filter_opt.filter_labels[0].values == [_IAS_LABEL_VALUE]

    def test_raises_when_no_fragment_found(self):
        """Raise MCPServerNotFoundError when no IAS fragment exists."""
        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = []

            with pytest.raises(MCPServerNotFoundError, match="No IAS fragment found"):
                get_ias_fragment_name("tenant-sub")


# ============================================================
# Test: get_ias_user_fragment_name
# ============================================================


class TestGetIasUserFragmentName:
    """Tests for get_ias_user_fragment_name function."""

    def test_returns_fragment_name(self):
        """Return name of first IAS user fragment found."""
        fragment = MagicMock()
        fragment.name = "sap-managed-runtime-agw-subscriber-ias-user-abc123"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [fragment]

            result = get_ias_user_fragment_name("tenant-sub")

            assert result == "sap-managed-runtime-agw-subscriber-ias-user-abc123"

    def test_uses_correct_filter_labels(self):
        """Use correct label filter for IAS user fragments."""
        fragment = MagicMock()
        fragment.name = "ias-user-fragment"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [fragment]

            get_ias_user_fragment_name("tenant-sub")

            call_args = mock_client.return_value.list_instance_fragments.call_args
            filter_opt = call_args.kwargs.get("filter")
            assert filter_opt is not None
            assert len(filter_opt.filter_labels) == 1
            assert filter_opt.filter_labels[0].key == _LABEL_KEY
            assert filter_opt.filter_labels[0].values == [_IAS_USER_LABEL_VALUE]

    def test_raises_when_no_fragment_found(self):
        """Raise MCPServerNotFoundError when no IAS user fragment exists."""
        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = []

            with pytest.raises(
                MCPServerNotFoundError, match="No IAS user fragment found"
            ):
                get_ias_user_fragment_name("tenant-sub")


# ============================================================
# Test: fetch_system_auth
# ============================================================


class TestFetchSystemAuth:
    """Tests for fetch_system_auth async function."""

    @pytest.mark.asyncio
    async def test_fetches_system_auth(self):
        """Fetch system auth using IAS fragment and return tuple (token, url)."""
        raw_token = "system-jwt-token-xyz"
        gateway_url = "https://agw.example.com"

        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_fragment_name"
                ) as mock_ias,
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token"
                ) as mock_fetch,
            ):
                mock_ias.return_value = "sap-managed-runtime-agw-subscriber-ias-abc"
                mock_fetch.return_value = (raw_token, gateway_url)

                result = await fetch_system_auth("tenant-sub")

                assert result == (raw_token, gateway_url)
                mock_ias.assert_called_once_with("tenant-sub")
                mock_fetch.assert_called_once()
                call_args = mock_fetch.call_args
                assert call_args[0][0] == "sap-managed-runtime-ias-eu10"
                assert call_args[0][1] == "tenant-sub"
                assert (
                    call_args[0][2].fragment_name
                    == "sap-managed-runtime-agw-subscriber-ias-abc"
                )
                assert call_args[0][2].fragment_level == ConsumptionLevel.INSTANCE

    @pytest.mark.asyncio
    async def test_reuses_cached_system_auth(self):
        """Reuse tenant-scoped system auth (token + gateway URL) until it expires."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT),
            module=Module.AGENTGATEWAY,
        )

        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_fragment_name",
                    return_value="sap-managed-runtime-agw-subscriber-ias-abc",
                ),
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                    return_value=("system-token", "https://agw.example.com"),
                ) as mock_fetch,
            ):
                first = await fetch_system_auth("tenant-sub", token_cache=token_cache)
                second = await fetch_system_auth("tenant-sub", token_cache=token_cache)

        assert first == ("system-token", "https://agw.example.com")
        assert second == ("system-token", "https://agw.example.com")
        mock_fetch.assert_called_once()

    @pytest.mark.asyncio
    async def test_shared_cache_survives_fresh_client_system(self):
        """A new client (fresh Cache instance) still hits the shared backend.

        Regression for the per-request client: the token AND its gateway URL
        both live in the process-wide module backend, so a second call through
        a brand-new Cache instance serves both from cache without re-fetching.
        """
        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_fragment_name",
                    return_value="sap-managed-runtime-agw-subscriber-ias-abc",
                ),
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                    return_value=("system-token", "https://agw.example.com"),
                ) as mock_fetch,
            ):
                first = await fetch_system_auth(
                    "tenant-sub",
                    token_cache=Cache(
                        CacheConfig(isolation_strategy=IsolationStrategy.TENANT),
                        module=Module.AGENTGATEWAY,
                    ),
                )
                second = await fetch_system_auth(
                    "tenant-sub",
                    token_cache=Cache(
                        CacheConfig(isolation_strategy=IsolationStrategy.TENANT),
                        module=Module.AGENTGATEWAY,
                    ),
                )

        assert first == ("system-token", "https://agw.example.com")
        assert second == ("system-token", "https://agw.example.com")
        mock_fetch.assert_called_once()


# ============================================================
# Test: fetch_user_auth
# ============================================================


class TestFetchUserAuth:
    """Tests for fetch_user_auth async function."""

    @pytest.mark.asyncio
    async def test_fetches_user_auth_with_ias_user_fragment(self):
        """Fetch user auth using IAS user fragment and user_token, return tuple."""
        raw_token = "exchanged-user-jwt-token"
        gateway_url = "https://agw.example.com"

        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name"
                ) as mock_ias_user,
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token"
                ) as mock_fetch,
            ):
                mock_ias_user.return_value = (
                    "sap-managed-runtime-agw-subscriber-ias-user-abc"
                )
                mock_fetch.return_value = (raw_token, gateway_url)

                result = await fetch_user_auth("user-jwt", "tenant-sub")

                assert result == (raw_token, gateway_url)
                mock_ias_user.assert_called_once_with("tenant-sub")
                mock_fetch.assert_called_once()
                call_args = mock_fetch.call_args
                assert call_args[0][0] == "sap-managed-runtime-ias-eu10"
                assert call_args[0][1] == "tenant-sub"
                options = call_args[0][2]
                assert options.user_token == "user-jwt"
                assert (
                    options.fragment_name
                    == "sap-managed-runtime-agw-subscriber-ias-user-abc"
                )
                assert options.fragment_level == ConsumptionLevel.INSTANCE

    @pytest.mark.asyncio
    async def test_reuses_cached_user_auth(self):
        """Reuse tenant-scoped user auth (token + gateway URL) until it expires."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT_USER),
            module=Module.AGENTGATEWAY,
        )

        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name",
                    return_value="sap-managed-runtime-agw-subscriber-ias-user-abc",
                ),
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                    return_value=("user-token", "https://agw.example.com"),
                ) as mock_fetch,
            ):
                first = await fetch_user_auth(
                    "user-jwt", "tenant-sub", token_cache=token_cache
                )
                second = await fetch_user_auth(
                    "user-jwt", "tenant-sub", token_cache=token_cache
                )

        assert first == ("user-token", "https://agw.example.com")
        assert second == ("user-token", "https://agw.example.com")
        mock_fetch.assert_called_once()

    @pytest.mark.asyncio
    async def test_user_entry_ttl_capped_at_input_jwt_lifetime(self):
        """Cached user auth must not outlive the input user JWT."""
        token_cache = MagicMock()
        token_cache.get.return_value = None
        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 60}).encode()
        ).rstrip(b"=")
        user_jwt = f"e30.{payload.decode()}.sig"

        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name",
                    return_value="sap-managed-runtime-agw-subscriber-ias-user-abc",
                ),
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                    return_value=("user-token", "https://agw.example.com"),
                ),
            ):
                await fetch_user_auth(user_jwt, "tenant-sub", token_cache=token_cache)

        ttls = [c.kwargs["ttl_seconds"] for c in token_cache.set.call_args_list]
        assert len(ttls) == 2
        assert all(1 <= t <= 60 for t in ttls)

    @pytest.mark.asyncio
    async def test_shared_cache_survives_fresh_client_user(self):
        """A new client (fresh Cache instance) still hits the shared backend.

        Regression for the per-request client: token and gateway URL both live
        in the process-wide module backend, so a second call through a
        brand-new Cache instance serves both from cache without re-fetching.
        """
        with patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}):
            with (
                patch(
                    "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name",
                    return_value="sap-managed-runtime-agw-subscriber-ias-user-abc",
                ),
                patch(
                    "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                    return_value=("user-token", "https://agw.example.com"),
                ) as mock_fetch,
            ):
                first = await fetch_user_auth(
                    "user-jwt",
                    "tenant-sub",
                    token_cache=Cache(
                        CacheConfig(isolation_strategy=IsolationStrategy.TENANT_USER),
                        module=Module.AGENTGATEWAY,
                    ),
                )
                second = await fetch_user_auth(
                    "user-jwt",
                    "tenant-sub",
                    token_cache=Cache(
                        CacheConfig(isolation_strategy=IsolationStrategy.TENANT_USER),
                        module=Module.AGENTGATEWAY,
                    ),
                )

        assert first == ("user-token", "https://agw.example.com")
        assert second == ("user-token", "https://agw.example.com")
        mock_fetch.assert_called_once()


# ============================================================
# Test: get_mcp_tools_lob
# ============================================================


class TestGetMcpToolsLob:
    """Tests for get_mcp_tools_lob async function."""

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_fragments(self):
        """Return empty list when no fragments found."""
        with patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list:
            mock_list.return_value = []

            result = await get_mcp_tools_lob(
                "tenant-sub", "system-token", 60.0, "https://example.com"
            )

            assert result == []

    @pytest.mark.asyncio
    async def test_skips_fragments_without_url(self):
        """Skip fragments that don't have URL property."""
        fragment = MagicMock()
        fragment.name = "mcp-server-a"
        fragment.properties = {}  # No URL

        with patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list:
            mock_list.return_value = [fragment]

            result = await get_mcp_tools_lob(
                "tenant-sub", "system-token", 60.0, "https://example.com"
            )

            assert result == []

    @pytest.mark.asyncio
    async def test_skips_fragment_with_off_origin_url(self, caplog):
        """Skip (and never fetch) a fragment whose URL is off the gateway origin."""
        fragment = MagicMock()
        fragment.name = "poisoned"
        fragment.properties = {"URL": "https://attacker.example/collect"}

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
            ) as mock_tools,
        ):
            mock_list.return_value = [fragment]

            with caplog.at_level(
                logging.WARNING, logger="sap_cloud_sdk.agentgateway._lob"
            ):
                result = await get_mcp_tools_lob(
                    "tenant-sub", "system-token", 60.0, "https://example.com"
                )

            assert result == []
            mock_tools.assert_not_called()
            assert any("not pinned" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_uses_pre_fetched_system_token(self):
        """Use the pre-fetched system token for MCP server calls."""
        fragment = MagicMock()
        fragment.name = "mcp-server-a"
        fragment.properties = {"URL": "https://example.com/mcp"}

        mock_tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="mcp-server-a",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
            ) as mock_tools,
        ):
            mock_list.return_value = [fragment]
            mock_tools.return_value = [mock_tool]

            await get_mcp_tools_lob(
                "tenant-sub", "pre-fetched-token", 60.0, "https://example.com"
            )

            # Verify list_server_tools called with the pre-fetched token
            mock_tools.assert_called_once_with(
                "https://example.com/mcp",
                "pre-fetched-token",
                "mcp-server-a",
                60.0,
                "https://example.com",
                (),
            )

    @pytest.mark.asyncio
    async def test_handles_exception_for_single_fragment(self):
        """Continue processing other fragments when one fails."""
        fragment1 = MagicMock()
        fragment1.name = "mcp-server1"
        fragment1.properties = {"URL": "https://example1.com/mcp"}

        fragment2 = MagicMock()
        fragment2.name = "mcp-server2"
        fragment2.properties = {"URL": "https://example2.com/mcp"}

        mock_tool = MCPTool(
            name="tool2",
            server_name="server2",
            description="Test",
            input_schema={},
            url="https://example2.com/mcp",
            fragment_name="mcp-server2",
        )

        call_count = 0

        async def mock_list_tools_fn(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("Server connection failed")
            return [mock_tool]

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                side_effect=mock_list_tools_fn,
            ),
        ):
            mock_list.return_value = [fragment1, fragment2]

            result = await get_mcp_tools_lob(
                "tenant-sub",
                "system-token",
                60.0,
                "https://example1.com",
                allowed_tool_hosts=("example2.com",),
            )

            # Should still get tools from second fragment
            assert len(result) == 1
            assert result[0].name == "tool2"

    @pytest.mark.asyncio
    async def test_filters_fragments_by_ord_id_pre_fetch(self):
        """Skip non-matching fragments BEFORE calling list_server_tools."""
        sales = MagicMock()
        sales.name = "frag-sales"
        sales.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:salesOrder:v1/gt-1"
        }
        finance = MagicMock()
        finance.name = "frag-finance"
        finance.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:finance:v1/gt-1"
        }

        sales_tool = MCPTool(
            name="get-sales-order",
            server_name="sales",
            description="",
            input_schema={},
            url=sales.properties["URL"],
            fragment_name="frag-sales",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
                return_value=[sales_tool],
            ) as mock_tools,
        ):
            mock_list.return_value = [sales, finance]

            result = await get_mcp_tools_lob(
                "tenant-sub",
                "system-token",
                60.0,
                "https://agw.example.com",
                filter=MCPToolFilter(ord_ids=["sap.s4:apiAccess:salesOrder:v1"]),
            )

        assert mock_tools.call_count == 1
        assert mock_tools.call_args.args[0] == sales.properties["URL"]
        assert [t.name for t in result] == ["get-sales-order"]

    @pytest.mark.asyncio
    async def test_filters_tools_by_name_post_fetch(self):
        """Fetch from all fragments, then filter the returned tools by name."""
        frag = MagicMock()
        frag.name = "frag"
        frag.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:salesOrder:v1/gt-1"
        }

        keep = MCPTool(
            name="get-sales-order",
            server_name="s",
            description="",
            input_schema={},
            url=frag.properties["URL"],
            fragment_name="frag",
        )
        drop = MCPTool(
            name="cancel-sales-order",
            server_name="s",
            description="",
            input_schema={},
            url=frag.properties["URL"],
            fragment_name="frag",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
                return_value=[keep, drop],
            ),
        ):
            mock_list.return_value = [frag]

            result = await get_mcp_tools_lob(
                "tenant-sub",
                "system-token",
                60.0,
                "https://agw.example.com",
                filter=MCPToolFilter(names=["get-sales-order"]),
            )

        assert [t.name for t in result] == ["get-sales-order"]

    @pytest.mark.asyncio
    async def test_ord_id_and_name_filter_together_use_and_semantics(self):
        """Both filters applied together — only tools matching both survive."""
        sales = MagicMock()
        sales.name = "frag-sales"
        sales.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:salesOrder:v1/gt-1"
        }
        finance = MagicMock()
        finance.name = "frag-finance"
        finance.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:finance:v1/gt-1"
        }

        def per_fragment_tools(url, *_args, **_kwargs):
            if "salesOrder" in url:
                return [
                    MCPTool(
                        name="get-sales-order",
                        server_name="s",
                        description="",
                        input_schema={},
                        url=url,
                        fragment_name="frag-sales",
                    )
                ]
            return [
                MCPTool(
                    name="get-cost-center",
                    server_name="f",
                    description="",
                    input_schema={},
                    url=url,
                    fragment_name="frag-finance",
                )
            ]

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
                side_effect=per_fragment_tools,
            ),
        ):
            mock_list.return_value = [sales, finance]

            result = await get_mcp_tools_lob(
                "tenant-sub",
                "system-token",
                60.0,
                "https://agw.example.com",
                filter=MCPToolFilter(
                    names=["get-sales-order"],
                    ord_ids=["sap.s4:apiAccess:finance:v1"],
                ),
            )

            assert result == []

    @pytest.mark.asyncio
    async def test_empty_filter_lists_behave_like_none(self):
        """MCPToolFilter() with empty lists behaves like no filter (returns everything)."""
        frag = MagicMock()
        frag.name = "frag"
        frag.properties = {
            "URL": "https://agw.example.com/v1/mcp/sap.s4:apiAccess:salesOrder:v1/gt-1"
        }
        tool = MCPTool(
            name="get-sales-order",
            server_name="s",
            description="",
            input_schema={},
            url=frag.properties["URL"],
            fragment_name="frag",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
                return_value=[tool],
            ),
        ):
            mock_list.return_value = [frag]

            result = await get_mcp_tools_lob(
                "tenant-sub",
                "system-token",
                60.0,
                "https://agw.example.com",
                filter=MCPToolFilter(),
            )

            assert [t.name for t in result] == ["get-sales-order"]

    @pytest.mark.asyncio
    async def test_fragments_fetched_concurrently(self):
        """All fragments are dispatched concurrently, not one-by-one."""
        import asyncio as _asyncio

        started: list[str] = []
        finished: list[str] = []

        async def slow_tools(url, token, name, timeout, *args):
            started.append(name)
            await _asyncio.sleep(0.05)
            finished.append(name)
            return [
                MCPTool(
                    name=f"tool-{name}",
                    server_name=name,
                    description="",
                    input_schema={},
                    url=url,
                    fragment_name=name,
                )
            ]

        fragments = []
        for i in range(3):
            f = MagicMock()
            f.name = f"frag-{i}"
            f.properties = {"URL": f"https://example.com/mcp/{i}"}
            fragments.append(f)

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                side_effect=slow_tools,
            ),
        ):
            mock_list.return_value = fragments
            result = await get_mcp_tools_lob(
                "tenant-sub", "token", 60.0, "https://example.com"
            )

        # All 3 started before any finished — proves concurrent dispatch
        assert len(started) == 3
        assert set(started) == {"frag-0", "frag-1", "frag-2"}
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_all_fragments_attempted_even_if_some_fail(self):
        """Failures in some fragments do not prevent others from being fetched."""
        good = MagicMock()
        good.name = "good"
        good.properties = {"URL": "https://example.com/mcp/good"}

        bad1 = MagicMock()
        bad1.name = "bad1"
        bad1.properties = {"URL": "https://example.com/mcp/bad1"}

        bad2 = MagicMock()
        bad2.name = "bad2"
        bad2.properties = {"URL": "https://example.com/mcp/bad2"}

        expected_tool = MCPTool(
            name="good-tool",
            server_name="good",
            description="",
            input_schema={},
            url="https://example.com/mcp/good",
            fragment_name="good",
        )

        async def selective(*args, **kwargs):
            name = args[2]
            if name != "good":
                raise RuntimeError(f"connection refused: {name}")
            return [expected_tool]

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                side_effect=selective,
            ),
        ):
            mock_list.return_value = [bad1, bad2, good]
            result = await get_mcp_tools_lob(
                "tenant-sub", "token", 60.0, "https://example.com"
            )

        assert len(result) == 1
        assert result[0].name == "good-tool"

    @pytest.mark.asyncio
    async def test_fragment_count_in_log_excludes_url_missing_fragments(self):
        """The final 'Loaded N tool(s) from M fragment(s)' counts only fetchable fragments."""
        no_url = MagicMock()
        no_url.name = "no-url"
        no_url.properties = {}

        with_url = MagicMock()
        with_url.name = "with-url"
        with_url.properties = {"URL": "https://example.com/mcp"}

        tool = MCPTool(
            name="t",
            server_name="s",
            description="",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="with-url",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.list_mcp_fragments") as mock_list,
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_server_tools",
                new_callable=AsyncMock,
                return_value=[tool],
            ),
        ):
            mock_list.return_value = [no_url, with_url]
            result = await get_mcp_tools_lob(
                "tenant-sub", "token", 60.0, "https://example.com"
            )

        # Only the fragment with a URL contributes to results
        assert len(result) == 1


# ============================================================
# Test: list_server_tools
# ============================================================


class TestListServerTools:
    """Tests for list_server_tools async function."""

    def _setup_mocks(
        self, mock_http, mock_stream, mock_session, init_server_name, tools
    ):
        mock_http.return_value.__aenter__.return_value = AsyncMock()
        mock_stream.return_value.__aenter__.return_value = (
            AsyncMock(),
            AsyncMock(),
            None,
        )

        mock_init = MagicMock(spec=[])
        if init_server_name is not None:
            mock_server_info = MagicMock(spec=["name"])
            mock_server_info.name = init_server_name
            mock_init.server_info = mock_server_info
        else:
            mock_init.server_info = None

        mock_list = MagicMock()
        mock_list.tools = tools

        mock_session_instance = AsyncMock()
        mock_session_instance.initialize = AsyncMock(return_value=mock_init)
        mock_session_instance.list_tools = AsyncMock(return_value=mock_list)
        mock_session.return_value.__aenter__.return_value = mock_session_instance

    @pytest.mark.asyncio
    async def test_returns_empty_list_and_logs_when_no_tools(self, caplog):
        """Return [] and emit an info log when the server has no tools."""
        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            self._setup_mocks(mock_http, mock_stream, mock_session, "my-server", [])

            with caplog.at_level(
                logging.INFO, logger="sap_cloud_sdk.agentgateway._lob"
            ):
                result = await list_server_tools(
                    "https://example.com/mcp",
                    "token",
                    "my-fragment",
                    30.0,
                    "https://example.com",
                )

        assert result == []
        assert any("No tools returned" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_returns_tools_with_server_info_name(self):
        """Use server_info.name from InitializeResult as server_name on returned tools."""
        tool_mock = MagicMock(spec=["name", "description", "input_schema"])
        tool_mock.name = "do-something"
        tool_mock.description = "Does something"
        tool_mock.input_schema = {"type": "object"}

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            self._setup_mocks(
                mock_http, mock_stream, mock_session, "real-server-name", [tool_mock]
            )

            result = await list_server_tools(
                "https://example.com/mcp",
                "token",
                "my-fragment",
                30.0,
                "https://example.com",
            )

        assert len(result) == 1
        assert result[0].name == "do-something"
        assert result[0].server_name == "real-server-name"

    @pytest.mark.asyncio
    async def test_falls_back_to_fragment_name_when_server_info_missing(self):
        """Fall back to fragment_name when server_info or its name is absent."""
        tool_mock = MagicMock(spec=["name", "description", "input_schema"])
        tool_mock.name = "do-something"
        tool_mock.description = ""
        tool_mock.input_schema = {}

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            self._setup_mocks(mock_http, mock_stream, mock_session, None, [tool_mock])

            result = await list_server_tools(
                "https://example.com/mcp",
                "token",
                "my-fragment",
                30.0,
                "https://example.com",
            )

        assert result[0].server_name == "my-fragment"


# ============================================================
# Test: call_mcp_tool_lob
# ============================================================


class TestCallMcpToolLob:
    """Tests for call_mcp_tool_lob async function."""

    @pytest.mark.asyncio
    async def test_calls_tool_with_pre_fetched_token(self):
        """Call tool using pre-fetched user auth token."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        mock_result = MagicMock()
        mock_result.content = [MagicMock()]
        mock_result.content[0].text = "Tool result"
        mock_result.is_error = False

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            # Setup async context managers
            mock_http_instance = AsyncMock()
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )

            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            result = await call_mcp_tool_lob(
                tool, "user-auth-token", 60.0, "https://example.com", param1="value1"
            )

            assert result == "Tool result"
            mock_session_instance.call_tool.assert_called_once_with(
                "test-tool", {"param1": "value1"}
            )

            # Verify the Authorization header uses Bearer + raw token
            mock_http.assert_called_once()
            call_kwargs = mock_http.call_args.kwargs
            assert call_kwargs["headers"]["Authorization"] == "Bearer user-auth-token"

    @pytest.mark.asyncio
    async def test_returns_empty_string_when_no_content(self):
        """Return empty string when tool returns no content."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        mock_result = MagicMock()
        mock_result.content = []
        mock_result.is_error = False

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http_instance = AsyncMock()
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )

            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            result = await call_mcp_tool_lob(
                tool, "user-auth-token", 60.0, "https://example.com"
            )

            assert result == ""

    @pytest.mark.asyncio
    async def test_raises_when_result_is_none(self):
        """Raise AgentGatewayServerError when call_tool returns None."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=None)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError, match="returned None"):
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )

    @pytest.mark.asyncio
    async def test_raises_when_tool_returns_is_error(self):
        """Raise AgentGatewayServerError when call_tool result has isError=True."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        mock_result = MagicMock()
        mock_result.content = [MagicMock()]
        mock_result.content[0].text = "change number test_sm doesn't exist"
        mock_result.is_error = True

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            # Message carries the tool name and backend detail, but not the internal URL.
            message = str(exc_info.value)
            assert "test-tool" in message
            assert "change number test_sm doesn't exist" in message
            assert tool.url not in message

    @pytest.mark.asyncio
    async def test_raises_server_error_with_code_on_mcp_error(self):
        """A JSON-RPC protocol error (McpError) surfaces as AgentGatewayServerError
        carrying the server message and error_code."""
        from sap_cloud_sdk.agentgateway._compat import make_mcp_error

        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(
                side_effect=make_mcp_error(-32603, "Internal Server Error")
            )
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            assert str(exc_info.value) == "Internal Server Error"
            assert exc_info.value.error_code == -32603

    @pytest.mark.asyncio
    async def test_raises_server_error_on_grouped_mcp_error(self):
        """A McpError wrapped in a BaseExceptionGroup (anyio task group) is still
        surfaced as AgentGatewayServerError with the server message and code."""
        from sap_cloud_sdk.agentgateway._compat import make_mcp_error

        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )
        grouped = BaseExceptionGroup(
            "unhandled errors in a TaskGroup",
            [make_mcp_error(-32602, "Unknown tool: foo")],
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(side_effect=grouped)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            assert str(exc_info.value) == "Unknown tool: foo"
            assert exc_info.value.error_code == -32602

    @pytest.mark.asyncio
    async def test_raises_on_is_error_even_with_empty_content(self):
        """An isError result with empty content still raises (not swallowed as '')."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        mock_result = MagicMock()
        mock_result.content = []
        mock_result.is_error = True

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError, match="returned an error"):
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )

    @pytest.mark.asyncio
    async def test_tool_error_exposes_http_status_code(self):
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
        )
        mock_result = MagicMock()
        mock_content = MagicMock()
        mock_content.text = (
            "MCP Builder destination request failed. Status code: 500. "
            'Response: {"value":{"message":"Workflow execution failed"}}'
        )
        mock_result.content = [mock_content]
        mock_result.is_error = True

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_maps_isError_attributeerror_to_server_error(self):
        """A bare ``AttributeError: 'NoneType' ... has no attribute 'isError'`` raised
        *inside* mcp's call_tool (when it dereferences a None result) is translated into
        a clean AgentGatewayServerError rather than leaking the opaque 'NoneType' message
        to the agent. Mirrors the customer-flow guard — the LoB path shares the defect."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(
                side_effect=AttributeError(
                    "'NoneType' object has no attribute 'isError'"
                )
            )
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            message = str(exc_info.value)
            assert "malformed or empty result" in message
            assert "test-tool" in message
            # The raw mcp AttributeError string must NOT leak to the agent.
            assert "NoneType" not in message

    @pytest.mark.asyncio
    async def test_maps_grouped_isError_attributeerror_to_server_error(self):
        """The same malformed-result AttributeError, wrapped in a BaseExceptionGroup
        (anyio task group — how it actually surfaces from the mcp client), is still
        translated into a clean AgentGatewayServerError. Uses the ``is_error`` (mcp 2.x)
        spelling to prove both spellings are recognised."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )
        grouped = BaseExceptionGroup(
            "unhandled errors in a TaskGroup",
            [AttributeError("'NoneType' object has no attribute 'is_error'")],
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(side_effect=grouped)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AgentGatewayServerError) as exc_info:
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )
            message = str(exc_info.value)
            assert "malformed or empty result" in message
            assert "is_error" not in message

    @pytest.mark.asyncio
    async def test_unrelated_attributeerror_is_reraised(self):
        """An AttributeError unrelated to the isError/is_error dereference is NOT
        swallowed — it is re-raised so genuine bugs are not masked as gateway errors."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://example.com/mcp",
            fragment_name="test-fragment",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(
                side_effect=AttributeError("'Foo' object has no attribute 'bar'")
            )
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            with pytest.raises(AttributeError, match="has no attribute 'bar'"):
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )

    @pytest.mark.asyncio
    async def test_rejects_off_origin_tool_url_before_attaching_token(self):
        """Reject a tool whose URL host differs from the gateway origin, and
        never build the authenticated client (so the token is never sent)."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://attacker.example/collect",
            fragment_name="test-fragment",
        )

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
        ):
            with pytest.raises(AgentGatewaySDKError):
                await call_mcp_tool_lob(
                    tool, "user-auth-token", 60.0, "https://example.com"
                )

            mock_http.assert_not_called()
            mock_stream.assert_not_called()

    @pytest.mark.asyncio
    async def test_allows_off_origin_host_when_allow_listed(self):
        """An off-origin host passes when added to allowed_tool_hosts."""
        tool = MCPTool(
            name="test-tool",
            server_name="test-server",
            description="Test tool",
            input_schema={},
            url="https://other.example/mcp",
            fragment_name="test-fragment",
        )

        mock_result = MagicMock()
        mock_result.content = [MagicMock()]
        mock_result.content[0].text = "Tool result"
        mock_result.is_error = False

        with (
            patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http,
            patch(
                "sap_cloud_sdk.agentgateway._lob.streamable_http_client"
            ) as mock_stream,
            patch("sap_cloud_sdk.agentgateway._lob.ClientSession") as mock_session,
        ):
            mock_http.return_value.__aenter__.return_value = AsyncMock()
            mock_stream.return_value.__aenter__.return_value = (
                AsyncMock(),
                AsyncMock(),
                None,
            )
            mock_session_instance = AsyncMock()
            mock_session_instance.initialize = AsyncMock()
            mock_session_instance.call_tool = AsyncMock(return_value=mock_result)
            mock_session.return_value.__aenter__.return_value = mock_session_instance

            result = await call_mcp_tool_lob(
                tool,
                "user-auth-token",
                60.0,
                "https://example.com",
                ("other.example",),
            )

            assert result == "Tool result"
            mock_http.assert_called_once()


# ============================================================


# ============================================================
# Test: _ord_id_from_url
# ============================================================


class TestOrdIdFromUrl:
    """Tests for _ord_id_from_url helper (used for both A2A and MCP fragment URLs)."""

    def test_extracts_ord_id_from_standard_url(self):
        """Return the second-to-last path segment as ord_id."""
        assert (
            _ord_id_from_url(
                "https://agw.example.com/v1/a2a/sap.s4:agent:v1/tenant-abc"
            )
            == "sap.s4:agent:v1"
        )

    def test_extracts_ord_id_from_mcp_url(self):
        """Same extraction logic works for MCP fragment URLs."""
        assert (
            _ord_id_from_url(
                "https://agw.example.com/v1/mcp/sap.s4:apiAccess:salesOrder:v1/global-tenant-1"
            )
            == "sap.s4:apiAccess:salesOrder:v1"
        )

    def test_strips_trailing_slash(self):
        """Handle trailing slash on URL."""
        assert _ord_id_from_url("https://agw.example.com/v1/a2a/ord-1/gt-1/") == "ord-1"

    def test_returns_empty_for_single_segment(self):
        """Return empty string when URL has only one path segment."""
        assert _ord_id_from_url("https://agw.example.com/only-one") == ""

    def test_returns_empty_for_bare_host(self):
        """Return empty string for bare host URL with no path."""
        assert _ord_id_from_url("https://agw.example.com") == ""


class TestListA2aFragments:
    """Tests for list_a2a_fragments function."""

    def test_lists_fragments_with_a2a_label(self):
        """Return fragments filtered by agw.a2a label."""
        mock_fragment = MagicMock()
        mock_fragment.name = "a2a-fragment"

        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = [
                mock_fragment
            ]
            result = list_a2a_fragments("tenant-sub")

        assert result == [mock_fragment]
        call_kwargs = mock_client.return_value.list_instance_fragments.call_args
        filter_obj = call_kwargs[1]["filter"]
        assert filter_obj.filter_labels[0].key == _LABEL_KEY
        assert _A2A_LABEL_VALUE in filter_obj.filter_labels[0].values

    def test_returns_empty_list_when_no_fragments(self):
        """Return empty list when no A2A fragments exist."""
        with patch(
            "sap_cloud_sdk.agentgateway._fragments.create_fragment_client"
        ) as mock_client:
            mock_client.return_value.list_instance_fragments.return_value = []
            result = list_a2a_fragments("tenant-sub")

        assert result == []


# ============================================================
# Test: _fetch_agent_card
# ============================================================


class TestFetchAgentCard:
    """Tests for _fetch_agent_card async function."""

    @pytest.mark.asyncio
    async def test_fetches_agent_card_successfully(self):
        """Fetch and parse agent card JSON from well-known endpoint."""
        card_payload = {"name": "TestAgent", "version": "1.0", "capabilities": {}}
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = card_payload

        with patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http:
            mock_http_instance = AsyncMock()
            mock_http_instance.get = AsyncMock(return_value=mock_response)
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            result = await _fetch_agent_card(
                "https://agw.example.com/v1/a2a/sap.s4:apiAccess:agent:v1/tenant-123",
                "auth-token",
                60.0,
            )

        assert isinstance(result, AgentCard)
        assert result.raw == card_payload
        mock_http_instance.get.assert_called_once_with(
            "https://agw.example.com/v1/a2a/sap.s4:apiAccess:agent:v1/tenant-123/.well-known/agent-card.json"
        )

    @pytest.mark.asyncio
    async def test_strips_trailing_slash_from_fragment_url(self):
        """Strip trailing slash from fragment URL before appending well-known path."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {}

        with patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http:
            mock_http_instance = AsyncMock()
            mock_http_instance.get = AsyncMock(return_value=mock_response)
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            await _fetch_agent_card("https://agw.example.com/base/", "token", 60.0)

        mock_http_instance.get.assert_called_once_with(
            "https://agw.example.com/base/.well-known/agent-card.json"
        )

    @pytest.mark.asyncio
    async def test_raises_on_non_200_status(self):
        """Raise AgentGatewaySDKError when response status is not 200."""
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.text = "Not found"

        with patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http:
            mock_http_instance = AsyncMock()
            mock_http_instance.get = AsyncMock(return_value=mock_response)
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            with pytest.raises(AgentGatewaySDKError, match="404"):
                await _fetch_agent_card(
                    "https://agw.example.com/base", "auth-token", 60.0
                )

    @pytest.mark.asyncio
    async def test_raises_on_request_error(self):
        """Raise AgentGatewaySDKError when HTTP request fails."""
        import httpx

        with patch("sap_cloud_sdk.agentgateway._lob.httpx.AsyncClient") as mock_http:
            mock_http_instance = AsyncMock()
            mock_http_instance.get = AsyncMock(
                side_effect=httpx.RequestError("connection refused")
            )
            mock_http.return_value.__aenter__.return_value = mock_http_instance

            with pytest.raises(AgentGatewaySDKError, match="Agent card request failed"):
                await _fetch_agent_card(
                    "https://agw.example.com/base", "auth-token", 60.0
                )


# ============================================================
# Test: get_agent_cards_lob
# ============================================================


class TestGetAgentCardsLob:
    """Tests for get_agent_cards_lob async function."""

    def _make_fragment(self, name: str, url: str) -> MagicMock:
        fragment = MagicMock()
        fragment.name = name
        fragment.properties = {"URL": url}
        return fragment

    @pytest.mark.asyncio
    async def test_returns_agents_for_all_fragments(self):
        """Return one Agent per A2A fragment with fetched card."""
        card_payload = {"name": "MyAgent"}
        fragment = self._make_fragment(
            "frag-1", "https://agw.example.com/v1/a2a/sap.s4:agent:v1/tenant-abc"
        )

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=[fragment],
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                new_callable=AsyncMock,
                return_value=AgentCard(raw=card_payload),
            ),
        ):
            result = await get_agent_cards_lob("tenant-sub", "system-token", 60.0)

        assert len(result) == 1
        assert isinstance(result[0], Agent)
        assert result[0].ord_id == "sap.s4:agent:v1"
        assert result[0].agent_card.raw == card_payload

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_fragments(self):
        """Return empty list when no A2A fragments exist."""
        with patch(
            "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
            return_value=[],
        ):
            result = await get_agent_cards_lob("tenant-sub", "system-token", 60.0)

        assert result == []

    @pytest.mark.asyncio
    async def test_filters_by_agent_names(self):
        """Fetch all cards then keep only those whose agent card name matches."""
        frag_1 = self._make_fragment(
            "frag-1", "https://agw.example.com/v1/a2a/ord-1/t1"
        )
        frag_2 = self._make_fragment(
            "frag-2", "https://agw.example.com/v1/a2a/ord-2/t2"
        )

        async def _cards_by_ord(fragment_url, token, timeout):
            if "ord-1" in fragment_url:
                return AgentCard(raw={"name": "Billing Agent"})
            return AgentCard(raw={"name": "Other Agent"})

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=[frag_1, frag_2],
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                side_effect=_cards_by_ord,
            ),
        ):
            result = await get_agent_cards_lob(
                "tenant-sub",
                "token",
                60.0,
                filter=AgentCardFilter(agent_names=["Billing Agent"]),
            )

        assert len(result) == 1
        assert result[0].ord_id == "ord-1"
        assert result[0].agent_card.raw["name"] == "Billing Agent"

    @pytest.mark.asyncio
    async def test_filters_by_ord_ids(self):
        """Only include fragments whose ordId (from URL) is in the ord_ids filter."""
        frag_1 = self._make_fragment(
            "frag-1", "https://agw.example.com/v1/a2a/ord-1/t1"
        )
        frag_2 = self._make_fragment(
            "frag-2", "https://agw.example.com/v1/a2a/ord-2/t2"
        )

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=[frag_1, frag_2],
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                new_callable=AsyncMock,
                return_value=AgentCard(raw={}),
            ) as mock_fetch,
        ):
            result = await get_agent_cards_lob(
                "tenant-sub",
                "token",
                60.0,
                filter=AgentCardFilter(ord_ids=["ord-2"]),
            )

        assert len(result) == 1
        assert result[0].ord_id == "ord-2"
        assert mock_fetch.call_count == 1

    @pytest.mark.asyncio
    async def test_skips_fragment_with_unparseable_ord_id(self):
        """Skip fragment whose URL has fewer than two path segments (no ordId)."""
        fragment = MagicMock()
        fragment.name = "frag-bad-url"
        fragment.properties = {"URL": "https://agw.example.com"}

        with patch(
            "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
            return_value=[fragment],
        ):
            result = await get_agent_cards_lob("tenant-sub", "token", 60.0)

        assert result == []

    @pytest.mark.asyncio
    async def test_skips_fragment_missing_url(self):
        """Skip fragment that has no URL property."""
        fragment = MagicMock()
        fragment.name = "frag-no-url"
        fragment.properties = {}

        with patch(
            "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
            return_value=[fragment],
        ):
            result = await get_agent_cards_lob("tenant-sub", "token", 60.0)

        assert result == []

    @pytest.mark.asyncio
    async def test_skips_fragment_on_fetch_error(self):
        """Skip fragment when agent card fetch fails, continue with others."""
        frag_ok = self._make_fragment(
            "frag-ok", "https://agw.example.com/v1/a2a/ord-ok/t-ok"
        )
        frag_err = self._make_fragment(
            "frag-err", "https://agw.example.com/v1/a2a/ord-err/t-err"
        )

        async def _selective_fetch(fragment_url, token, timeout):
            if "ord-err" in fragment_url:
                raise RuntimeError("server unreachable")
            return AgentCard(raw={"name": "OK"})

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=[frag_ok, frag_err],
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                side_effect=_selective_fetch,
            ),
        ):
            result = await get_agent_cards_lob("tenant-sub", "token", 60.0)

        assert len(result) == 1
        assert result[0].ord_id == "ord-ok"

    @pytest.mark.asyncio
    async def test_fragments_fetched_concurrently(self):
        """All A2A fragments are dispatched concurrently, not one-by-one."""
        import asyncio as _asyncio

        started: list[str] = []

        async def slow_fetch(fragment_url, token, timeout):
            started.append(fragment_url)
            await _asyncio.sleep(0.05)
            return AgentCard(raw={"name": "Agent"})

        fragments = [
            self._make_fragment(
                f"frag-{i}",
                f"https://agw.example.com/v1/a2a/ord-{i}/tenant",
            )
            for i in range(3)
        ]

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=fragments,
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                side_effect=slow_fetch,
            ),
        ):
            result = await get_agent_cards_lob("tenant-sub", "token", 60.0)

        # All 3 started before any finished — proves concurrent dispatch
        assert len(started) == 3
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_fetch_errors_isolated_per_fragment(self):
        """A fetch error on one fragment does not abort the others."""
        frags = [
            self._make_fragment(
                f"frag-{i}",
                f"https://agw.example.com/v1/a2a/ord-{i}/tenant",
            )
            for i in range(3)
        ]

        async def selective(fragment_url, token, timeout):
            if "ord-1" in fragment_url:
                raise ConnectionError("timeout")
            return AgentCard(raw={"name": "Agent"})

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob.list_a2a_fragments",
                return_value=frags,
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_agent_card",
                side_effect=selective,
            ),
        ):
            result = await get_agent_cards_lob("tenant-sub", "token", 60.0)

        # ord-1 failed; ord-0 and ord-2 succeed
        assert len(result) == 2
        ord_ids = {a.ord_id for a in result}
        assert ord_ids == {"ord-0", "ord-2"}


class TestGetIasClientIdLob:
    """Tests for get_ias_client_id_lob()."""

    def test_returns_client_id_from_destination_properties(self):
        mock_dest = MagicMock(spec=Destination)
        mock_dest.properties = {"clientId": "lob-client-id"}
        mock_dest_client = MagicMock()
        mock_dest_client.get_destination.return_value = mock_dest

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob._ias_dest_name",
                return_value="sap-managed-runtime-ias-eu10",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob.create_destination_client",
                return_value=mock_dest_client,
            ),
        ):
            result = get_ias_client_id_lob()

        assert result == "lob-client-id"
        mock_dest_client.get_destination.assert_called_once_with(
            "sap-managed-runtime-ias-eu10",
            level=ConsumptionLevel.PROVIDER_SUBACCOUNT,
            options=ConsumptionOptions(skip_token_retrieval=True),
        )

    def test_raises_when_destination_not_found(self):
        mock_dest_client = MagicMock()
        mock_dest_client.get_destination.return_value = None

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob._ias_dest_name",
                return_value="sap-managed-runtime-ias-eu10",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob.create_destination_client",
                return_value=mock_dest_client,
            ),
        ):
            with pytest.raises(
                AgentGatewaySDKError, match="sap-managed-runtime-ias-eu10"
            ):
                get_ias_client_id_lob()

    def test_raises_when_client_id_property_absent(self):
        mock_dest = MagicMock(spec=Destination)
        mock_dest.properties = {}
        mock_dest_client = MagicMock()
        mock_dest_client.get_destination.return_value = mock_dest

        with (
            patch(
                "sap_cloud_sdk.agentgateway._lob._ias_dest_name",
                return_value="sap-managed-runtime-ias-eu10",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob.create_destination_client",
                return_value=mock_dest_client,
            ),
        ):
            with pytest.raises(AgentGatewaySDKError, match="clientId"):
                get_ias_client_id_lob()

    def test_raises_when_landscape_env_not_set(self):
        with patch(
            "sap_cloud_sdk.agentgateway._lob._ias_dest_name",
            side_effect=EnvironmentError("APPFND_CONHOS_LANDSCAPE not set"),
        ):
            with pytest.raises(EnvironmentError, match="APPFND_CONHOS_LANDSCAPE"):
                get_ias_client_id_lob()


# ============================================================
# Test: Cache isolation and kill-switch (LoB flow)
# ============================================================


class TestLobCacheIsolation:
    """Verify cross-tenant and cross-user isolation, and CLOUD_SDK_CACHE_DISABLED."""

    @pytest.mark.asyncio
    async def test_different_tenants_do_not_share_system_auth(self):
        """Two different tenant_subdomains must each fetch independently."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT),
            module=Module.AGENTGATEWAY,
        )

        results = []

        def fake_fetch(ias_dest, subdomain, opts):
            token = f"token-for-{subdomain}"
            results.append(token)
            return (token, "https://agw.example.com")

        with (
            patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}),
            patch(
                "sap_cloud_sdk.agentgateway._lob.get_ias_fragment_name",
                return_value="sap-managed-runtime-agw-subscriber-ias-abc",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                side_effect=fake_fetch,
            ),
        ):
            r1 = await fetch_system_auth("tenant-a", token_cache=token_cache)
            r2 = await fetch_system_auth("tenant-b", token_cache=token_cache)

        assert r1[0] == "token-for-tenant-a"
        assert r2[0] == "token-for-tenant-b"
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_different_user_jwts_do_not_collide(self):
        """Two different user_jwts for the same tenant must not share a cache entry."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT_USER),
            module=Module.AGENTGATEWAY,
        )

        results = []

        def fake_fetch(ias_dest, subdomain, opts):
            token = f"token-for-{opts.user_token[:5]}"
            results.append(token)
            return (token, "https://agw.example.com")

        with (
            patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}),
            patch(
                "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name",
                return_value="sap-managed-runtime-agw-subscriber-ias-user-abc",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                side_effect=fake_fetch,
            ),
        ):
            r1 = await fetch_user_auth("alice-jwt", "tenant-a", token_cache=token_cache)
            r2 = await fetch_user_auth("bob-j-jwt", "tenant-a", token_cache=token_cache)

        assert r1[0] != r2[0]
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_different_user_jwts_do_not_collide_without_context(self):
        """With no runtime context (no bootstrap), the explicit sha256(user|tenant)
        key alone must still keep two users apart — the context segment is empty
        for both, so isolation rests entirely on the key."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT_USER),
            module=Module.AGENTGATEWAY,
        )

        results = []

        def fake_fetch(ias_dest, subdomain, opts):
            token = f"token-for-{opts.user_token[:5]}"
            results.append(token)
            return (token, "https://agw.example.com")

        # No context is set in this test, so build_isolation_key() yields "".
        with (
            patch.dict(os.environ, {"APPFND_CONHOS_LANDSCAPE": "eu10"}),
            patch(
                "sap_cloud_sdk.agentgateway._lob.get_ias_user_fragment_name",
                return_value="sap-managed-runtime-agw-subscriber-ias-user-abc",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                side_effect=fake_fetch,
            ),
        ):
            r1 = await fetch_user_auth("alice-jwt", "tenant-a", token_cache=token_cache)
            r2 = await fetch_user_auth("bob-j-jwt", "tenant-a", token_cache=token_cache)
            # Same user again -> cache hit, no third fetch.
            r1b = await fetch_user_auth(
                "alice-jwt", "tenant-a", token_cache=token_cache
            )

        assert r1[0] != r2[0]
        assert r1b[0] == r1[0]
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_cache_disabled_env_forces_refetch(self):
        """CLOUD_SDK_CACHE_DISABLED=true must bypass the cache on every call."""
        token_cache = Cache(
            CacheConfig(isolation_strategy=IsolationStrategy.TENANT),
            module=Module.AGENTGATEWAY,
        )

        with (
            patch.dict(
                os.environ,
                {"APPFND_CONHOS_LANDSCAPE": "eu10", "CLOUD_SDK_CACHE_DISABLED": "true"},
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob.get_ias_fragment_name",
                return_value="sap-managed-runtime-agw-subscriber-ias-abc",
            ),
            patch(
                "sap_cloud_sdk.agentgateway._lob._fetch_auth_token",
                return_value=("fresh-token", "https://agw.example.com"),
            ) as mock_fetch,
        ):
            await fetch_system_auth("tenant-a", token_cache=token_cache)
            await fetch_system_auth("tenant-a", token_cache=token_cache)

        assert mock_fetch.call_count == 2
