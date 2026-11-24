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
        self.calls: list[str] = []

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
        assert cred.get_token_creator.__wrapped__ is _rotation._original_factory


# ---------------------------------------------------------------------------
# No manageable secret (transparent TLS / cert) → original factory
# ---------------------------------------------------------------------------


class TestNoManageableSecret:
    def test_transparent_tls_defers_to_original(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SERVICE_BINDING_ROOT", str(tmp_path))
        monkeypatch.setenv("AICORE_TRANSPARENT_TLS", "true")
        for var in ("AICORE_CLIENT_SECRET", "AICORE_SERVICE_KEY"):
            monkeypatch.delenv(var, raising=False)
        secret_dir = tmp_path / "aicore" / "aicore-instance"
        secret_dir.mkdir(parents=True)
        (secret_dir / "clientid").write_text("client-id-1")
        (secret_dir / "url").write_text("https://auth.example.com")
        (secret_dir / "serviceurls").write_text(
            '{"AI_API_URL": "https://api.example.com"}'
        )

        with patch("sap_cloud_sdk.aicore.set_filtering"):
            set_aicore_config()

        # Snapshot has no client_secret → unmanageable → None.
        assert _rotation._read_managed_snapshot("aicore-instance") is None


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
