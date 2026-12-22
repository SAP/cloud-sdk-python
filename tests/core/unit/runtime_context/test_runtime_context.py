"""Tests for sap_cloud_sdk.core.runtime_context."""

import base64
import json
import logging
import pytest
from unittest.mock import MagicMock, patch

from sap_cloud_sdk.core.runtime_context import (
    ContextKey,
    ContextProvider,
    DWC_SUBDOMAIN,
    DWC_TENANT,
    DWCContextProvider,
    FEATURE_TOGGLES,
    IASContextProvider,
    RuntimeContext,
    RequestEnvelope,
    SAPTriggerContextProvider,
    TRIGGER_TYPE,
    get_context,
    is_feature_enabled,
)
from sap_cloud_sdk.core.runtime_context._context import (
    async_sdk_context,
    sdk_context,
    set_context,
)
from sap_cloud_sdk.core.runtime_context._registry import (
    Adapter,
    get_attached_adapters,
    record_attached,
)
from sap_cloud_sdk.core.runtime_context.providers._ias import (
    APP_TENANT_ID,
    GLOBAL_TENANT_ID,
    IAS_TOKEN,
    USER_ID,
)
from sap_cloud_sdk.core.runtime_context.starlette import _merge
from sap_cloud_sdk.ias import IASConfigError, IASTokenError, VerifiedIASClaims

_PATCH_FROM_ENV = "sap_cloud_sdk.core.runtime_context.providers._ias.IASVerifier.from_env"


# ---------------------------------------------------------------------------
# ContextKey
# ---------------------------------------------------------------------------


class TestContextKey:
    def test_repr(self):
        key = ContextKey[str]("my_key")
        assert repr(key) == "ContextKey('my_key')"

    def test_different_instances_are_different_keys(self):
        a = ContextKey[str]("x")
        b = ContextKey[str]("x")
        ctx = RuntimeContext({a: "from-a"})
        assert ctx.get(a) == "from-a"
        assert ctx.get(b) is None


# ---------------------------------------------------------------------------
# RuntimeContext
# ---------------------------------------------------------------------------


class TestRuntimeContext:
    def test_empty_by_default(self):
        ctx = RuntimeContext()
        key = ContextKey[str]("k")
        assert ctx.get(key) is None

    def test_get_returns_set_value(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "v"})
        assert ctx.get(key) == "v"

    def test_with_value_returns_new_instance(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext()
        ctx2 = ctx.with_value(key, "v")
        assert ctx2 is not ctx
        assert ctx.get(key) is None
        assert ctx2.get(key) == "v"

    def test_immutable_original_unaffected_by_with_value(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "original"})
        ctx.with_value(key, "new")
        assert ctx.get(key) == "original"

    def test_repr(self):
        key = ContextKey[str]("tenant_id")
        ctx = RuntimeContext({key: "t-1"})
        assert "tenant_id" in repr(ctx)
        assert "t-1" in repr(ctx)


# ---------------------------------------------------------------------------
# RequestEnvelope
# ---------------------------------------------------------------------------


class TestRequestEnvelope:
    def test_defaults(self):
        env = RequestEnvelope()
        assert env.headers == {}
        assert env.body is None
        assert env.metadata == {}

    def test_headers_independent_per_instance(self):
        a = RequestEnvelope()
        b = RequestEnvelope()
        a.headers["x"] = "1"
        assert "x" not in b.headers


# ---------------------------------------------------------------------------
# get_context / set_context
# ---------------------------------------------------------------------------


class TestGetSetContext:
    def test_get_returns_empty_by_default(self):
        key = ContextKey[str]("k")
        assert get_context().get(key) is None

    def test_set_then_get_returns_same_object(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "v"})
        set_context(ctx)
        assert get_context() is ctx

    def teardown_method(self):
        set_context(RuntimeContext())


# ---------------------------------------------------------------------------
# sdk_context (sync)
# ---------------------------------------------------------------------------


class TestSdkContext:
    def test_sets_context_inside_block(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "inside"})
        with sdk_context(ctx):
            assert get_context().get(key) == "inside"

    def test_restores_previous_context_after_block(self):
        key = ContextKey[str]("k")
        outer = RuntimeContext({key: "outer"})
        set_context(outer)
        with sdk_context(RuntimeContext({key: "inner"})):
            pass
        assert get_context().get(key) == "outer"

    def test_restores_on_exception(self):
        key = ContextKey[str]("k")
        outer = RuntimeContext({key: "outer"})
        set_context(outer)
        with pytest.raises(ValueError):
            with sdk_context(RuntimeContext({key: "inner"})):
                raise ValueError("boom")
        assert get_context().get(key) == "outer"

    def test_yields_the_context(self):
        ctx = RuntimeContext()
        with sdk_context(ctx) as yielded:
            assert yielded is ctx

    def teardown_method(self):
        set_context(RuntimeContext())


# ---------------------------------------------------------------------------
# async_sdk_context
# ---------------------------------------------------------------------------


class TestAsyncSdkContext:
    @pytest.mark.anyio
    async def test_sets_context_inside_async_block(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "async-value"})
        async with async_sdk_context(ctx):
            assert get_context().get(key) == "async-value"

    @pytest.mark.anyio
    async def test_restores_after_async_block(self):
        key = ContextKey[str]("k")
        outer = RuntimeContext({key: "outer"})
        set_context(outer)
        async with async_sdk_context(RuntimeContext({key: "inner"})):
            pass
        assert get_context().get(key) == "outer"

    @pytest.mark.anyio
    async def test_restores_on_async_exception(self):
        key = ContextKey[str]("k")
        outer = RuntimeContext({key: "outer"})
        set_context(outer)
        with pytest.raises(RuntimeError):
            async with async_sdk_context(RuntimeContext({key: "inner"})):
                raise RuntimeError("boom")
        assert get_context().get(key) == "outer"

    def teardown_method(self):
        set_context(RuntimeContext())


# ---------------------------------------------------------------------------
# ContextProvider protocol
# ---------------------------------------------------------------------------


class TestContextProviderProtocol:
    def test_custom_class_satisfies_protocol(self):
        class MyProvider:
            def extract(self, envelope: RequestEnvelope) -> RuntimeContext:
                return RuntimeContext()

        assert isinstance(MyProvider(), ContextProvider)

    def test_class_without_extract_does_not_satisfy_protocol(self):
        class NotAProvider:
            pass

        assert not isinstance(NotAProvider(), ContextProvider)


# ---------------------------------------------------------------------------
# IASContextProvider
# ---------------------------------------------------------------------------


def _make_claims(app_tid=None, user_uuid=None, sap_gtid=None):
    claims = MagicMock()
    claims.app_tid = app_tid
    claims.user_uuid = user_uuid
    claims.sap_gtid = sap_gtid
    return claims


def _make_envelope(headers: dict) -> RequestEnvelope:
    return RequestEnvelope(headers=headers)


def _make_verifier(claims_obj):
    """Return a TokenVerifier that always succeeds with the given claims."""
    def _v(auth: str) -> VerifiedIASClaims:
        return VerifiedIASClaims(claims=claims_obj)
    return _v


class TestIASContextProvider:
    def test_extracts_tenant_and_user(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1")
        envelope = _make_envelope({"authorization": "Bearer tok"})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(APP_TENANT_ID) == "t-1"
        assert ctx.get(USER_ID) == "u-1"

    def test_does_not_set_trigger_type(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1")
        envelope = _make_envelope(
            {"authorization": "Bearer tok", "x-sap-origin": "ui5"}
        )
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(TRIGGER_TYPE) is None

    def test_extracts_global_tenant_id(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1", sap_gtid="g-1")
        envelope = _make_envelope({"authorization": "Bearer tok"})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(GLOBAL_TENANT_ID) == "g-1"

    def test_returns_empty_context_when_no_auth_header(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1")
        envelope = _make_envelope({})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(USER_ID) is None
        assert ctx.get(GLOBAL_TENANT_ID) is None
        assert ctx.get(IAS_TOKEN) is None

    def test_returns_empty_context_on_verification_error(self):
        def _boom(auth: str) -> VerifiedIASClaims:
            raise IASTokenError("signature verification failed")
        envelope = _make_envelope({"authorization": "Bearer bad"})
        ctx = IASContextProvider(token_verifier=_boom).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(USER_ID) is None

    def test_tenant_id_none_when_claim_absent(self):
        claims = _make_claims(app_tid=None, user_uuid="u-1")
        envelope = _make_envelope({"authorization": "Bearer tok"})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(USER_ID) == "u-1"

    def test_satisfies_context_provider_protocol(self):
        with patch(_PATCH_FROM_ENV, side_effect=IASConfigError("no binding")):
            assert isinstance(IASContextProvider(), ContextProvider)

    def test_no_verifier_returns_empty_context(self):
        """Fail-closed: no IAS binding → empty context, no crash."""
        with patch(_PATCH_FROM_ENV, side_effect=IASConfigError("no binding")):
            provider = IASContextProvider()
        assert provider._token_verifier is None
        envelope = _make_envelope({"authorization": "Bearer forged.token"})
        ctx = provider.extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(GLOBAL_TENANT_ID) is None
        assert ctx.get(USER_ID) is None

    def test_forged_token_returns_empty_context_and_logs_warning(self, caplog):
        """Verifier raises on forged token → no claims leak into context, warning is logged."""
        def _reject(auth: str) -> VerifiedIASClaims:
            raise IASTokenError("invalid signature")
        envelope = _make_envelope({"authorization": "Bearer forged"})
        with caplog.at_level(logging.WARNING, logger="sap_cloud_sdk"):
            ctx = IASContextProvider(token_verifier=_reject).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(GLOBAL_TENANT_ID) is None
        assert ctx.get(USER_ID) is None
        assert any("IAS token verification failed" in r.message for r in caplog.records)

    def test_verified_token_populates_all_keys(self):
        claims = _make_claims(app_tid="app-t", user_uuid="u-x", sap_gtid="g-x")
        envelope = _make_envelope({"authorization": "Bearer real"})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(APP_TENANT_ID) == "app-t"
        assert ctx.get(GLOBAL_TENANT_ID) == "g-x"
        assert ctx.get(USER_ID) == "u-x"

    def test_missing_auth_header_returns_empty_context(self):
        claims = _make_claims(app_tid="app-t", user_uuid="u-x", sap_gtid="g-x")
        envelope = _make_envelope({})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert ctx.get(GLOBAL_TENANT_ID) is None
        assert ctx.get(USER_ID) is None

    def test_auto_configure_warns_when_no_binding(self, caplog):
        with caplog.at_level(logging.WARNING, logger="sap_cloud_sdk"):
            with patch(_PATCH_FROM_ENV, side_effect=IASConfigError("no binding")):
                provider = IASContextProvider()
        assert provider._token_verifier is None
        assert any("IASContextProvider" in r.message for r in caplog.records)

    def test_infra_error_logs_warning_not_debug(self, caplog):
        def _infra_fail(auth: str) -> VerifiedIASClaims:
            raise ConnectionError("DNS failure")
        envelope = _make_envelope({"authorization": "Bearer tok"})
        with caplog.at_level(logging.WARNING, logger="sap_cloud_sdk"):
            ctx = IASContextProvider(token_verifier=_infra_fail).extract(envelope)
        assert ctx.get(APP_TENANT_ID) is None
        assert any("unexpected error" in r.message for r in caplog.records)

    def test_stores_raw_bearer_token(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1")
        envelope = _make_envelope({"authorization": "Bearer my-token-123"})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(IAS_TOKEN) == "my-token-123"

    def test_no_token_stored_on_verification_error(self):
        """Fail-closed: an unverified token must never land in context."""
        def _boom(auth: str) -> VerifiedIASClaims:
            raise IASTokenError("invalid signature")
        envelope = _make_envelope({"authorization": "Bearer bad-jwt"})
        ctx = IASContextProvider(token_verifier=_boom).extract(envelope)
        assert ctx.get(IAS_TOKEN) is None
        assert ctx.get(APP_TENANT_ID) is None

    def test_no_ias_token_when_no_auth_header(self):
        claims = _make_claims(app_tid="t-1", user_uuid="u-1")
        envelope = _make_envelope({})
        ctx = IASContextProvider(token_verifier=_make_verifier(claims)).extract(envelope)
        assert ctx.get(IAS_TOKEN) is None


# ---------------------------------------------------------------------------
# SAPTriggerContextProvider
# ---------------------------------------------------------------------------


class TestSAPTriggerContextProvider:
    def test_extracts_trigger_type(self):
        envelope = _make_envelope({"x-sap-origin": "ui5"})
        ctx = SAPTriggerContextProvider().extract(envelope)
        assert ctx.get(TRIGGER_TYPE) == "ui5"

    def test_trigger_type_none_when_header_absent(self):
        envelope = _make_envelope({})
        ctx = SAPTriggerContextProvider().extract(envelope)
        assert ctx.get(TRIGGER_TYPE) is None

    def test_satisfies_context_provider_protocol(self):
        assert isinstance(SAPTriggerContextProvider(), ContextProvider)


# ---------------------------------------------------------------------------
# DWCContextProvider
# ---------------------------------------------------------------------------


def _make_stage_config(features: list[dict]) -> str:
    return base64.b64encode(json.dumps({"features": features}).encode()).decode()


class TestDWCContextProvider:
    def test_extracts_dwc_subdomain(self):
        envelope = _make_envelope({"dwc-subdomain": "my-subdomain"})
        ctx = DWCContextProvider().extract(envelope)
        assert ctx.get(DWC_SUBDOMAIN) == "my-subdomain"

    def test_extracts_dwc_tenant(self):
        envelope = _make_envelope({"dwc-tenant": "my-tenant"})
        ctx = DWCContextProvider().extract(envelope)
        assert ctx.get(DWC_TENANT) == "my-tenant"

    def test_returns_empty_when_no_headers(self):
        envelope = _make_envelope({})
        ctx = DWCContextProvider().extract(envelope)
        assert ctx.get(DWC_SUBDOMAIN) is None
        assert ctx.get(DWC_TENANT) is None

    def test_satisfies_context_provider_protocol(self):
        assert isinstance(DWCContextProvider(), ContextProvider)

    def test_extracts_enabled_feature_toggles(self):
        header = _make_stage_config([
            {"name": "FEATURE_A", "enabled": True},
            {"name": "FEATURE_B", "enabled": True},
        ])
        ctx = DWCContextProvider().extract(_make_envelope({"dwc-stage-configuration": header}))
        assert ctx.get(FEATURE_TOGGLES) == ["FEATURE_A", "FEATURE_B"]

    def test_excludes_disabled_feature_toggles(self):
        header = _make_stage_config([
            {"name": "FEATURE_A", "enabled": True},
            {"name": "FEATURE_B", "enabled": False},
        ])
        ctx = DWCContextProvider().extract(_make_envelope({"dwc-stage-configuration": header}))
        assert ctx.get(FEATURE_TOGGLES) == ["FEATURE_A"]

    def test_feature_toggles_none_when_header_absent(self):
        ctx = DWCContextProvider().extract(_make_envelope({}))
        assert ctx.get(FEATURE_TOGGLES) is None

    def test_feature_toggles_none_on_invalid_base64(self):
        ctx = DWCContextProvider().extract(_make_envelope({"dwc-stage-configuration": "!!!"}))
        assert ctx.get(FEATURE_TOGGLES) is None

    def test_feature_toggles_none_on_invalid_json(self):
        bad = base64.b64encode(b"not-json").decode()
        ctx = DWCContextProvider().extract(_make_envelope({"dwc-stage-configuration": bad}))
        assert ctx.get(FEATURE_TOGGLES) is None


# ---------------------------------------------------------------------------
# is_feature_enabled
# ---------------------------------------------------------------------------


class TestIsFeatureEnabled:
    def test_returns_true_when_toggle_is_active(self):
        ctx = RuntimeContext({FEATURE_TOGGLES: ["my-feature", "other"]})
        with sdk_context(ctx):
            assert is_feature_enabled("my-feature") is True

    def test_returns_false_when_toggle_is_not_in_list(self):
        ctx = RuntimeContext({FEATURE_TOGGLES: ["other-feature"]})
        with sdk_context(ctx):
            assert is_feature_enabled("my-feature") is False

    def test_returns_false_when_toggle_list_is_empty(self):
        ctx = RuntimeContext({FEATURE_TOGGLES: []})
        with sdk_context(ctx):
            assert is_feature_enabled("my-feature") is False

    def test_returns_false_when_no_toggles_header(self):
        ctx = RuntimeContext()
        with sdk_context(ctx):
            assert is_feature_enabled("my-feature") is False

    def teardown_method(self):
        set_context(RuntimeContext())


# ---------------------------------------------------------------------------
# _merge
# ---------------------------------------------------------------------------


class TestMerge:
    def test_first_writer_wins_per_key(self):
        key = ContextKey[str]("k")
        a = RuntimeContext({key: "from-a"})
        b = RuntimeContext({key: "from-b"})
        merged = _merge([a, b])
        assert merged.get(key) == "from-a"

    def test_second_fills_missing_from_first(self):
        k1 = ContextKey[str]("k1")
        k2 = ContextKey[str]("k2")
        a = RuntimeContext({k1: "v1"})
        b = RuntimeContext({k2: "v2"})
        merged = _merge([a, b])
        assert merged.get(k1) == "v1"
        assert merged.get(k2) == "v2"

    def test_empty_list_returns_empty_context(self):
        key = ContextKey[str]("k")
        merged = _merge([])
        assert merged.get(key) is None

    def test_single_context_passthrough(self):
        key = ContextKey[str]("k")
        ctx = RuntimeContext({key: "v"})
        merged = _merge([ctx])
        assert merged.get(key) == "v"


# ---------------------------------------------------------------------------
# get_attached_adapters
# ---------------------------------------------------------------------------


class TestGetFrameworkAdapters:
    def setup_method(self):
        from sap_cloud_sdk.core.runtime_context import _registry as registry_mod
        self._original = list(registry_mod._attached)
        registry_mod._attached.clear()

    def teardown_method(self):
        from sap_cloud_sdk.core.runtime_context import _registry as registry_mod
        registry_mod._attached.clear()
        registry_mod._attached.extend(self._original)

    def test_empty_before_bootstrap(self):
        assert get_attached_adapters() == []

    def test_records_name_after_record_attached(self):
        record_attached(Adapter.STARLETTE)
        assert get_attached_adapters() == [Adapter.STARLETTE]

    def test_multiple_calls_accumulate(self):
        record_attached(Adapter.STARLETTE)
        record_attached(Adapter.STARLETTE)  # idempotent
        assert get_attached_adapters() == [Adapter.STARLETTE]

    def test_returns_copy(self):
        record_attached(Adapter.STARLETTE)
        snapshot = get_attached_adapters()
        snapshot.clear()
        assert get_attached_adapters() == [Adapter.STARLETTE]
