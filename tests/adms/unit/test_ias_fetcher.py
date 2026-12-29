"""Unit tests for IasTokenFetcher."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import requests

from sap_cloud_sdk.adms._ias_fetcher import (
    IasTokenFetcher,
)
from sap_cloud_sdk.adms._token_cache import InMemoryTokenCache
from sap_cloud_sdk.adms.config import AdmsConfig
from sap_cloud_sdk.adms.exceptions import AuthError


def _make_token_response(token: str = "core-access-token", expires_in: int = 3600):
    resp = MagicMock()
    resp.ok = True
    resp.json.return_value = {"access_token": token, "expires_in": expires_in}
    return resp


def _make_config(
    ias_url: str = "https://tenant.accounts.ondemand.com",
    client_id: str = "client-id",
    client_secret: str = "client-secret",
    resource: str | None = None,
) -> AdmsConfig:
    return AdmsConfig(
        service_url="https://adm.example.com",
        ias_url=ias_url,
        client_id=client_id,
        client_secret=client_secret,
        resource=resource,
    )


@pytest.fixture
def config() -> AdmsConfig:
    return _make_config()


@pytest.fixture
def mock_session():
    return MagicMock(spec=requests.Session)


@pytest.fixture
def fetcher(config, mock_session):
    return IasTokenFetcher(config=config, session=mock_session)


class TestIasTokenFetcherCore:
    def test_get_token_calls_correct_endpoint(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response()
        token = fetcher.get_token()
        assert token == "core-access-token"
        mock_session.post.assert_called_once()
        url = mock_session.post.call_args[0][0]
        assert url == "https://tenant.accounts.ondemand.com/oauth2/token"

    def test_ias_url_trailing_slash_normalised(self, mock_session):
        config = _make_config(ias_url="https://tenant.accounts.ondemand.com/")
        fetcher = IasTokenFetcher(config=config, session=mock_session)
        mock_session.post.return_value = _make_token_response()
        fetcher.get_token()
        url = mock_session.post.call_args[0][0]
        assert url == "https://tenant.accounts.ondemand.com/oauth2/token"

    def test_token_is_cached(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response()
        t1 = fetcher.get_token()
        t2 = fetcher.get_token()
        assert t1 == t2 == "core-access-token"
        assert mock_session.post.call_count == 1

    def test_expired_token_refreshed(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response()
        fetcher.get_token()
        fetcher._cache.set(fetcher._cc_cache_key, "stale", 0)
        t2 = fetcher.get_token()
        assert t2 == "core-access-token"
        assert mock_session.post.call_count == 2

    def test_http_error_raises_auth_error(self, fetcher, mock_session):
        resp = MagicMock()
        resp.ok = False
        resp.status_code = 401
        resp.text = "Unauthorized"
        mock_session.post.return_value = resp
        with pytest.raises(AuthError, match="401"):
            fetcher.get_token()

    def test_missing_access_token_raises_auth_error(self, fetcher, mock_session):
        resp = MagicMock()
        resp.ok = True
        resp.json.return_value = {"expires_in": 3600}
        mock_session.post.return_value = resp
        with pytest.raises(AuthError, match="access_token"):
            fetcher.get_token()

    def test_network_error_raises_auth_error(self, fetcher, mock_session):
        mock_session.post.side_effect = requests.RequestException("timeout")
        with pytest.raises(AuthError, match="token request failed"):
            fetcher.get_token()

    def test_non_integer_expires_in_raises_auth_error(self, fetcher, mock_session):
        """A misbehaving proxy/IAS response with ``expires_in: "abc"`` must
        surface as ``AuthError`` rather than a raw ``ValueError``."""
        resp = MagicMock()
        resp.ok = True
        resp.json.return_value = {"access_token": "tok", "expires_in": "not-a-number"}
        mock_session.post.return_value = resp
        with pytest.raises(AuthError, match="non-integer 'expires_in'"):
            fetcher.get_token()

    def test_null_expires_in_raises_auth_error(self, fetcher, mock_session):
        """``expires_in: null`` (explicit JSON null) must surface as ``AuthError``."""
        resp = MagicMock()
        resp.ok = True
        resp.json.return_value = {"access_token": "tok", "expires_in": None}
        mock_session.post.return_value = resp
        with pytest.raises(AuthError, match="non-integer 'expires_in'"):
            fetcher.get_token()

    def test_default_expiry_when_no_expires_in(self, fetcher, mock_session):
        """An IAS response that omits ``expires_in`` entirely must fall back to
        the default TTL and still cache the token."""
        resp = MagicMock()
        resp.ok = True
        resp.json.return_value = {"access_token": "tok"}  # no expires_in
        mock_session.post.return_value = resp
        token = fetcher.get_token()
        assert token == "tok"
        assert fetcher._cache.get(fetcher._cc_cache_key) == "tok"

    def test_exchange_token_uses_jwt_bearer_grant(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response("obo-token")
        result = fetcher.exchange_token("user.jwt.here")
        assert result == "obo-token"
        payload = mock_session.post.call_args[1]["data"]
        assert payload["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert payload["assertion"] == "user.jwt.here"

    def test_exchange_token_not_cached(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response("obo-token")
        fetcher.exchange_token("jwt-1")
        fetcher.exchange_token("jwt-2")
        assert mock_session.post.call_count == 2
        # In-memory cache must not be populated by OBO calls.
        assert fetcher._cache.get(fetcher._cc_cache_key) is None

    def test_custom_cache_used(self, config, mock_session):
        custom = InMemoryTokenCache()
        fetcher = IasTokenFetcher(config=config, session=mock_session, cache=custom)
        mock_session.post.return_value = _make_token_response("tok")
        fetcher.get_token()
        assert custom.get(fetcher._cc_cache_key) == "tok"

    def test_grant_type_is_client_credentials(self, fetcher, mock_session):
        mock_session.post.return_value = _make_token_response()
        fetcher.get_token()
        payload = mock_session.post.call_args[1]["data"]
        assert payload["grant_type"] == "client_credentials"
        assert payload["client_id"] == "client-id"
        assert payload["client_secret"] == "client-secret"

    def test_obo_and_cc_caches_are_isolated(self, fetcher, mock_session):
        """Interleaving ``get_token`` (cached) with ``exchange_token`` (not cached)
        must not collide on a shared cache key.

        Why: OBO tokens are scoped to a specific end-user JWT; sharing them
        across users would be a privilege boundary violation.  CC tokens are
        the application's own credential and should be cached for reuse.
        A naive single-key cache would either leak OBO tokens to CC callers
        or cache-bust CC on every OBO call.
        """
        mock_session.post.side_effect = [
            _make_token_response("cc-token"),  # first get_token → IAS hit
            _make_token_response("obo-token-a"),  # exchange_token(jwt_a) → IAS hit
            _make_token_response("obo-token-b"),  # exchange_token(jwt_b) → IAS hit
        ]

        cc1 = fetcher.get_token()
        obo_a = fetcher.exchange_token("jwt-a")
        cc2 = fetcher.get_token()  # must hit cache → no extra IAS call
        obo_b = fetcher.exchange_token("jwt-b")

        assert cc1 == cc2 == "cc-token"
        assert obo_a == "obo-token-a"
        assert obo_b == "obo-token-b"
        # 1 CC fetch (cached on second call) + 2 OBO fetches (never cached) = 3.
        assert mock_session.post.call_count == 3

        cc_grant_calls = [
            call
            for call in mock_session.post.call_args_list
            if call[1]["data"]["grant_type"] == "client_credentials"
        ]
        assert len(cc_grant_calls) == 1


class TestIasTokenFetcherRotation:
    def test_proactive_rotation_clears_cache_when_binding_changed(self, mock_session):
        original_config = _make_config()
        new_config = _make_config(client_id="new-client-id", client_secret="new-secret")

        mock_session.post.return_value = _make_token_response("new-token")

        mock_factory = MagicMock(return_value=original_config)
        mock_factory.has_changed = MagicMock(side_effect=[False, True])

        fetcher = IasTokenFetcher(config=mock_factory, session=mock_session)
        # Seed the cache
        mock_session.post.return_value = _make_token_response("old-token")
        fetcher.get_token()
        assert fetcher._cache.get(fetcher._cc_cache_key) == "old-token"

        # Next call: has_changed() returns True → cache is cleared → new token fetched
        mock_factory.return_value = new_config
        mock_session.post.return_value = _make_token_response("new-token")
        token = fetcher.get_token()

        assert token == "new-token"
        assert fetcher._config is new_config

    def test_no_cache_clear_when_binding_unchanged(self, mock_session):
        config = _make_config()
        mock_session.post.return_value = _make_token_response("cached-token")

        mock_factory = MagicMock(return_value=config)
        mock_factory.has_changed = MagicMock(return_value=False)

        fetcher = IasTokenFetcher(config=mock_factory, session=mock_session)
        fetcher.get_token()  # populates cache

        mock_session.post.reset_mock()
        fetcher.get_token()  # second call: has_changed() False → cache hit

        mock_session.post.assert_not_called()

    def test_static_config_skips_rotation_check(self, config, mock_session):
        mock_session.post.return_value = _make_token_response("tok")
        fetcher = IasTokenFetcher(config=config, session=mock_session)
        fetcher.get_token()
        # No has_changed attribute on a plain AdmsConfig — should not raise
        assert fetcher._cache.get(fetcher._cc_cache_key) == "tok"


def _session_returning(*tokens: str) -> MagicMock:
    session = MagicMock(spec=requests.Session)
    session.post.side_effect = [_make_token_response(t) for t in tokens]
    return session


def _rotating_factory(*configs: AdmsConfig) -> MagicMock:
    """Config factory that reports a change before switching to the next config."""
    state = {"i": 0, "pending": False}

    def factory():
        if state["pending"]:
            state["i"] += 1
            state["pending"] = False
        return configs[state["i"]]

    def has_changed():
        return state["pending"]

    mock = MagicMock(side_effect=factory)
    mock.has_changed = MagicMock(side_effect=has_changed)
    mock.rotate = lambda: state.update(pending=True)
    return mock


class TestSharedTokenCache:
    """One TokenCache shared by fetchers with different bindings."""

    @pytest.mark.parametrize(
        "config_a,config_b",
        [
            (_make_config(client_id="client-a"), _make_config(client_id="client-b")),
            (
                _make_config(ias_url="https://tenant-a.accounts.ondemand.com"),
                _make_config(ias_url="https://tenant-b.accounts.ondemand.com"),
            ),
            (_make_config(resource="urn:app-a"), _make_config(resource="urn:app-b")),
            (_make_config(resource=None), _make_config(resource="urn:app-b")),
        ],
        ids=["client_id", "ias_url", "resource", "resource-none-vs-set"],
    )
    def test_different_bindings_get_their_own_token(self, config_a, config_b):
        shared = InMemoryTokenCache()
        session_a = _session_returning("token-a")
        session_b = _session_returning("token-b")
        fetcher_a = IasTokenFetcher(config=config_a, session=session_a, cache=shared)
        fetcher_b = IasTokenFetcher(config=config_b, session=session_b, cache=shared)

        assert fetcher_a.get_token() == "token-a"
        assert fetcher_b.get_token() == "token-b"
        assert fetcher_a.get_token() == "token-a"
        session_a.post.assert_called_once()
        session_b.post.assert_called_once()
        assert session_b.post.call_args[0][0] == (
            config_b.ias_url.rstrip("/") + "/oauth2/token"
        )

    def test_same_binding_reuses_cached_token(self):
        shared = InMemoryTokenCache()
        session_a = _session_returning("token-a")
        session_b = MagicMock(spec=requests.Session)
        fetcher_a = IasTokenFetcher(
            config=_make_config(), session=session_a, cache=shared
        )
        fetcher_b = IasTokenFetcher(
            config=_make_config(), session=session_b, cache=shared
        )

        assert fetcher_a.get_token() == "token-a"
        assert fetcher_b.get_token() == "token-a"
        session_b.post.assert_not_called()

    def test_cache_key_does_not_contain_secret_or_raw_identity(self):
        fetcher = IasTokenFetcher(
            config=_make_config(client_id="my-client", client_secret="s3cr3t-value"),
            session=MagicMock(spec=requests.Session),
        )
        assert fetcher._cc_cache_key.startswith("adms:cc:")
        assert "s3cr3t-value" not in fetcher._cc_cache_key
        assert "my-client" not in fetcher._cc_cache_key

    def test_field_boundaries_do_not_collide(self):
        a = IasTokenFetcher(
            config=_make_config(client_id="x:y", resource=None),
            session=MagicMock(spec=requests.Session),
        )
        b = IasTokenFetcher(
            config=_make_config(client_id="x", resource="y"),
            session=MagicMock(spec=requests.Session),
        )
        assert a._cc_cache_key != b._cc_cache_key


class TestRotationWithCache:
    def test_old_token_not_returned_after_rotation(self):
        factory = _rotating_factory(
            _make_config(client_id="old-client"), _make_config(client_id="new-client")
        )
        session = _session_returning("old-token", "new-token")
        fetcher = IasTokenFetcher(config=factory, session=session)

        assert fetcher.get_token() == "old-token"
        factory.rotate()
        assert fetcher.get_token() == "new-token"
        assert session.post.call_args[1]["data"]["client_id"] == "new-client"

    def test_secret_only_rotation_drops_cached_token(self):
        factory = _rotating_factory(
            _make_config(client_secret="old-secret"),
            _make_config(client_secret="new-secret"),
        )
        session = _session_returning("old-token", "new-token")
        fetcher = IasTokenFetcher(config=factory, session=session)

        assert fetcher.get_token() == "old-token"
        factory.rotate()
        assert fetcher.get_token() == "new-token"
        assert session.post.call_count == 2

    def test_injected_cache_is_kept_after_rotation(self):
        injected = InMemoryTokenCache()
        factory = _rotating_factory(
            _make_config(client_id="old-client"), _make_config(client_id="new-client")
        )
        session = _session_returning("old-token", "new-token")
        fetcher = IasTokenFetcher(config=factory, session=session, cache=injected)
        old_key = fetcher._cc_cache_key

        fetcher.get_token()
        factory.rotate()
        fetcher.get_token()

        assert fetcher._cache is injected
        assert injected.get(fetcher._cc_cache_key) == "new-token"
        assert injected.get(old_key) is None

    def test_rotation_does_not_evict_other_bindings(self):
        shared = InMemoryTokenCache()
        other = IasTokenFetcher(
            config=_make_config(client_id="other"),
            session=_session_returning("other-token"),
            cache=shared,
        )
        other.get_token()
        factory = _rotating_factory(
            _make_config(client_id="old-client"), _make_config(client_id="new-client")
        )
        fetcher = IasTokenFetcher(
            config=factory, session=_session_returning("old", "new"), cache=shared
        )
        fetcher.get_token()
        factory.rotate()
        fetcher.get_token()

        assert shared.get(other._cc_cache_key) == "other-token"

    def test_in_flight_token_from_old_credentials_is_not_cached(self):
        """A request that started before rotation must not fill the cache."""
        injected = InMemoryTokenCache()
        factory = _rotating_factory(
            _make_config(client_secret="old-secret"),
            _make_config(client_secret="new-secret"),
        )
        session = MagicMock(spec=requests.Session)
        fetcher = IasTokenFetcher(config=factory, session=session, cache=injected)

        def post_while_rotating(*args, **kwargs):
            # Rotation completes while the old-credential request is in flight.
            factory.rotate()
            fetcher._refresh_if_rotated()
            return _make_token_response("stale-token")

        session.post.side_effect = post_while_rotating
        assert fetcher.get_token() == "stale-token"
        assert injected.get(fetcher._cc_cache_key) is None

        session.post.side_effect = [_make_token_response("fresh-token")]
        assert fetcher.get_token() == "fresh-token"
        assert session.post.call_args[1]["data"]["client_secret"] == "new-secret"
