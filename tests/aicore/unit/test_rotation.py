"""Unit tests for automatic AI Core credential rotation (``_rotation``).

These exercise the REAL LiteLLM SAP provider (``litellm.llms.sap``) — only the
network token mint (``_request_token``) is stubbed, so the token creator, the
``GenAIHubOrchestrationConfig`` and the factory resolution are the library's own
code. This is what proves a *held* config instance self-heals on rotation.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from sap_cloud_sdk.aicore import _rotation, set_aicore_config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_secret_files(
    base: Path, secret: str, instance: str = "aicore-instance"
) -> Path:
    secret_dir = base / "aicore" / instance
    secret_dir.mkdir(parents=True, exist_ok=True)
    (secret_dir / "clientid").write_text("client-id-1")
    (secret_dir / "clientsecret").write_text(secret)
    (secret_dir / "url").write_text("https://auth.example.com")
    (secret_dir / "serviceurls").write_text('{"AI_API_URL": "https://api.example.com"}')
    (secret_dir / "resourcegroup").write_text("default")
    return secret_dir


def _bump_mtime(secret_dir: Path) -> None:
    """Advance the secret directory mtime like a kubelet projected-volume swap."""
    import os

    st = secret_dir.stat()
    os.utime(secret_dir, (st.st_atime + 10, st.st_mtime + 10))


class _FakeTokenEndpoint:
    """Stub for ``credentials._request_token`` that echoes the secret it is given
    and can be told to reject a specific (stale) secret with ``invalid_client``.
    """

    def __init__(self, reject_secret: str | None = None) -> None:
        self.reject_secret = reject_secret
        self.calls: list[str | None] = []

    def __call__(self, *args, **kwargs):
        from datetime import datetime, timedelta, timezone

        client_secret = kwargs.get("client_secret")
        if client_secret is None and len(args) >= 4:
            client_secret = args[3]
        self.calls.append(client_secret)
        if self.reject_secret is not None and client_secret == self.reject_secret:
            # Mirrors the real wrapping in credentials._request_token.
            raise RuntimeError(
                'Token request failed: {"error":"invalid_client",'
                '"error_description":"Bad credentials"}'
            )
        expiry = datetime.now(timezone.utc) + timedelta(hours=12)
        return f"Bearer tok-{client_secret}", expiry


@pytest.fixture
def configured(tmp_path, monkeypatch):
    """Configure the SDK in direct mode against a tmp mounted secret."""
    monkeypatch.setenv("SERVICE_BINDING_ROOT", str(tmp_path))
    for var in (
        "AICORE_CLIENT_ID",
        "AICORE_CLIENT_SECRET",
        "AICORE_AUTH_URL",
        "AICORE_BASE_URL",
        "AICORE_RESOURCE_GROUP",
        "AICORE_SERVICE_KEY",
        "AICORE_PROXY_URL",
        "AICORE_DESTINATION_NAME",
    ):
        monkeypatch.delenv(var, raising=False)
    secret_dir = _write_secret_files(tmp_path, secret="SECRET_A")
    with patch("sap_cloud_sdk.aicore.set_filtering"):
        set_aicore_config()
    return secret_dir


def _build_sap_config():
    """Build the real LiteLLM SAP chat config and prime its token creator."""
    from litellm.llms.sap.chat.transformation import GenAIHubOrchestrationConfig

    cfg = GenAIHubOrchestrationConfig()
    cfg.run_env_setup()
    return cfg


# ---------------------------------------------------------------------------
# _is_auth_failure
# ---------------------------------------------------------------------------


class TestIsAuthFailure:
    def test_detects_invalid_client_direct(self):
        assert _rotation._is_auth_failure(RuntimeError("...invalid_client...")) is True

    def test_detects_bad_credentials_case_insensitive(self):
        assert _rotation._is_auth_failure(Exception("BAD CREDENTIALS")) is True

    def test_detects_in_nested_cause_chain(self):
        root = RuntimeError('{"error":"invalid_client"}')
        try:
            try:
                raise root
            except RuntimeError as inner:
                raise ValueError("wrapper") from inner
        except ValueError as exc:
            assert _rotation._is_auth_failure(exc) is True

    def test_ignores_unrelated_error(self):
        assert _rotation._is_auth_failure(RuntimeError("connection reset")) is False

    def test_tolerates_self_referential_chain(self):
        exc = RuntimeError("timeout")
        exc.__cause__ = exc  # must not loop forever
        assert _rotation._is_auth_failure(exc) is False


# ---------------------------------------------------------------------------
# Installation / idempotency
# ---------------------------------------------------------------------------


class TestInstall:
    def test_set_aicore_config_installs_hook(self, configured):
        import litellm.llms.sap.chat.transformation as chat
        import litellm.llms.sap.credentials as cred
        import litellm.llms.sap.embed.transformation as embed

        assert _rotation._installed is True
        # All three import-by-value aliases point at the same wrapper.
        assert cred.get_token_creator is chat.get_token_creator
        assert cred.get_token_creator is embed.get_token_creator
        assert getattr(cred.get_token_creator, "__wrapped__", None) is not None

    def test_idempotent_double_configure(self, configured, tmp_path):
        import litellm.llms.sap.credentials as cred

        first_wrapper = cred.get_token_creator
        original = _rotation._original_factory
        with patch("sap_cloud_sdk.aicore.set_filtering"):
            set_aicore_config()
        # Same wrapper, original not re-wrapped (no wrapper-of-wrapper).
        assert cred.get_token_creator is first_wrapper
        assert _rotation._original_factory is original

    def test_configured_instance_name_recorded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SERVICE_BINDING_ROOT", str(tmp_path))
        _write_secret_files(tmp_path, secret="S", instance="custom-xyz")
        with patch("sap_cloud_sdk.aicore.set_filtering"):
            set_aicore_config(instance_name="custom-xyz")
        assert _rotation.get_configured_instance_name() == "custom-xyz"


# ---------------------------------------------------------------------------
# Core behaviour: a held config instance self-heals on rotation
# ---------------------------------------------------------------------------


class TestHeldInstanceSelfHeals:
    def test_proactive_mtime_rotation(self, configured):
        """A config built BEFORE rotation mints with the new secret after the
        mounted file + mtime change — no rebuild, no restart."""
        secret_dir = configured
        fake = _FakeTokenEndpoint()
        with patch("litellm.llms.sap.credentials._request_token", fake):
            cfg = _build_sap_config()
            assert isinstance(cfg.token_creator, _rotation._RotatingTokenCreator)
            assert cfg.token_creator() == "Bearer tok-SECRET_A"

            # Rotate the mounted secret like BTP + kubelet.
            (secret_dir / "clientsecret").write_text("SECRET_B")
            _bump_mtime(secret_dir)

            # SAME held instance now mints with the rotated secret.
            assert cfg.token_creator() == "Bearer tok-SECRET_B"

    def test_reactive_retry_on_invalid_client(self, configured):
        """If the cached token creator mints a stale secret and is rejected with
        invalid_client, it re-reads and retries exactly once with the new one."""
        secret_dir = configured
        # Endpoint rejects the OLD secret, accepts anything else.
        fake = _FakeTokenEndpoint(reject_secret="SECRET_A")
        with patch("litellm.llms.sap.credentials._request_token", fake):
            cfg = _build_sap_config()

            # Rotate file content WITHOUT bumping mtime, so the cheap path keeps
            # the stale delegate and the retry path must do the healing.
            (secret_dir / "clientsecret").write_text("SECRET_B")

            assert cfg.token_creator() == "Bearer tok-SECRET_B"
            # OLD rejected once, then NEW accepted.
            assert fake.calls == ["SECRET_A", "SECRET_B"]

    def test_reactive_second_failure_propagates(self, configured):
        """A genuinely invalid credential (no generation change) is not retried
        forever — the failure propagates."""
        secret_dir = configured
        fake = _FakeTokenEndpoint(reject_secret="SECRET_A")
        with patch("litellm.llms.sap.credentials._request_token", fake):
            cfg = _build_sap_config()
            # Do NOT rotate: the re-read sees the same (bad) secret → propagate.
            with pytest.raises(Exception):
                cfg.token_creator()


# ---------------------------------------------------------------------------
# Ownership: do not hijack explicitly-credentialed calls
# ---------------------------------------------------------------------------


class TestOwnership:
    def test_explicit_service_key_not_wrapped(self, configured):
        import litellm.llms.sap.credentials as cred

        fake = _FakeTokenEndpoint()
        with patch("litellm.llms.sap.credentials._request_token", fake):
            get_token, _base, _rg = cred.get_token_creator(
                service_key={
                    "clientid": "x",
                    "clientsecret": "y",
                    "url": "https://auth.example.com",
                    "serviceurls": {"AI_API_URL": "https://api.example.com"},
                }
            )
        assert not isinstance(get_token, _rotation._RotatingTokenCreator)

    def test_explicit_credential_override_not_wrapped(self, configured):
        import litellm.llms.sap.credentials as cred

        fake = _FakeTokenEndpoint()
        with patch("litellm.llms.sap.credentials._request_token", fake):
            get_token, _base, _rg = cred.get_token_creator(
                client_id="x",
                client_secret="y",
                auth_url="https://auth.example.com",
                base_url="https://api.example.com",
            )
        assert not isinstance(get_token, _rotation._RotatingTokenCreator)

    def test_service_key_env_defers_to_original(self, configured, monkeypatch):
        import litellm.llms.sap.credentials as cred

        monkeypatch.setenv("AICORE_SERVICE_KEY", json.dumps({"clientid": "z"}))
        assert _rotation._is_managed_call(None, {}) is False
        # And a managed-looking call is left to the original factory.
        wrapped = getattr(cred.get_token_creator, "__wrapped__", None)
        assert wrapped is _rotation._original_factory


# ---------------------------------------------------------------------------
# No manageable secret (transparent TLS / cert) → original factory
# ---------------------------------------------------------------------------


def _isolated_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_BINDING_ROOT", str(tmp_path))
    for var in (
        "AICORE_CLIENT_ID",
        "AICORE_CLIENT_SECRET",
        "AICORE_SERVICE_KEY",
        "AICORE_PROXY_URL",
        "AICORE_DESTINATION_NAME",
        "AICORE_TRANSPARENT_TLS",
    ):
        monkeypatch.delenv(var, raising=False)


class TestNoManageableSecret:
    def test_transparent_tls_without_mounted_secret_returns_none(
        self, tmp_path, monkeypatch
    ):
        _isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AICORE_TRANSPARENT_TLS", "true")
        secret_dir = _write_secret_files(tmp_path, secret="unused")
        (secret_dir / "clientsecret").unlink()

        with patch("sap_cloud_sdk.aicore.set_filtering"):
            set_aicore_config()

        assert _rotation._read_managed_snapshot("aicore-instance") is None

    def test_transparent_tls_with_mounted_secret_returns_none(
        self, tmp_path, monkeypatch
    ):
        """A clientsecret file left on the mount must not override mTLS mode."""
        _isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AICORE_TRANSPARENT_TLS", "true")
        _write_secret_files(tmp_path, secret="MOUNTED_SECRET")

        assert _rotation._read_managed_snapshot("aicore-instance") is None

    def test_transparent_tls_with_mounted_secret_uses_original_factory(
        self, tmp_path, monkeypatch
    ):
        """The wrapper passes the call to the original factory untouched."""
        _isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AICORE_TRANSPARENT_TLS", "true")
        _write_secret_files(tmp_path, secret="MOUNTED_SECRET")
        received: dict = {}
        sentinel = (lambda: "Bearer original", "base", "rg")

        def _original(service_key=None, profile=None, **kwargs):
            received.update(kwargs)
            return sentinel

        result = _rotation._make_wrapper(_original)()

        assert result is sentinel
        assert "client_secret" not in received

    def test_empty_client_id_returns_none(self, tmp_path, monkeypatch):
        _isolated_env(tmp_path, monkeypatch)
        secret_dir = _write_secret_files(tmp_path, secret="S")
        (secret_dir / "clientid").write_text("   ")

        assert _rotation._read_managed_snapshot("aicore-instance") is None

    def test_whitespace_client_secret_returns_none(self, tmp_path, monkeypatch):
        _isolated_env(tmp_path, monkeypatch)
        secret_dir = _write_secret_files(tmp_path, secret="S")
        (secret_dir / "clientsecret").write_text("   ")

        assert _rotation._read_managed_snapshot("aicore-instance") is None

    @pytest.mark.parametrize(
        "env_name", ["AICORE_DESTINATION_NAME", "AICORE_PROXY_URL"]
    )
    def test_non_direct_mode_returns_none(self, tmp_path, monkeypatch, env_name):
        """A mounted binding must not replace destination or proxy credentials."""
        _isolated_env(tmp_path, monkeypatch)
        _write_secret_files(tmp_path, secret="MOUNTED_SECRET")
        monkeypatch.setenv(env_name, "configured")

        assert _rotation._read_managed_snapshot("aicore-instance") is None


class TestModeInstallation:
    def test_destination_mode_does_not_install_hook(self, tmp_path, monkeypatch):
        _isolated_env(tmp_path, monkeypatch)
        _write_secret_files(tmp_path, secret="MOUNTED_SECRET")
        monkeypatch.setenv("AICORE_DESTINATION_NAME", "aicore-dest")

        with (
            patch("sap_cloud_sdk.aicore._configure_destination_mode"),
            patch("sap_cloud_sdk.aicore.set_filtering"),
        ):
            set_aicore_config()

        assert _rotation._installed is False

    def test_direct_mode_installs_hook(self, tmp_path, monkeypatch):
        _isolated_env(tmp_path, monkeypatch)
        _write_secret_files(tmp_path, secret="SECRET_A")

        with patch("sap_cloud_sdk.aicore.set_filtering"):
            set_aicore_config()

        assert _rotation._installed is True


class TestBuildFailureLogging:
    def test_build_failure_logs_type_not_message(self, configured, caplog):
        """Provider error text is not logged, so it cannot leak credentials."""

        def _failing_then_ok(service_key=None, profile=None, **kwargs):
            if kwargs.get("client_secret"):
                raise RuntimeError("boom SECRET_A")
            return (lambda: "Bearer fallback", "base", "rg")

        wrapper = _rotation._make_wrapper(_failing_then_ok)
        with caplog.at_level("ERROR"):
            get_token, _base, _rg = wrapper()

        assert get_token() == "Bearer fallback"
        assert "RuntimeError" in caplog.text
        assert "SECRET_A" not in caplog.text


# ---------------------------------------------------------------------------
# Reactive backstop fix: APIConnectionError(invalid_client) now triggers reload
# ---------------------------------------------------------------------------


class TestReactivePatchCatchesApiConnectionError:
    def test_api_connection_error_invalid_client_reloads(self, configured):
        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        calls = {"n": 0}

        def _flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise litellm.APIConnectionError(
                    message='{"error":"invalid_client"}',
                    model="sap/x",
                    llm_provider="sap",
                )
            return "ok"

        with (
            patch.object(litellm, "completion", _flaky),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            result = litellm.completion(model="sap/x", messages=[])

        assert result == "ok"
        reload_mock.assert_called_once()

    def test_api_connection_error_unrelated_propagates(self, configured):
        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        def _boom(*args, **kwargs):
            raise litellm.APIConnectionError(
                message="connection reset by peer",
                model="sap/x",
                llm_provider="sap",
            )

        with (
            patch.object(litellm, "completion", _boom),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            with pytest.raises(litellm.APIConnectionError):
                litellm.completion(model="sap/x", messages=[])

        reload_mock.assert_not_called()


class TestReactivePatchAsync:
    def test_async_api_connection_error_invalid_client_reloads(self, configured):
        import asyncio

        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        calls = {"n": 0}

        async def _flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise litellm.APIConnectionError(
                    message='{"error":"invalid_client"}',
                    model="sap/x",
                    llm_provider="sap",
                )
            return "ok"

        with (
            patch.object(litellm, "acompletion", _flaky),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            result = asyncio.run(litellm.acompletion(model="sap/x", messages=[]))

        assert result == "ok"
        reload_mock.assert_called_once()


class TestRotationGaps:
    def test_proxy_mode_does_not_install_hook(self, tmp_path, monkeypatch):
        _isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AICORE_PROXY_URL", "https://proxy.example.com")

        with (
            patch("sap_cloud_sdk.aicore._configure_proxy_mode"),
            patch("sap_cloud_sdk.aicore.set_filtering"),
        ):
            set_aicore_config()

        assert _rotation._installed is False

    def test_init_reload_reactive_keeps_custom_instance_name(self):
        from sap_cloud_sdk.aicore import _reload_reactive

        _rotation.set_configured_instance_name("custom-xyz")
        with patch("sap_cloud_sdk.aicore.set_aicore_config") as mock_set:
            _reload_reactive()

        mock_set.assert_called_once_with(instance_name="custom-xyz")

    def test_install_hook_failure_logs_type_not_message(self, caplog):
        from sap_cloud_sdk.aicore import _install_rotation_hook

        with (
            patch(
                "sap_cloud_sdk.aicore._rotation.install_litellm_rotation",
                side_effect=RuntimeError("leak SECRET_A"),
            ),
            caplog.at_level("ERROR"),
        ):
            _install_rotation_hook("aicore-instance")

        assert "RuntimeError" in caplog.text
        assert "SECRET_A" not in caplog.text

    @pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
    def test_token_creator_does_not_intercept_base_exceptions(self, exc_type):
        """Interrupts propagate without a credential re-read or retry."""
        snapshot = {"client_id": "id", "client_secret": "s"}
        builds: list[dict[str, str]] = []

        def _build(creds: dict[str, str]) -> _rotation.TokenCreator:
            builds.append(creds)
            return lambda: "Bearer rebuilt"

        def _delegate() -> str:
            raise exc_type("invalid_client")

        creator = _rotation._RotatingTokenCreator(
            "aicore-instance", _build, snapshot, _delegate
        )
        with (
            patch.object(_rotation, "_read_managed_snapshot") as read_mock,
            pytest.raises(exc_type),
        ):
            creator()

        read_mock.assert_not_called()
        assert builds == []


class TestRotatingTokenCreatorBranches:
    def _creator(self, delegate, build=None):
        snapshot = {"client_id": "id", "client_secret": "OLD"}
        return _rotation._RotatingTokenCreator(
            "aicore-instance",
            build or (lambda creds: lambda: "Bearer rebuilt"),
            snapshot,
            delegate,
        )

    def _reject(self) -> str:
        raise RuntimeError('{"error":"invalid_client"}')

    def test_auth_failure_with_unmanaged_snapshot_propagates(self):
        """No managed credential to swap to: the original rejection is raised."""
        creator = self._creator(self._reject)
        with (
            patch.object(_rotation, "_read_managed_snapshot", return_value=None),
            pytest.raises(RuntimeError, match="invalid_client"),
        ):
            creator()

    def test_auth_failure_with_unchanged_generation_does_not_rebuild(self):
        builds: list[dict[str, str]] = []

        def _build(creds: dict[str, str]) -> _rotation.TokenCreator:
            builds.append(creds)
            return lambda: "Bearer rebuilt"

        creator = self._creator(self._reject, _build)
        same = {"client_id": "id", "client_secret": "OLD"}
        with (
            patch.object(_rotation, "_read_managed_snapshot", return_value=same),
            pytest.raises(RuntimeError, match="invalid_client"),
        ):
            creator()

        assert builds == []

    def test_mtime_change_with_unmanaged_snapshot_keeps_delegate(self):
        creator = self._creator(lambda: "Bearer original")
        with (
            patch.object(_rotation, "_secret_dir_mtime", return_value=999.0),
            patch.object(_rotation, "_read_managed_snapshot", return_value=None),
        ):
            assert creator() == "Bearer original"


class TestReactivePatchRemainingPaths:
    def test_sync_authentication_error_reloads(self, configured):
        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        calls = {"n": 0}

        def _flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise litellm.AuthenticationError(
                    message="401", llm_provider="sap", model="sap/x"
                )
            return "ok"

        with (
            patch.object(litellm, "completion", _flaky),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            result = litellm.completion(model="sap/x", messages=[])

        assert result == "ok"
        reload_mock.assert_called_once()

    def test_async_unrelated_api_connection_error_propagates(self, configured):
        import asyncio

        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        async def _boom(*args, **kwargs):
            raise litellm.APIConnectionError(
                message="connection reset by peer", model="sap/x", llm_provider="sap"
            )

        with (
            patch.object(litellm, "acompletion", _boom),
            patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
        ):
            patch_litellm_for_credential_rotation()
            with pytest.raises(litellm.APIConnectionError):
                asyncio.run(litellm.acompletion(model="sap/x", messages=[]))

        reload_mock.assert_not_called()

    def test_patch_is_idempotent(self, configured):
        import litellm

        from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

        patch_litellm_for_credential_rotation()
        first = litellm.completion
        patch_litellm_for_credential_rotation()

        assert litellm.completion is first


class TestInstallGuards:
    def test_install_without_litellm_sap_provider_returns_false(self, caplog):
        import builtins

        real_import = builtins.__import__

        def _no_sap(name, *args, **kwargs):
            if name.startswith("litellm.llms.sap"):
                raise ImportError("no sap provider")
            return real_import(name, *args, **kwargs)

        with (
            patch.object(builtins, "__import__", _no_sap),
            caplog.at_level("INFO"),
        ):
            assert _rotation.install_litellm_rotation("custom-xyz") is False

        assert _rotation._installed is False
        assert _rotation.get_configured_instance_name() == "custom-xyz"
        assert "not importable" in caplog.text


class TestInstallFailureAndChainGuards:
    def test_install_failure_keeps_original_factory_and_logs_type_only(self, caplog):
        import litellm.llms.sap.credentials as cred

        original = cred.get_token_creator
        with (
            patch.object(
                _rotation, "_make_wrapper", side_effect=RuntimeError("leak SECRET_A")
            ),
            caplog.at_level("ERROR"),
        ):
            assert _rotation.install_litellm_rotation("aicore-instance") is False

        assert cred.get_token_creator is original
        assert _rotation._installed is False
        assert "RuntimeError" in caplog.text
        assert "SECRET_A" not in caplog.text

    def test_non_auth_error_from_delegate_propagates_without_reread(self):
        def _delegate() -> str:
            raise RuntimeError("connection reset by peer")

        creator = _rotation._RotatingTokenCreator(
            "aicore-instance",
            lambda creds: lambda: "Bearer rebuilt",
            {"client_id": "id", "client_secret": "s"},
            _delegate,
        )
        with (
            patch.object(_rotation, "_read_managed_snapshot") as read_mock,
            pytest.raises(RuntimeError, match="connection reset"),
        ):
            creator()

        read_mock.assert_not_called()

    def test_secret_dir_mtime_returns_zero_on_error(self):
        with patch(
            "sap_cloud_sdk.aicore._get_secret_dir_mtime",
            side_effect=ValueError("invalid instance"),
        ):
            assert _rotation._secret_dir_mtime("aicore-instance") == 0.0

    def test_litellm_sap_service_key_is_not_managed(self, configured):
        import litellm

        with patch.object(litellm, "sap_service_key", '{"clientid": "x"}', create=True):
            assert _rotation._is_managed_call(None, {}) is False

    def test_is_auth_failure_bounded_on_long_chain(self):
        root = RuntimeError("invalid_client")
        cur: BaseException = root
        for i in range(15):
            nxt = RuntimeError(f"wrap {i}")
            nxt.__cause__ = cur
            cur = nxt

        assert _rotation._is_auth_failure(cur) is False


def test_async_patch_authentication_error_reloads(configured):
    import asyncio

    import litellm

    from sap_cloud_sdk.aicore import patch_litellm_for_credential_rotation

    calls = {"n": 0}

    async def _flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise litellm.AuthenticationError(
                message="401", llm_provider="sap", model="sap/x"
            )
        return "ok"

    with (
        patch.object(litellm, "acompletion", _flaky),
        patch("sap_cloud_sdk.aicore._reload_reactive") as reload_mock,
    ):
        patch_litellm_for_credential_rotation()
        result = asyncio.run(litellm.acompletion(model="sap/x", messages=[]))

    assert result == "ok"
    reload_mock.assert_called_once()
