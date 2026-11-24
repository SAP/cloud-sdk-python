"""Automatic AI Core credential rotation for the LiteLLM SAP provider.

Installed by :func:`sap_cloud_sdk.aicore.set_aicore_config`. Wraps the LiteLLM
SAP provider's ``get_token_creator`` factory so that a *running* process picks
up a rotated AI Core ``client_secret`` on the next token mint — without a pod
restart and without the agent calling anything beyond ``set_aicore_config``.

Why hook the factory instead of reloading ``os.environ``:
    The LiteLLM SAP config captures its token creator **once per config
    instance** — ``run_env_setup`` assigns ``self.token_creator`` and never
    re-reads the environment afterwards. Reloading ``os.environ`` therefore
    cannot heal a model object that is already built, so it keeps minting with
    the old secret and fails with ``invalid_client``. Returning a *rotating*
    token creator from the factory
    makes every token mint re-read the SDK's managed source, so an already-held
    model / graph / agent self-heals on its next request.

Coverage:
    litellm, and everything that funnels through it — pydantic-ai
    (``pydantic_ai_litellm``), LangChain (``langchain_litellm.ChatLiteLLM``)
    and LangGraph. They all build the SAP config and call this factory.

Deliberate limits (documented so they are not over-claimed):
    * Only the **SDK-managed direct-mode** credential path is wrapped. Calls
      passing an explicit ``service_key`` or explicit credential overrides, or
      relying on ``AICORE_SERVICE_KEY`` / ``litellm.sap_service_key``, are left
      untouched.
    * **Fails closed to the original factory** whenever the SDK is not the
      owner of a client-secret credential: transparent-TLS mode
      (``AICORE_TRANSPARENT_TLS``), destination mode
      (``AICORE_DESTINATION_NAME``), proxy mode (``AICORE_PROXY_URL``), or an
      empty ``client_id`` / ``client_secret``. The hook never substitutes a
      mounted secret for an auth mode the operator configured.
    * **Secret rotation of the same binding.** ``base_url`` / ``resource_group``
      are treated as stable; a destination change is a reconfiguration, not a
      rotation, and is out of scope here.
    * The new credential must be **readable in-process** — a projected secret
      volume (atomic symlink swap) or refreshed env. ``subPath`` mounts and
      env-only deployments are not updatable this way and still need a restart.
    * Pinned to the LiteLLM SAP provider internals. Installation is guarded:
      if the provider is absent or its shape changed, the SDK logs and keeps
      the original factory instead of raising.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from typing import Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Imports from ``sap_cloud_sdk.aicore`` are done lazily inside functions:
# ``aicore/__init__.py`` imports this module, so a top-level import back into
# the package would be circular.

# Env vars that select a non-direct routing mode in ``set_aicore_config``.
# Mirrors ``_PROXY_URL_ENV`` / ``_DESTINATION_NAME_ENV`` in ``aicore/__init__``.
_NON_DIRECT_MODE_ENVS: Tuple[str, ...] = (
    "AICORE_PROXY_URL",
    "AICORE_DESTINATION_NAME",
)

TokenCreator = Callable[[], str]
# (get_token, base_url, resource_group) — the real get_token_creator contract.
FactoryResult = Tuple[TokenCreator, str, str]

# Credential kwargs that mean "the caller is managing credentials itself".
# Mirrors litellm.llms.sap.credentials.CREDENTIAL_VALUES names.
_CRED_OVERRIDE_KEYS: Tuple[str, ...] = (
    "client_id",
    "client_secret",
    "auth_url",
    "base_url",
    "cert_url",
    "cert_str",
    "key_str",
    "cert_file_path",
    "key_file_path",
)

# --- module state (process-global, guarded) --------------------------------
_state_lock = threading.Lock()
_installed = False
_original_factory: Optional[Callable[..., FactoryResult]] = None
_configured_instance = "aicore-instance"


def set_configured_instance_name(name: str) -> None:
    """Record the instance name the SDK was last configured with.

    Used both by the rotation hook (to know which mounted secret to re-read)
    and by the reactive reload backstop (so it does not silently drop a custom
    instance name).
    """
    global _configured_instance
    with _state_lock:
        _configured_instance = name


def get_configured_instance_name() -> str:
    with _state_lock:
        return _configured_instance


def _is_auth_failure(exc: BaseException) -> bool:
    """True if ``exc`` (or any cause/context in its chain) is a stale-credential
    OAuth rejection.

    The real production chain is nested::

        APIConnectionError -> RuntimeError("Token request failed: ...invalid_client...")
          -> MaskedHTTPStatusError -> HTTPStatusError(401)

    so we scan the whole chain for the XSUAA/IAS ``invalid_client`` /
    ``Bad credentials`` signature rather than checking a single status code.
    """
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    depth = 0
    while cur is not None and id(cur) not in seen and depth < 10:
        seen.add(id(cur))
        depth += 1
        low = str(cur).lower()
        if "invalid_client" in low or "bad credentials" in low:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _secret_dir_mtime(instance_name: str) -> float:
    """Cheap change signal for the mounted secret directory (0.0 if absent)."""
    try:
        from sap_cloud_sdk.aicore import _get_secret_dir_mtime

        return _get_secret_dir_mtime(instance_name)
    except Exception:
        return 0.0


def _read_managed_snapshot(instance_name: str) -> Optional[Dict[str, str]]:
    """Re-read the SDK-managed AI Core credential, file-first then env.

    Returns the credential kwargs that will be handed back to the original
    ``get_token_creator`` as explicit overrides, or ``None`` when the SDK does
    not own a client-secret credential, in which case the caller defers to the
    original factory. ``None`` is returned (fail closed) for:

    * transparent-TLS mode: the sidecar supplies the certificate and the token
      request must carry only ``client_id``, even if a ``clientsecret`` file is
      still mounted;
    * destination or proxy mode: credentials do not come from the mount;
    * an empty ``client_secret`` or ``client_id``.
    """
    from sap_cloud_sdk.aicore import (
        _get_aicore_base_url,
        _get_secret,
        _is_transparent_tls,
    )

    if _is_transparent_tls():
        return None
    if any(os.environ.get(name) for name in _NON_DIRECT_MODE_ENVS):
        return None

    client_secret = _get_secret(
        "AICORE_CLIENT_SECRET", "clientsecret", instance_name=instance_name
    ).strip()
    if not client_secret:
        return None

    client_id = _get_secret(
        "AICORE_CLIENT_ID", "clientid", instance_name=instance_name
    ).strip()
    if not client_id:
        return None

    auth_url = _get_secret("AICORE_AUTH_URL", "url", instance_name=instance_name)
    base_url = _get_aicore_base_url(instance_name)
    resource_group = _get_secret(
        "AICORE_RESOURCE_GROUP", default="default", instance_name=instance_name
    )

    snapshot: Dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if auth_url:
        snapshot["auth_url"] = auth_url
    if base_url:
        snapshot["base_url"] = base_url
    if resource_group:
        snapshot["resource_group"] = resource_group
    return snapshot


def _auth_key(snapshot: Optional[Dict[str, str]]) -> Optional[Tuple[str, str, str]]:
    """Identity of a credential generation for change detection.

    Secret is the rotated field; id/auth_url are included so an id or token-URL
    change is also detected. ``base_url`` / ``resource_group`` are intentionally
    excluded — they identify the binding, not the generation.
    """
    if snapshot is None:
        return None
    return (
        snapshot.get("client_id", ""),
        snapshot.get("client_secret", ""),
        snapshot.get("auth_url", ""),
    )


class _RotatingTokenCreator:
    """A ``get_token`` callable that re-reads the managed credential and rebuilds
    the underlying LiteLLM token creator whenever the credential changes.

    Cheap path: when the secret directory mtime is unchanged we call the cached
    delegate directly (which itself caches the bearer token with LiteLLM's own
    TTL). A rotation (mtime change) or a stale-credential OAuth rejection forces
    a re-read and, if the generation differs, a rebuild + one extra token mint.
    """

    def __init__(
        self,
        instance_name: str,
        build_delegate: Callable[[Dict[str, str]], TokenCreator],
        initial_snapshot: Dict[str, str],
        initial_delegate: TokenCreator,
    ) -> None:
        self._instance_name = instance_name
        self._build = build_delegate
        self._lock = threading.RLock()
        self._key = _auth_key(initial_snapshot)
        self._delegate: Optional[TokenCreator] = initial_delegate
        self._mtime = _secret_dir_mtime(instance_name)

    def __call__(self) -> str:
        with self._lock:
            mtime = _secret_dir_mtime(self._instance_name)
            if self._delegate is None or mtime != self._mtime:
                self._refresh(mtime)

            delegate = self._delegate
            if delegate is None:  # pragma: no cover - defensive
                raise RuntimeError("AI Core token creator is not available")
            try:
                return delegate()
            except Exception as exc:
                if not _is_auth_failure(exc):
                    raise
                # Secret may have rotated between read and mint. Re-read once;
                # only retry if the generation actually changed.
                snapshot = _read_managed_snapshot(self._instance_name)
                new_key = _auth_key(snapshot)
                if snapshot is None or new_key == self._key:
                    raise
                logger.warning(
                    "AI Core token rejected (invalid_client) — rebuilding with "
                    "rotated credential and retrying once"
                )
                self._delegate = self._build(snapshot)
                self._key = new_key
                self._mtime = _secret_dir_mtime(self._instance_name)
                return self._delegate()

    def _refresh(self, mtime: float) -> None:
        snapshot = _read_managed_snapshot(self._instance_name)
        self._mtime = mtime
        if snapshot is None:
            return  # keep the current delegate (nothing manageable to swap to)
        new_key = _auth_key(snapshot)
        if self._delegate is None or new_key != self._key:
            self._delegate = self._build(snapshot)
            self._key = new_key
            logger.warning(
                "AI Core credential change detected — token creator refreshed "
                "without restart"
            )


def _is_managed_call(service_key: object, overrides: Dict[str, object]) -> bool:
    """Conservative ownership check: only wrap the pure SDK-managed path.

    Explicit service keys / credential overrides belong to the caller and are
    left to the original factory. Ambiguity (for example an explicit value that
    happens to equal the managed one) is resolved in favour of *not* wrapping.
    """
    if service_key is not None:
        return False
    if any(overrides.get(k) for k in _CRED_OVERRIDE_KEYS):
        return False
    try:
        import litellm

        if getattr(litellm, "sap_service_key", None):
            return False
    except Exception:
        pass
    if os.environ.get("AICORE_SERVICE_KEY"):
        return False
    return True


def _make_wrapper(
    original: Callable[..., FactoryResult],
) -> Callable[..., FactoryResult]:
    @functools.wraps(original)
    def wrapper(
        service_key: object = None,
        profile: Optional[str] = None,
        *,
        timeout: float = 30.0,
        expiry_buffer_minutes: int = 60,
        **overrides: object,
    ) -> FactoryResult:
        if not _is_managed_call(service_key, overrides):
            return original(
                service_key,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=expiry_buffer_minutes,
                **overrides,
            )

        instance_name = get_configured_instance_name()
        snapshot = _read_managed_snapshot(instance_name)
        if snapshot is None:
            # No manageable client_secret (transparent TLS / cert auth): the
            # original factory already handles these correctly.
            return original(
                service_key,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=expiry_buffer_minutes,
                **overrides,
            )

        def build(creds: Dict[str, str]) -> TokenCreator:
            # Pass every field explicitly: the SAP provider resolves credentials
            # first-source-wins, so a partial kwargs source would drop the rest.
            get_token, _base, _rg = original(
                None,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=expiry_buffer_minutes,
                **creds,
            )
            return get_token

        try:
            get_token, base_url, resource_group = original(
                None,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=expiry_buffer_minutes,
                **snapshot,
            )
        except Exception as exc:
            # Log the exception type only: the provider's message is outside the
            # SDK's control and must not be allowed to leak credential material.
            logger.error(
                "AI Core rotation: managed token-creator build failed (%s), "
                "falling back to the original factory",
                type(exc).__name__,
            )
            return original(
                service_key,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=expiry_buffer_minutes,
                **overrides,
            )

        rotating = _RotatingTokenCreator(instance_name, build, snapshot, get_token)
        return rotating, base_url, resource_group

    return wrapper


def install_litellm_rotation(instance_name: str) -> bool:
    """Install the rotating token-creator hook on the LiteLLM SAP provider.

    Idempotent and best-effort. Records the configured instance name even when
    LiteLLM is absent (so the reactive backstop still has it). Returns True when
    the hook is active.
    """
    global _installed, _original_factory

    set_configured_instance_name(instance_name)

    with _state_lock:
        if _installed:
            return True

    try:
        from litellm.llms.sap import credentials as _cred
        from litellm.llms.sap.chat import transformation as _chat
        from litellm.llms.sap.embed import transformation as _embed
    except Exception:
        logger.info(
            "AI Core rotation: LiteLLM SAP provider not importable — "
            "rotation hook not installed (credentials still loaded)"
        )
        return False

    try:
        original = _cred.get_token_creator
        if not callable(original):  # pragma: no cover - defensive
            raise TypeError("litellm SAP get_token_creator is not callable")
        wrapper = _make_wrapper(original)
        # Replace the name in every module that imported it by value.
        setattr(_cred, "get_token_creator", wrapper)
        setattr(_chat, "get_token_creator", wrapper)
        setattr(_embed, "get_token_creator", wrapper)
        with _state_lock:
            _original_factory = original
            _installed = True
        logger.info(
            "AI Core rotation: rotating token-creator hook installed on the "
            "LiteLLM SAP provider (self-heals credential rotation without restart)"
        )
        return True
    except Exception as exc:
        logger.error(
            "AI Core rotation: failed to install hook (%s), leaving the original "
            "LiteLLM factory in place",
            type(exc).__name__,
        )
        return False


def _reset_for_testing() -> None:
    """Restore the original factory and clear module state (tests only)."""
    global _installed, _original_factory, _configured_instance
    if _original_factory is not None:
        try:
            from litellm.llms.sap import credentials as _cred
            from litellm.llms.sap.chat import transformation as _chat
            from litellm.llms.sap.embed import transformation as _embed

            setattr(_cred, "get_token_creator", _original_factory)
            setattr(_chat, "get_token_creator", _original_factory)
            setattr(_embed, "get_token_creator", _original_factory)
        except Exception:
            pass
    with _state_lock:
        _installed = False
        _original_factory = None
        _configured_instance = "aicore-instance"
