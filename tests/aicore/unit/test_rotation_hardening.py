"""Hardening tests for AI Core credential rotation (``_rotation``).

Covers the behaviour added on top of the rotating token creator:

* a shared token-creator cache, so the per-request SAP config LiteLLM builds
  does not mint a new OAuth token on every call;
* ``invalidate_cached_tokens`` and HTTP 401 detection, so an inference request
  rejected by AI Core with a cached bearer token heals on the retry;
* a periodic re-read, so a rotation without a directory mtime change is
  picked up proactively;
* ``os.environ`` kept in sync with the rotated credential.

The end-to-end tests drive the real ``litellm.completion`` and the real
LiteLLM SAP provider. Only the network edges are stubbed: the OAuth token mint
(``credentials._get_httpx_client``) and the AI Core HTTP handler
``get`` / ``post``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import litellm
import pytest
from litellm.llms.custom_httpx import http_handler as _hh

from sap_cloud_sdk.aicore import _rotation, set_aicore_config
from sap_cloud_sdk.aicore.completion import acompletion as sdk_acompletion
from sap_cloud_sdk.aicore.completion import completion as sdk_completion
from tests.aicore.unit._token_stub import TokenEndpoint

_ENV_VARS = (
    "AICORE_CLIENT_ID",
    "AICORE_CLIENT_SECRET",
    "AICORE_AUTH_URL",
    "AICORE_BASE_URL",
    "AICORE_RESOURCE_GROUP",
    "AICORE_SERVICE_KEY",
    "AICORE_PROXY_URL",
    "AICORE_DESTINATION_NAME",
    "AICORE_TRANSPARENT_TLS",
)

_CHAT_BODY = {
    "request_id": "r1",
    "module_results": {},
    "final_result": {
        "id": "c1",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    },
}


# AI Core's response when the input filter blocks a prompt.
_INPUT_FILTER_BODY = {
    "error": {
        "request_id": "req-input-filter",
        "code": 400,
        "message": "Content filtered.",
        "location": "Filtering Module - Input Filter",
        "intermediate_results": {
            "input_filtering": {
                "data": {"azure_content_safety": {"Hate": 0, "Violence": 4}}
            }
        },
    }
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_secret(base: Path, secret: str, instance: str = "aicore-instance") -> Path:
    secret_dir = base / "aicore" / instance
    secret_dir.mkdir(parents=True, exist_ok=True)
    (secret_dir / "clientid").write_text("client-id-1")
    (secret_dir / "clientsecret").write_text(secret)
    (secret_dir / "url").write_text("https://auth.example.com")
    (secret_dir / "serviceurls").write_text('{"AI_API_URL": "https://api.example.com"}')
    return secret_dir


def _bump_mtime(secret_dir: Path) -> None:
    st = secret_dir.stat()
    os.utime(secret_dir, (st.st_atime + 10, st.st_mtime + 10))


class _AiCore:
    """Stub of the AI Core HTTP API behind the LiteLLM SAP provider."""

    def __init__(self) -> None:
        self.rejected_tokens: set[str] = set()
        self.auth_headers: list[str | None] = []
        # When set, an accepted token gets AI Core's input-filter 400.
        self.input_filter_blocks = False

    def get(self, _handler: Any, url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        request = httpx.Request("GET", url)
        if url.endswith("/lm/deployments"):
            return httpx.Response(
                200,
                json={
                    "resources": [
                        {
                            "scenarioId": "orchestration",
                            "configurationId": "cfg-1",
                            "deploymentUrl": "https://api.example.com/v2/inference/d1",
                            "createdAt": "2025-01-01T00:00:00Z",
                        }
                    ]
                },
                request=request,
            )
        return httpx.Response(
            200, json={"executableId": "orchestration"}, request=request
        )

    def post(
        self, _handler: Any, url: str, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        headers = kwargs.get("headers") or {}
        token = headers.get("Authorization")
        self.auth_headers.append(token)
        request = httpx.Request("POST", url)
        if token in self.rejected_tokens:
            response = httpx.Response(
                401, json={"error": "unauthorized"}, request=request
            )
            raise httpx.HTTPStatusError("401", request=request, response=response)
        if self.input_filter_blocks:
            response = httpx.Response(400, json=_INPUT_FILTER_BODY, request=request)
            raise httpx.HTTPStatusError("400", request=request, response=response)
        return httpx.Response(200, json=_CHAT_BODY, request=request)


@pytest.fixture
def secret_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVICE_BINDING_ROOT", str(tmp_path))
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    directory = _write_secret(tmp_path, "SECRET_A")
    with patch("sap_cloud_sdk.aicore.set_filtering"):
        set_aicore_config()
    return directory


@pytest.fixture
def network():
    """Stub the token mint and AI Core HTTP. Yields (token_endpoint, aicore)."""
    endpoint = TokenEndpoint(token_format=lambda secret, n: f"{secret}-{n}")
    aicore = _AiCore()

    def _get(handler, url, *args, **kwargs):
        return aicore.get(handler, url, *args, **kwargs)

    def _post(handler, url, *args, **kwargs):
        return aicore.post(handler, url, *args, **kwargs)

    with (
        endpoint.patch(),
        patch.object(_hh.HTTPHandler, "get", _get),
        patch.object(_hh.HTTPHandler, "post", _post),
        patch("sap_cloud_sdk.aicore.set_filtering"),
    ):
        yield endpoint, aicore


def _chat() -> Any:
    return litellm.completion(
        model="sap/gpt-4o", messages=[{"role": "user", "content": "hi"}]
    )


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.example.com/v2/inference")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(str(status), request=request, response=response)


def _wrapped_inference_error(status: int) -> litellm.APIConnectionError:
    """The shape the SAP provider raises for an inference HTTP error."""
    try:
        try:
            raise _status_error(status)
        except httpx.HTTPStatusError as inner:
            raise litellm.APIConnectionError(
                message='SapException - {"error":"unauthorized"}',
                llm_provider="sap",
                model="sap/gpt-4o",
            ) from inner
    except litellm.APIConnectionError as exc:
        return exc


# ---------------------------------------------------------------------------
# End to end through the real litellm.completion + SAP provider
# ---------------------------------------------------------------------------


class TestEndToEnd:
    def test_requests_share_one_token_mint(self, secret_dir, network):
        """LiteLLM builds a new SAP config per request; the token is reused."""
        endpoint, aicore = network

        for _ in range(5):
            _chat()

        assert endpoint.secrets == ["SECRET_A"]
        assert set(aicore.auth_headers) == {"Bearer SECRET_A-1"}

    def test_proactive_rotation_uses_new_secret_and_syncs_env(
        self, secret_dir, network
    ):
        endpoint, aicore = network
        _chat()

        (secret_dir / "clientsecret").write_text("SECRET_B")
        _bump_mtime(secret_dir)
        _chat()

        assert endpoint.secrets == ["SECRET_A", "SECRET_B"]
        assert aicore.auth_headers[-1] == "Bearer SECRET_B-2"
        assert os.environ["AICORE_CLIENT_SECRET"] == "SECRET_B"

    def test_rotation_without_mtime_change_is_picked_up_by_recheck(
        self, secret_dir, network
    ):
        endpoint, _aicore = network
        _chat()
        (secret_dir / "clientsecret").write_text("SECRET_B")

        _chat()  # inside the recheck window: cached credential still used
        assert endpoint.secrets == ["SECRET_A"]

        with patch.object(_rotation, "_RECHECK_INTERVAL_SECONDS", 0.0):
            _chat()

        assert endpoint.secrets == ["SECRET_A", "SECRET_B"]

    def test_inference_401_with_cached_token_heals_via_sdk_completion(
        self, secret_dir, network
    ):
        """AI Core rejects a cached bearer token: drop it and retry once."""
        endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.add("Bearer SECRET_A-1")

        result = sdk_completion(
            model="sap/gpt-4o", messages=[{"role": "user", "content": "hi"}]
        )

        assert result.choices[0].message.content == "hi"
        assert aicore.auth_headers[-2:] == ["Bearer SECRET_A-1", "Bearer SECRET_A-2"]
        assert endpoint.secrets == ["SECRET_A", "SECRET_A"]

    def test_inference_401_heals_via_async_sdk_completion(self, secret_dir, network):
        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.add("Bearer SECRET_A-1")

        async def _run() -> Any:
            return await sdk_acompletion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "hi"}]
            )

        async def _async_post(_handler: Any, url: str, *a: Any, **k: Any) -> Any:
            return aicore.post(None, url, *a, **k)

        with patch.object(_hh.AsyncHTTPHandler, "post", _async_post):
            result = asyncio.run(_run())

        assert result.choices[0].message.content == "hi"
        assert aicore.auth_headers[-1] == "Bearer SECRET_A-2"

    def test_inference_401_heals_via_global_patch(self, secret_dir, network):
        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.add("Bearer SECRET_A-1")

        patch_litellm_for_credential_rotation()
        result = _chat()

        assert result.choices[0].message.content == "hi"
        assert aicore.auth_headers[-1] == "Bearer SECRET_A-2"

    def test_persistent_401_is_retried_once_then_raised(self, secret_dir, network):
        """A credential AI Core keeps rejecting is not retried in a loop."""
        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.update({"Bearer SECRET_A-1", "Bearer SECRET_A-2"})
        before = len(aicore.auth_headers)

        with pytest.raises(litellm.APIConnectionError):
            sdk_completion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "hi"}]
            )

        assert len(aicore.auth_headers) - before == 2

    def test_held_config_heals_after_invalidation(self, secret_dir, network):
        """A config held by an agent (LangChain / pydantic-ai) also re-mints."""
        from litellm.llms.sap.chat.transformation import GenAIHubOrchestrationConfig

        endpoint, _aicore = network
        cfg = GenAIHubOrchestrationConfig()
        cfg.run_env_setup()
        assert cfg.token_creator is not None
        assert cfg.token_creator() == "Bearer SECRET_A-1"

        _rotation.invalidate_cached_tokens()

        assert cfg.token_creator() == "Bearer SECRET_A-2"
        assert endpoint.secrets == ["SECRET_A", "SECRET_A"]

    def test_embedding_config_built_after_configure_is_rotating(
        self, secret_dir, network
    ):
        from litellm.llms.sap.embed.transformation import GenAIHubEmbeddingConfig

        cfg = GenAIHubEmbeddingConfig()
        assert isinstance(cfg.token_creator, _rotation._RotatingTokenCreator)


# ---------------------------------------------------------------------------
# _is_auth_rejection
# ---------------------------------------------------------------------------


class TestIsAuthRejection:
    def test_matches_nested_http_401(self):
        assert _rotation._is_auth_rejection(_wrapped_inference_error(401)) is True

    def test_matches_status_code_attribute(self):
        class _StatusError(RuntimeError):
            status_code = 401

        exc = _StatusError("unauthorized")
        assert _rotation._is_auth_rejection(exc) is True

    def test_matches_invalid_client_message(self):
        assert _rotation._is_auth_rejection(RuntimeError("invalid_client")) is True

    @pytest.mark.parametrize("status", [403, 429, 500, 503])
    def test_ignores_other_http_statuses(self, status):
        assert _rotation._is_auth_rejection(_wrapped_inference_error(status)) is False

    def test_ignores_plain_connection_error(self):
        assert _rotation._is_auth_rejection(RuntimeError("connection reset")) is False

    def test_bounded_on_self_referential_chain(self):
        exc = RuntimeError("loop")
        exc.__cause__ = exc
        assert _rotation._is_auth_rejection(exc) is False


# ---------------------------------------------------------------------------
# Backstops: 401 → invalidate + retry once; other errors untouched
# ---------------------------------------------------------------------------


class TestBackstopsInvalidate:
    def test_completion_401_invalidates_and_retries(self):
        calls: list[int] = []

        def _fake(*args: Any, **kwargs: Any) -> str:
            calls.append(1)
            if len(calls) == 1:
                raise _wrapped_inference_error(401)
            return "ok"

        with (
            patch(
                "sap_cloud_sdk.aicore.completion.litellm.completion", side_effect=_fake
            ),
            patch("sap_cloud_sdk.aicore.set_aicore_config"),
        ):
            before = _rotation._current_invalidation_generation()
            assert sdk_completion(model="sap/x", messages=[]) == "ok"

        assert len(calls) == 2
        assert _rotation._current_invalidation_generation() == before + 1

    def test_completion_403_is_not_retried(self):
        with (
            patch(
                "sap_cloud_sdk.aicore.completion.litellm.completion",
                side_effect=_wrapped_inference_error(403),
            ) as mock_completion,
            patch("sap_cloud_sdk.aicore.set_aicore_config") as mock_reload,
            pytest.raises(litellm.APIConnectionError),
        ):
            sdk_completion(model="sap/x", messages=[])

        assert mock_completion.call_count == 1
        mock_reload.assert_not_called()

    def test_init_reload_reactive_invalidates_tokens(self):
        from sap_cloud_sdk.aicore import _reload_reactive

        before = _rotation._current_invalidation_generation()
        with patch("sap_cloud_sdk.aicore.set_aicore_config"):
            _reload_reactive()

        assert _rotation._current_invalidation_generation() == before + 1

    def test_global_patch_403_propagates_without_reload(self, secret_dir):
        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        with (
            patch.object(
                litellm, "completion", side_effect=_wrapped_inference_error(403)
            ),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            with pytest.raises(litellm.APIConnectionError):
                litellm.completion(model="sap/x", messages=[])

        reload_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Shared delegate cache
# ---------------------------------------------------------------------------


class TestDelegateCache:
    def test_same_key_returns_same_delegate_and_builds_once(self):
        builds: list[int] = []
        key: _rotation._DelegateKey = (("id", "s", "u"), None, 30.0, 60)

        def _build() -> _rotation.TokenCreator:
            builds.append(1)
            return lambda: "Bearer t"

        first = _rotation._cached_delegate(key, _build)
        second = _rotation._cached_delegate(key, _build)

        assert first is second
        assert builds == [1]

    def test_new_generation_evicts_old_generation(self):
        old: _rotation._DelegateKey = (("id", "OLD", "u"), None, 30.0, 60)
        new: _rotation._DelegateKey = (("id", "NEW", "u"), None, 30.0, 60)
        _rotation._cached_delegate(old, lambda: lambda: "old")
        _rotation._cached_delegate(new, lambda: lambda: "new")

        assert old not in _rotation._delegate_cache
        assert new in _rotation._delegate_cache

    def test_different_factory_options_are_kept_apart(self):
        a: _rotation._DelegateKey = (("id", "s", "u"), None, 30.0, 60)
        b: _rotation._DelegateKey = (("id", "s", "u"), None, 10.0, 60)
        first = _rotation._cached_delegate(a, lambda: lambda: "a")
        second = _rotation._cached_delegate(b, lambda: lambda: "b")

        assert first is not second
        assert first() == "a" and second() == "b"

    def test_invalidate_clears_cache_and_bumps_generation(self):
        key: _rotation._DelegateKey = (("id", "s", "u"), None, 30.0, 60)
        _rotation._cached_delegate(key, lambda: lambda: "t")
        before = _rotation._current_invalidation_generation()

        _rotation.invalidate_cached_tokens()

        assert _rotation._delegate_cache == {}
        assert _rotation._current_invalidation_generation() == before + 1

    def test_concurrent_build_race_keeps_first_stored_delegate(self):
        """If another thread stored a delegate while we built, reuse theirs."""
        key: _rotation._DelegateKey = (("id", "s", "u"), None, 30.0, 60)

        def winner() -> str:
            return "winner"

        def _build() -> _rotation.TokenCreator:
            _rotation._delegate_cache[key] = winner
            return lambda: "loser"

        assert _rotation._cached_delegate(key, _build) is winner


# ---------------------------------------------------------------------------
# _RotatingTokenCreator: invalidation and periodic recheck
# ---------------------------------------------------------------------------


class TestRotatingCreatorRefresh:
    @staticmethod
    def _creator(build=None, delegate=None) -> _rotation._RotatingTokenCreator:
        return _rotation._RotatingTokenCreator(
            "aicore-instance",
            build or (lambda creds: lambda: "Bearer rebuilt"),
            {"client_id": "id", "client_secret": "S"},
            delegate or (lambda: "Bearer original"),
        )

    def test_invalidation_forces_rebuild_with_same_credential(self):
        same = {"client_id": "id", "client_secret": "S"}
        creator = self._creator()
        with patch.object(_rotation, "_read_managed_snapshot", return_value=same):
            assert creator() == "Bearer original"
            _rotation.invalidate_cached_tokens()
            assert creator() == "Bearer rebuilt"

    def test_invalidation_with_unmanaged_snapshot_keeps_delegate(self):
        creator = self._creator()
        _rotation.invalidate_cached_tokens()
        with patch.object(_rotation, "_read_managed_snapshot", return_value=None):
            assert creator() == "Bearer original"

    def test_recheck_interval_rereads_without_mtime_change(self):
        rotated = {"client_id": "id", "client_secret": "S2"}
        creator = self._creator()
        _rotation._env_generation = ("id", "S", "")
        with (
            patch.object(_rotation, "_secret_dir_mtime", return_value=0.0),
            patch.object(_rotation, "_read_managed_snapshot", return_value=rotated),
            patch.object(_rotation, "_sync_environ") as sync_mock,
        ):
            creator._mtime = 0.0
            assert creator() == "Bearer original"  # within interval: no re-read
            with patch.object(_rotation, "_RECHECK_INTERVAL_SECONDS", 0.0):
                assert creator() == "Bearer rebuilt"

        sync_mock.assert_called_once_with("aicore-instance")

    def test_recheck_with_unchanged_credential_does_not_rebuild(self):
        builds: list[dict] = []
        same = {"client_id": "id", "client_secret": "S"}

        def _build(creds: dict) -> _rotation.TokenCreator:
            builds.append(creds)
            return lambda: "Bearer rebuilt"

        creator = self._creator(build=_build)
        with (
            patch.object(_rotation, "_read_managed_snapshot", return_value=same),
            patch.object(_rotation, "_RECHECK_INTERVAL_SECONDS", 0.0),
        ):
            assert creator() == "Bearer original"

        assert builds == []


# ---------------------------------------------------------------------------
# Environment sync
# ---------------------------------------------------------------------------


class TestEnvironmentSync:
    def test_note_generation_syncs_once_per_new_generation(self):
        _rotation._env_generation = ("id", "A", "u")
        with patch.object(_rotation, "_sync_environ") as sync_mock:
            _rotation._note_generation("inst", ("id", "B", "u"))
            _rotation._note_generation("inst", ("id", "B", "u"))

        sync_mock.assert_called_once_with("inst")

    def test_note_generation_first_seen_does_not_sync(self):
        _rotation._env_generation = None
        with patch.object(_rotation, "_sync_environ") as sync_mock:
            _rotation._note_generation("inst", ("id", "A", "u"))

        sync_mock.assert_not_called()
        assert _rotation._env_generation == ("id", "A", "u")

    def test_note_generation_ignores_none(self):
        _rotation._env_generation = ("id", "A", "u")
        with patch.object(_rotation, "_sync_environ") as sync_mock:
            _rotation._note_generation("inst", None)

        sync_mock.assert_not_called()
        assert _rotation._env_generation == ("id", "A", "u")

    def test_sync_environ_failure_logs_type_only(self, caplog):
        with (
            patch(
                "sap_cloud_sdk.aicore._configure_direct_mode",
                side_effect=RuntimeError("leak SECRET_A"),
            ),
            caplog.at_level("WARNING"),
        ):
            _rotation._sync_environ("aicore-instance")

        assert "RuntimeError" in caplog.text
        assert "SECRET_A" not in caplog.text

    def test_seed_env_generation_tolerates_read_failure(self):
        with patch.object(
            _rotation, "_read_managed_snapshot", side_effect=ValueError("bad")
        ):
            _rotation._seed_env_generation("aicore-instance")

        assert _rotation._env_generation is None


# ---------------------------------------------------------------------------
# Factory snapshot cache and auth_url normalisation
# ---------------------------------------------------------------------------


class TestSecretNotHeldInKeys:
    def test_auth_key_holds_digest_not_raw_secret(self):
        key = _rotation._auth_key({"client_id": "id", "client_secret": "SECRET_A"})
        assert key is not None
        assert "SECRET_A" not in repr(key)
        assert key[1] == _rotation._secret_digest("SECRET_A")

    def test_delegate_cache_repr_has_no_raw_secret(self, secret_dir, network):
        _chat()
        assert _rotation._delegate_cache
        assert "SECRET_A" not in repr(_rotation._delegate_cache)
        assert "SECRET_A" not in repr(_rotation._env_generation)

    def test_different_secrets_have_different_keys(self):
        a = _rotation._auth_key({"client_id": "id", "client_secret": "A"})
        b = _rotation._auth_key({"client_id": "id", "client_secret": "B"})
        assert a != b


class TestFactorySnapshot:
    def test_cached_within_interval(self, secret_dir):
        with patch.object(
            _rotation, "_read_managed_snapshot", wraps=_rotation._read_managed_snapshot
        ) as read_mock:
            first = _rotation._factory_snapshot("aicore-instance")
            second = _rotation._factory_snapshot("aicore-instance")

        assert first == second
        assert read_mock.call_count == 1

    def test_returned_snapshot_is_a_copy(self, secret_dir):
        first = _rotation._factory_snapshot("aicore-instance")
        assert first is not None
        first["client_secret"] = "tampered"

        second = _rotation._factory_snapshot("aicore-instance")
        assert second is not None
        assert second["client_secret"] == "SECRET_A"

    def test_mtime_change_rereads(self, secret_dir):
        _rotation._factory_snapshot("aicore-instance")
        (secret_dir / "clientsecret").write_text("SECRET_B")
        _bump_mtime(secret_dir)

        snapshot = _rotation._factory_snapshot("aicore-instance")
        assert snapshot is not None
        assert snapshot["client_secret"] == "SECRET_B"

    def test_unmanaged_result_is_cached_as_none(self, secret_dir):
        with patch.object(
            _rotation, "_read_managed_snapshot", return_value=None
        ) as read_mock:
            assert _rotation._factory_snapshot("aicore-instance") is None
            assert _rotation._factory_snapshot("aicore-instance") is None

        assert read_mock.call_count == 1

    @pytest.mark.parametrize(
        ("env_name", "value"),
        [
            ("AICORE_TRANSPARENT_TLS", "true"),
            ("AICORE_PROXY_URL", "https://proxy"),
            ("AICORE_DESTINATION_NAME", "dest"),
        ],
    )
    def test_mode_switch_bypasses_cache(self, secret_dir, monkeypatch, env_name, value):
        assert _rotation._factory_snapshot("aicore-instance") is not None
        monkeypatch.setenv(env_name, value)

        assert _rotation._factory_snapshot("aicore-instance") is None

    def test_invalidate_drops_factory_snapshot(self, secret_dir):
        _rotation._factory_snapshot("aicore-instance")
        _rotation.invalidate_cached_tokens()

        assert _rotation._snapshot_cache is None

    def test_auth_url_is_normalised(self, secret_dir):
        snapshot = _rotation._read_managed_snapshot("aicore-instance")
        assert snapshot is not None
        assert snapshot["auth_url"] == "https://auth.example.com/oauth/token"

    def test_auth_url_already_normalised_is_kept(self, secret_dir):
        (secret_dir / "url").write_text("https://auth.example.com/oauth/token")
        snapshot = _rotation._read_managed_snapshot("aicore-instance")
        assert snapshot is not None
        assert snapshot["auth_url"] == "https://auth.example.com/oauth/token"

    def test_file_and_env_reads_have_same_generation_key(self, secret_dir):
        """After set_aicore_config wrote the env, a file and an env read match."""
        from_file = _rotation._auth_key(
            _rotation._read_managed_snapshot("aicore-instance")
        )
        for name in ("clientid", "clientsecret", "url"):
            (secret_dir / name).unlink()
        from_env = _rotation._auth_key(
            _rotation._read_managed_snapshot("aicore-instance")
        )

        assert from_file == from_env


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


class TestConcurrency:
    def test_parallel_requests_during_rotation_never_use_a_mixed_state(
        self, secret_dir, network
    ):
        """Many threads calling the provider while the secret rotates: every
        request succeeds and only the two real generations are ever minted."""
        import threading

        endpoint, aicore = network
        errors: list[BaseException] = []
        start = threading.Barrier(9)

        def _worker() -> None:
            start.wait()
            try:
                for _ in range(10):
                    _chat()
            except BaseException as exc:  # noqa: BLE001 - collected for assert
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        start.wait()
        (secret_dir / "clientsecret").write_text("SECRET_B")
        _bump_mtime(secret_dir)
        for t in threads:
            t.join(timeout=30)

        _chat()
        assert errors == []
        assert set(endpoint.secrets) <= {"SECRET_A", "SECRET_B"}
        assert "SECRET_B" in endpoint.secrets
        # A request already in flight when the secret rotated may still mint
        # once with the old secret, so check the request made after rotation.
        last = aicore.auth_headers[-1]
        assert last is not None and last.startswith("Bearer SECRET_B")
        # Shared cache: a handful of mints, not one per request (81 requests).
        assert len(endpoint.secrets) <= 10


# ---------------------------------------------------------------------------
# Token refresh buffer vs a 1-hour AI Core token
# ---------------------------------------------------------------------------


def _held_config() -> Any:
    from litellm.llms.sap.chat.transformation import GenAIHubOrchestrationConfig

    cfg = GenAIHubOrchestrationConfig()
    cfg.run_env_setup()
    return cfg


class TestExpiryBuffer:
    def test_one_hour_token_is_reused_across_requests(self, secret_dir):
        """LiteLLM's 60-minute default buffer re-mints a 3599 s token on every
        request. The SDK's managed buffer keeps one token for all of them."""
        endpoint = TokenEndpoint(expires_in=3599)
        with endpoint.patch():
            for _ in range(5):
                _held_config().token_creator()

        assert len(endpoint.secrets) == 1

    def test_token_inside_buffer_is_refreshed(self, secret_dir):
        """A token that expires inside the buffer is replaced on the next call."""
        endpoint = TokenEndpoint(expires_in=60)
        with endpoint.patch():
            cfg = _held_config()
            cfg.token_creator()
            cfg.token_creator()

        assert len(endpoint.secrets) == 2

    def test_env_override_is_used(self, secret_dir, monkeypatch):
        monkeypatch.setenv("AICORE_TOKEN_EXPIRY_BUFFER_MINUTES", "60")
        endpoint = TokenEndpoint(expires_in=3599)
        with endpoint.patch():
            cfg = _held_config()
            cfg.token_creator()
            cfg.token_creator()

        assert len(endpoint.secrets) == 2

    def test_explicit_caller_buffer_wins(self, secret_dir):
        import litellm.llms.sap.credentials as cred

        endpoint = TokenEndpoint(expires_in=3599)
        with endpoint.patch():
            get_token, _base, _rg = cred.get_token_creator(expiry_buffer_minutes=60)
            get_token()
            get_token()

        assert len(endpoint.secrets) == 2

    @pytest.mark.parametrize("raw", ["abc", "-1", "1.5"])
    def test_invalid_env_value_falls_back_to_default(self, monkeypatch, raw, caplog):
        monkeypatch.setenv("AICORE_TOKEN_EXPIRY_BUFFER_MINUTES", raw)
        with caplog.at_level("WARNING"):
            value = _rotation._managed_expiry_buffer_minutes()

        assert value == _rotation._DEFAULT_EXPIRY_BUFFER_MINUTES
        assert "AICORE_TOKEN_EXPIRY_BUFFER_MINUTES" in caplog.text

    def test_zero_is_accepted(self, monkeypatch):
        monkeypatch.setenv("AICORE_TOKEN_EXPIRY_BUFFER_MINUTES", "0")
        assert _rotation._managed_expiry_buffer_minutes() == 0

    def test_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("AICORE_TOKEN_EXPIRY_BUFFER_MINUTES", raising=False)
        assert _rotation._managed_expiry_buffer_minutes() == 5

    def test_unmanaged_call_keeps_provider_default_buffer(self):
        """Explicit credentials go to the provider without an injected buffer."""
        received: dict = {}

        def _original(service_key=None, profile=None, **kwargs):
            received.update(kwargs)
            return (lambda: "Bearer t", "base", "rg")

        _rotation._make_wrapper(_original)(service_key={"clientid": "x"})

        assert "expiry_buffer_minutes" not in received

    def test_unmanaged_call_forwards_explicit_buffer(self):
        received: dict = {}

        def _original(service_key=None, profile=None, **kwargs):
            received.update(kwargs)
            return (lambda: "Bearer t", "base", "rg")

        _rotation._make_wrapper(_original)(
            service_key={"clientid": "x"}, expiry_buffer_minutes=7
        )

        assert received["expiry_buffer_minutes"] == 7


# ---------------------------------------------------------------------------
# Review fixes: retry keeps filter-error translation
# ---------------------------------------------------------------------------


class TestRetryKeepsFilterTranslation:
    """A 401 followed by an input-filter rejection on the retry must surface
    as ContentFilteredError, exactly like the same rejection without a 401."""

    def test_filter_rejection_without_401_is_translated(self, secret_dir, network):
        from sap_cloud_sdk.aicore import ContentFilteredError

        _endpoint, aicore = network
        aicore.input_filter_blocks = True

        with pytest.raises(ContentFilteredError) as ei:
            sdk_completion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "x"}]
            )
        assert ei.value.direction == "input"

    def test_401_then_filter_rejection_is_translated_sync(self, secret_dir, network):
        from sap_cloud_sdk.aicore import ContentFilteredError

        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.add("Bearer SECRET_A-1")
        aicore.input_filter_blocks = True

        with pytest.raises(ContentFilteredError) as ei:
            sdk_completion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "x"}]
            )

        assert ei.value.direction == "input"
        assert ei.value.request_id == "req-input-filter"
        # First attempt with the rejected token, then exactly one retry.
        assert aicore.auth_headers[-2:] == ["Bearer SECRET_A-1", "Bearer SECRET_A-2"]

    def test_401_then_filter_rejection_is_translated_async(self, secret_dir, network):
        from sap_cloud_sdk.aicore import ContentFilteredError

        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.add("Bearer SECRET_A-1")
        aicore.input_filter_blocks = True

        async def _async_post(_handler: Any, url: str, *a: Any, **k: Any) -> Any:
            return aicore.post(None, url, *a, **k)

        async def _run() -> Any:
            return await sdk_acompletion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "x"}]
            )

        with (
            patch.object(_hh.AsyncHTTPHandler, "post", _async_post),
            pytest.raises(ContentFilteredError) as ei,
        ):
            asyncio.run(_run())

        assert ei.value.direction == "input"
        assert aicore.auth_headers[-1] == "Bearer SECRET_A-2"

    def test_second_auth_rejection_is_not_retried_again(self, secret_dir, network):
        _endpoint, aicore = network
        _chat()
        aicore.rejected_tokens.update({"Bearer SECRET_A-1", "Bearer SECRET_A-2"})
        before = len(aicore.auth_headers)

        with pytest.raises(litellm.APIConnectionError):
            sdk_completion(
                model="sap/gpt-4o", messages=[{"role": "user", "content": "x"}]
            )

        assert len(aicore.auth_headers) - before == 2

    def test_authentication_error_then_filter_rejection_is_translated(self):
        from sap_cloud_sdk.aicore import ContentFilteredError

        filter_exc = litellm.APIConnectionError(
            message="SapException - " + json.dumps(_INPUT_FILTER_BODY),
            llm_provider="sap",
            model="sap/x",
        )
        auth_exc = litellm.AuthenticationError(
            message="unauthorized", llm_provider="sap", model="sap/x"
        )
        with (
            patch(
                "sap_cloud_sdk.aicore.completion.litellm.completion",
                side_effect=[auth_exc, filter_exc],
            ) as mock_completion,
            patch("sap_cloud_sdk.aicore.set_aicore_config"),
            pytest.raises(ContentFilteredError) as ei,
        ):
            sdk_completion(model="sap/x", messages=[])

        assert ei.value.__cause__ is filter_exc
        assert mock_completion.call_count == 2

    def test_unrelated_error_on_retry_propagates_unchanged(self):
        boom = litellm.APIConnectionError(
            message="connection reset by peer", llm_provider="sap", model="sap/x"
        )
        with (
            patch(
                "sap_cloud_sdk.aicore.completion.litellm.completion",
                side_effect=[_wrapped_inference_error(401), boom],
            ),
            patch("sap_cloud_sdk.aicore.set_aicore_config"),
            pytest.raises(litellm.APIConnectionError) as ei,
        ):
            sdk_completion(model="sap/x", messages=[])

        assert ei.value is boom


# ---------------------------------------------------------------------------
# Review fixes: invalidation race between delegate lookup and construction
# ---------------------------------------------------------------------------


class TestInvalidationRace:
    def test_invalidation_between_lookup_and_construction_is_not_missed(
        self, secret_dir, network
    ):
        """Interleave an invalidation after the delegate lookup and before the
        creator is constructed. The creator must still refresh its token."""
        endpoint, _aicore = network
        cfg = _held_config()
        assert cfg.token_creator() == "Bearer SECRET_A-1"

        original_ctor = _rotation._RotatingTokenCreator.__init__

        def _racing_init(self: Any, *args: Any, **kwargs: Any) -> None:
            # Runs after _cached_delegate_with_generation returned the
            # (soon stale) delegate and its generation.
            _rotation.invalidate_cached_tokens()
            original_ctor(self, *args, **kwargs)

        with patch.object(_rotation._RotatingTokenCreator, "__init__", _racing_init):
            raced = _held_config()

        assert raced.token_creator() == "Bearer SECRET_A-2"
        assert endpoint.secrets == ["SECRET_A", "SECRET_A"]

    def test_invalidation_while_building_does_not_cache_stale_delegate(self):
        key: _rotation._DelegateKey = (("id", "d", "u"), None, 30.0, 5)

        def _build() -> _rotation.TokenCreator:
            _rotation.invalidate_cached_tokens()
            return lambda: "Bearer built-before-invalidation"

        delegate, generation = _rotation._cached_delegate_with_generation(key, _build)

        assert delegate() == "Bearer built-before-invalidation"
        assert key not in _rotation._delegate_cache
        # The returned generation predates the invalidation, so a creator
        # built from it refreshes on its first call.
        assert generation < _rotation._current_invalidation_generation()

    def test_generation_is_read_with_the_cached_delegate(self):
        key: _rotation._DelegateKey = (("id", "d", "u"), None, 30.0, 5)
        _rotation._cached_delegate(key, lambda: lambda: "Bearer t")

        _delegate, generation = _rotation._cached_delegate_with_generation(
            key, lambda: lambda: "unused"
        )

        assert generation == _rotation._current_invalidation_generation()

    def test_explicit_initial_generation_triggers_refresh(self):
        same = {"client_id": "id", "client_secret": "S"}
        stale_generation = _rotation._current_invalidation_generation()
        _rotation.invalidate_cached_tokens()
        creator = _rotation._RotatingTokenCreator(
            "aicore-instance",
            lambda creds: lambda: "Bearer refreshed",
            same,
            lambda: "Bearer stale",
            initial_generation=stale_generation,
        )
        with patch.object(_rotation, "_read_managed_snapshot", return_value=same):
            assert creator() == "Bearer refreshed"


# ---------------------------------------------------------------------------
# Review fixes: explicit resource_group override is preserved
# ---------------------------------------------------------------------------


class TestResourceGroupOverride:
    def test_override_is_returned_on_managed_path(self, secret_dir):
        import litellm.llms.sap.credentials as cred

        endpoint = TokenEndpoint()
        with endpoint.patch():
            get_token, _base, resource_group = cred.get_token_creator(
                resource_group="custom-group"
            )

        assert resource_group == "custom-group"
        # Still managed: rotation keeps working for this caller.
        assert isinstance(get_token, _rotation._RotatingTokenCreator)

    def test_matches_original_factory(self, secret_dir):
        import litellm.llms.sap.credentials as cred

        assert _rotation._original_factory is not None
        _t, _b, original_rg = _rotation._original_factory(resource_group="custom-group")
        _t, _b, hooked_rg = cred.get_token_creator(resource_group="custom-group")

        assert hooked_rg == original_rg == "custom-group"

    def test_override_survives_credential_rotation(self, secret_dir):
        """Rebuilds after a rotation keep passing the caller's resource group."""
        captured: list[Any] = []

        def _original(service_key=None, profile=None, **kwargs):
            captured.append(kwargs.get("resource_group"))
            return (lambda: f"Bearer {kwargs.get('client_secret')}", "base", "rg")

        wrapper = _rotation._make_wrapper(_original)
        get_token, _base, _rg = wrapper(resource_group="custom-group")
        assert get_token() == "Bearer SECRET_A"

        (secret_dir / "clientsecret").write_text("SECRET_B")
        _bump_mtime(secret_dir)

        assert get_token() == "Bearer SECRET_B"
        assert captured and all(rg == "custom-group" for rg in captured)

    def test_without_override_mounted_resource_group_is_used(self, secret_dir):
        import litellm.llms.sap.credentials as cred

        _t, _b, resource_group = cred.get_token_creator()
        assert resource_group == "default"
