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

Detection and caching:
    A rotating creator re-reads the credential on a secret directory mtime
    change, at most every ``_RECHECK_INTERVAL_SECONDS``, on an
    ``invalid_client`` token-mint rejection, and after
    :func:`invalidate_cached_tokens` (called by the reactive backstops on an
    AI Core 401). Token creators are shared per credential generation, because
    LiteLLM builds a new SAP config per request and would otherwise mint a new
    OAuth token every time. Managed token creators use a 5-minute refresh
    buffer (``AICORE_TOKEN_EXPIRY_BUFFER_MINUTES``) instead of LiteLLM's
    60-minute default, which would re-mint a 1-hour AI Core token on every
    request. A detected rotation also refreshes ``AICORE_*`` in
    ``os.environ``.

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
import hashlib
import logging
import os
import threading
import time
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

# Maximum time between two credential re-reads even when the secret directory
# mtime does not change. Covers env-refreshed deployments, filesystems whose
# directory mtime does not move on update, and a missed swap. A re-read is a
# few small local file reads; a rebuild happens only if the credential changed.
_RECHECK_INTERVAL_SECONDS = 60.0

# Refresh buffer for SDK-managed token creators. LiteLLM's default is 60
# minutes, which is at least the full lifetime of a 1-hour AI Core token
# (``expires_in`` 3599 s): every request would then mint a new token. Five
# minutes still refreshes well before expiry. Override with
# ``AICORE_TOKEN_EXPIRY_BUFFER_MINUTES``.
_DEFAULT_EXPIRY_BUFFER_MINUTES = 5
_EXPIRY_BUFFER_ENV = "AICORE_TOKEN_EXPIRY_BUFFER_MINUTES"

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

# Shared token-creator cache. LiteLLM builds a fresh SAP config (and therefore
# calls ``get_token_creator``) on every ``litellm.completion`` call. Without a
# shared cache each request would mint a new OAuth token. Delegates are keyed by
# credential generation plus the factory options, so every config instance of
# the same generation shares one LiteLLM token cache. Only the current
# generation is kept: a rotation drops the delegates of the old one.
_DelegateKey = Tuple[Tuple[str, str, str], Optional[str], float, int]
_delegate_cache: Dict[_DelegateKey, TokenCreator] = {}
# Bumped by :func:`invalidate_cached_tokens`. Each rotating creator compares it
# with the value it last saw and re-reads the credential when it changed.
_invalidation_generation = 0
# Factory-side snapshot cache: (instance, secret dir mtime, read time, snapshot).
# The factory runs on every LiteLLM request, so it reuses the last read while
# the mtime is unchanged and the read is younger than the recheck interval.
_snapshot_cache: Optional[Tuple[str, float, float, Optional[Dict[str, str]]]] = None
# Credential generation last written to ``os.environ`` (see _note_generation).
_env_generation: Optional[Tuple[str, str, str]] = None


def _note_generation(instance_name: str, key: Optional[Tuple[str, str, str]]) -> None:
    """Sync ``os.environ`` the first time a new credential generation is seen.

    A rotation can be observed either by a held rotating creator or by the
    factory wrapper (LiteLLM builds a new SAP config per request), so both
    report here and the environment is refreshed exactly once per generation.
    """
    global _env_generation
    if key is None:
        return
    with _state_lock:
        if key == _env_generation:
            return
        previous = _env_generation
        _env_generation = key
    if previous is not None:
        _sync_environ(instance_name)
        logger.warning(
            "AI Core credential change detected — token creator refreshed "
            "without restart"
        )


def invalidate_cached_tokens() -> None:
    """Drop every cached AI Core token creator (and so its cached bearer token).

    Called by the reactive backstops when AI Core rejects a request with an
    authentication error. A cached bearer token can be rejected even though
    the token mint itself still works (for example when the old binding is
    deleted before the token expires). Invalidation makes every held rotating
    creator re-read the managed credential and mint a fresh token on its next
    call.
    """
    global _invalidation_generation, _snapshot_cache
    with _state_lock:
        _delegate_cache.clear()
        _snapshot_cache = None
        _invalidation_generation += 1


def _current_invalidation_generation() -> int:
    with _state_lock:
        return _invalidation_generation


def _cached_delegate_with_generation(
    key: _DelegateKey, build: Callable[[], TokenCreator]
) -> Tuple[TokenCreator, int]:
    """Return the shared delegate for ``key`` and the invalidation generation
    it belongs to, read under the same lock.

    Reading both atomically matters: if :func:`invalidate_cached_tokens` ran
    between a delegate lookup and a separate generation read, a new rotating
    creator would keep the invalidated delegate while recording the new
    generation, and so would never refresh it.
    """
    with _state_lock:
        delegate = _delegate_cache.get(key)
        if delegate is not None:
            return delegate, _invalidation_generation
        generation = _invalidation_generation
    built = build()
    with _state_lock:
        if _invalidation_generation != generation:
            # Invalidated while building: do not cache a delegate from before
            # the invalidation. The caller still gets ``built`` together with
            # the OLD generation, so its first call sees the invalidation and
            # refreshes.
            return built, generation
        existing = _delegate_cache.get(key)
        if existing is not None:
            return existing, _invalidation_generation
        # Keep only the current credential generation.
        for stale in [k for k in _delegate_cache if k[0] != key[0]]:
            del _delegate_cache[stale]
        _delegate_cache[key] = built
        return built, _invalidation_generation


def _cached_delegate(
    key: _DelegateKey, build: Callable[[], TokenCreator]
) -> TokenCreator:
    """Return the shared delegate for ``key``, building it on first use."""
    return _cached_delegate_with_generation(key, build)[0]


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


def _is_auth_rejection(exc: BaseException) -> bool:
    """True if AI Core rejected the request because of its credential.

    Wider than :func:`_is_auth_failure`: it also matches an HTTP 401 anywhere
    in the chain. The SAP provider maps an inference 401 (a bearer token that
    AI Core no longer accepts) to ``APIConnectionError`` with status 500, and
    keeps the real 401 only in the cause chain::

        APIConnectionError(500) -> OpenAIError(401) -> HTTPStatusError(401)

    Used by the reactive backstops, which retry once after dropping every
    cached token. 403 is not matched: it means "not allowed", and a new token
    from the same credential does not change that.
    """
    if _is_auth_failure(exc):
        return True
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    depth = 0
    while cur is not None and id(cur) not in seen and depth < 10:
        seen.add(id(cur))
        depth += 1
        status = getattr(cur, "status_code", None)
        response = getattr(cur, "response", None)
        if status is None and response is not None:
            status = getattr(response, "status_code", None)
        if status == 401:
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
    if auth_url and not auth_url.endswith("/oauth/token"):
        # Same normalisation as ``_configure_direct_mode`` so a file-backed and
        # an env-backed read of one credential produce the same generation key.
        auth_url = auth_url.rstrip("/") + "/oauth/token"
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


def _factory_snapshot(instance_name: str) -> Optional[Dict[str, str]]:
    """Managed snapshot for the factory wrapper, cached between requests.

    Re-reads when the instance or the secret directory mtime changed, or when
    the cached read is older than ``_RECHECK_INTERVAL_SECONDS``. The routing
    mode (transparent TLS, proxy, destination) is checked on every call because
    it is a cheap env lookup and must never be served from a stale cache.
    """
    global _snapshot_cache
    from sap_cloud_sdk.aicore import _is_transparent_tls

    if _is_transparent_tls() or any(os.environ.get(n) for n in _NON_DIRECT_MODE_ENVS):
        return None
    mtime = _secret_dir_mtime(instance_name)
    now = time.monotonic()
    with _state_lock:
        cached = _snapshot_cache
    if (
        cached is not None
        and cached[0] == instance_name
        and cached[1] == mtime
        and now - cached[2] < _RECHECK_INTERVAL_SECONDS
    ):
        return dict(cached[3]) if cached[3] is not None else None
    snapshot = _read_managed_snapshot(instance_name)
    with _state_lock:
        _snapshot_cache = (instance_name, mtime, now, snapshot)
    return dict(snapshot) if snapshot is not None else None


def _sync_environ(instance_name: str) -> None:
    """Write the rotated credential back to ``os.environ`` (best-effort).

    Keeps ``AICORE_*`` consistent with the mounted secret, so code that reads
    the environment directly (other libraries, subprocesses, a later env
    fallback in ``_get_secret``) does not keep using the old secret.
    """
    try:
        from sap_cloud_sdk.aicore import _configure_direct_mode

        _configure_direct_mode(instance_name)
    except Exception as exc:
        logger.warning(
            "AI Core rotation: could not refresh AICORE_* environment (%s)",
            type(exc).__name__,
        )


def _secret_digest(secret: str) -> str:
    """One-way digest of the secret, so cache keys never hold the raw value."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _auth_key(snapshot: Optional[Dict[str, str]]) -> Optional[Tuple[str, str, str]]:
    """Identity of a credential generation for change detection.

    Secret is the rotated field; id/auth_url are included so an id or token-URL
    change is also detected. ``base_url`` / ``resource_group`` are intentionally
    excluded — they identify the binding, not the generation. The secret is
    stored as a SHA-256 digest: the key lives in module state and must not
    expose the credential through a ``repr``, a debugger or a crash dump.
    """
    if snapshot is None:
        return None
    return (
        snapshot.get("client_id", ""),
        _secret_digest(snapshot.get("client_secret", "")),
        snapshot.get("auth_url", ""),
    )


class _RotatingTokenCreator:
    """A ``get_token`` callable that re-reads the managed credential and rebuilds
    the underlying LiteLLM token creator whenever the credential changes.

    Cheap path: when the secret directory mtime and the invalidation generation
    are unchanged, the cached delegate is called directly. The delegate caches
    the bearer token with LiteLLM's own TTL and is shared by every creator of
    the same credential generation. These events force a re-read:

    * a secret directory mtime change (proactive rotation);
    * more than ``_RECHECK_INTERVAL_SECONDS`` since the last re-read;
    * :func:`invalidate_cached_tokens` (AI Core rejected a request);
    * an ``invalid_client`` rejection of the token mint (reactive rotation).

    A rebuild happens only when the credential generation changed, or on an
    invalidation, which always mints a fresh token.

    Concurrency: the lock is held during a token mint on purpose
    (single-flight), so concurrent callers wait for one mint instead of each
    sending its own token request. When the token endpoint hangs, callers wait
    at most the provider's HTTP ``timeout`` (30 s by default). The cheap path
    does no network I/O, so it holds the lock only briefly.
    """

    def __init__(
        self,
        instance_name: str,
        build_delegate: Callable[[Dict[str, str]], TokenCreator],
        initial_snapshot: Dict[str, str],
        initial_delegate: TokenCreator,
        initial_generation: Optional[int] = None,
    ) -> None:
        self._instance_name = instance_name
        self._build = build_delegate
        self._lock = threading.RLock()
        self._key = _auth_key(initial_snapshot)
        self._delegate: Optional[TokenCreator] = initial_delegate
        self._mtime = _secret_dir_mtime(instance_name)
        # The generation the initial delegate belongs to. Callers pass the
        # value read atomically with the delegate lookup; reading it here
        # instead could already include a later invalidation.
        self._seen_generation = (
            initial_generation
            if initial_generation is not None
            else _current_invalidation_generation()
        )
        self._last_check = time.monotonic()

    def __call__(self) -> str:
        with self._lock:
            mtime = _secret_dir_mtime(self._instance_name)
            generation = _current_invalidation_generation()
            now = time.monotonic()
            if generation != self._seen_generation:
                self._seen_generation = generation
                self._refresh(mtime, force=True)
            elif (
                self._delegate is None
                or mtime != self._mtime
                or now - self._last_check >= _RECHECK_INTERVAL_SECONDS
            ):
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
                _note_generation(self._instance_name, new_key)
                return self._delegate()

    def _refresh(self, mtime: float, force: bool = False) -> None:
        snapshot = _read_managed_snapshot(self._instance_name)
        self._mtime = mtime
        self._last_check = time.monotonic()
        if snapshot is None:
            return  # keep the current delegate (nothing manageable to swap to)
        new_key = _auth_key(snapshot)
        changed = new_key != self._key
        if force or changed or self._delegate is None:
            self._delegate = self._build(snapshot)
            self._key = new_key
        if changed:
            _note_generation(self._instance_name, new_key)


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


def _managed_expiry_buffer_minutes() -> int:
    """Refresh buffer for SDK-managed token creators, in minutes.

    Reads ``AICORE_TOKEN_EXPIRY_BUFFER_MINUTES``. A missing, non-integer or
    negative value falls back to ``_DEFAULT_EXPIRY_BUFFER_MINUTES``.
    """
    raw = os.environ.get(_EXPIRY_BUFFER_ENV, "").strip()
    if not raw:
        return _DEFAULT_EXPIRY_BUFFER_MINUTES
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning(
            "AI Core rotation: ignoring invalid %s, using %d minutes",
            _EXPIRY_BUFFER_ENV,
            _DEFAULT_EXPIRY_BUFFER_MINUTES,
        )
        return _DEFAULT_EXPIRY_BUFFER_MINUTES
    return value


def _make_wrapper(
    original: Callable[..., FactoryResult],
) -> Callable[..., FactoryResult]:
    def passthrough(
        service_key: object,
        profile: Optional[str],
        timeout: float,
        expiry_buffer_minutes: Optional[int],
        overrides: Dict[str, object],
    ) -> FactoryResult:
        # Leave the provider's own default in place unless the caller set one.
        extra: Dict[str, object] = dict(overrides)
        if expiry_buffer_minutes is not None:
            extra["expiry_buffer_minutes"] = expiry_buffer_minutes
        return original(service_key, profile, timeout=timeout, **extra)

    @functools.wraps(original)
    def wrapper(
        service_key: object = None,
        profile: Optional[str] = None,
        *,
        timeout: float = 30.0,
        expiry_buffer_minutes: Optional[int] = None,
        **overrides: object,
    ) -> FactoryResult:
        if not _is_managed_call(service_key, overrides):
            return passthrough(
                service_key, profile, timeout, expiry_buffer_minutes, overrides
            )

        instance_name = get_configured_instance_name()
        snapshot = _factory_snapshot(instance_name)
        # ``resource_group`` selects where requests go, not who the caller
        # is, so an explicit value keeps the call managed. It wins over the
        # mounted value on the first build and on every rebuild after a
        # rotation.
        resource_group_override = overrides.get("resource_group")
        if snapshot is None:
            # No manageable client_secret (transparent TLS / cert auth): the
            # original factory already handles these correctly.
            return passthrough(
                service_key, profile, timeout, expiry_buffer_minutes, overrides
            )

        # An explicit buffer from the caller wins; otherwise use the SDK's.
        buffer_minutes = (
            expiry_buffer_minutes
            if expiry_buffer_minutes is not None
            else _managed_expiry_buffer_minutes()
        )

        def build_uncached(creds: Dict[str, str]) -> FactoryResult:
            # Pass every field explicitly: the SAP provider resolves credentials
            # first-source-wins, so a partial kwargs source would drop the rest.
            effective = dict(creds)
            if resource_group_override:
                effective["resource_group"] = str(resource_group_override)
            return original(
                None,
                profile,
                timeout=timeout,
                expiry_buffer_minutes=buffer_minutes,
                **effective,
            )

        def cache_key(creds: Dict[str, str]) -> _DelegateKey:
            auth = _auth_key(creds) or ("", "", "")
            return (auth, profile, float(timeout), int(buffer_minutes))

        def build(creds: Dict[str, str]) -> TokenCreator:
            return _cached_delegate(cache_key(creds), lambda: build_uncached(creds)[0])

        try:
            # Validates the snapshot and resolves base_url / resource_group the
            # same way the provider does. No network call happens here.
            _tok, base_url, resource_group = build_uncached(snapshot)
            get_token, generation = _cached_delegate_with_generation(
                cache_key(snapshot), lambda: _tok
            )
        except Exception as exc:
            # Log the exception type only: the provider's message is outside the
            # SDK's control and must not be allowed to leak credential material.
            logger.error(
                "AI Core rotation: managed token-creator build failed (%s), "
                "falling back to the original factory",
                type(exc).__name__,
            )
            return passthrough(
                service_key, profile, timeout, expiry_buffer_minutes, overrides
            )

        _note_generation(instance_name, _auth_key(snapshot))
        rotating = _RotatingTokenCreator(
            instance_name, build, snapshot, get_token, initial_generation=generation
        )
        return rotating, base_url, resource_group

    return wrapper


def _seed_env_generation(instance_name: str) -> None:
    """Record the generation ``set_aicore_config`` just wrote to the env."""
    global _env_generation, _snapshot_cache
    with _state_lock:
        _snapshot_cache = None
    try:
        key = _auth_key(_read_managed_snapshot(instance_name))
    except Exception:
        key = None
    with _state_lock:
        _env_generation = key


def install_litellm_rotation(instance_name: str) -> bool:
    """Install the rotating token-creator hook on the LiteLLM SAP provider.

    Idempotent and best-effort. Records the configured instance name even when
    LiteLLM is absent (so the reactive backstop still has it). Returns True when
    the hook is active.
    """
    global _installed, _original_factory

    set_configured_instance_name(instance_name)
    _seed_env_generation(instance_name)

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
    global _invalidation_generation, _env_generation, _snapshot_cache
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
        _delegate_cache.clear()
        _invalidation_generation = 0
        _env_generation = None
        _snapshot_cache = None
