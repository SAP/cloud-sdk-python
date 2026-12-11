"""Thin LiteLLM ``completion`` / ``acompletion`` wrappers for SAP AI Core.

The orchestration v2 server signals input-filter rejection with HTTP 400 +
``error.location = "Filtering Module - Input Filter"``. LiteLLM's transport
calls ``raise_for_status()`` on 4xx responses **before** our patched
``transform_response`` runs, so the 400 surfaces in user code as a
``litellm.APIConnectionError`` whose ``str(exc)`` contains the JSON body of
the rejection. Output-filter rejections in buffered (non-streaming) mode
(HTTP 200 with ``finish_reason == "content_filter"``) go through
``transform_response`` and surface as :class:`ContentFilteredError`.

That asymmetry would force callers to catch two exception types — these
wrappers fix it by catching the wrapped exception inside the SDK and
re-raising as :class:`ContentFilteredError` so callers can rely on a
single exception type for "filter blocked you."

Streaming + output filtering
----------------------------
When output filtering is active and ``stream=True``, the v2 API streams
chunks normally and signals a filter rejection via an in-stream error event
(no ``[DONE]``). LiteLLM's ``SAPStreamIterator`` surfaces this as a
``ValueError`` raised from inside the iterator. These wrappers detect when
output filtering is active and return a *filtering wrapper* around the
iterator that catches that ``ValueError`` and re-raises it as
:class:`ContentFilteredError`.

Agent frameworks (``ChatLiteLLM``, LangGraph, etc.) that call
``litellm.completion`` directly — bypassing this wrapper — will see the raw
``ValueError`` from the iterator. They must use
:func:`sap_cloud_sdk.aicore.completion` to get the typed :class:`ContentFilteredError`.

Credential rotation handling
----------------------------
Rotation itself is handled by the token-creator hook that
:func:`sap_cloud_sdk.aicore.set_aicore_config` installs. These wrappers add a
retry for the case the hook cannot see: AI Core rejecting a request with a
cached bearer token. They catch ``litellm.AuthenticationError``, an
``APIConnectionError`` that carries ``invalid_client``, and an AI Core HTTP 401
(which the SAP provider wraps in an ``APIConnectionError``). They then reload
credentials, drop every cached bearer token, and retry the call once. If the
retry also fails, the error propagates normally. HTTP 403 is not retried.

Usage::

    from sap_cloud_sdk.aicore import completion, ContentFilteredError

    try:
        response = completion(
            model="sap/anthropic--claude-4.5-sonnet",
            messages=[{"role": "user", "content": "Hello!"}],
        )
    except ContentFilteredError as e:
        # e.direction: "input" or "output"
        # e.details: severity scores from the server (safe to log)
        # e.request_id: for debugging
        ...

These are intentionally thin — every other keyword argument is forwarded
verbatim to ``litellm.completion`` / ``litellm.acompletion``.

No telemetry is recorded here; the wrappers fire on every LLM call and a
counter at this level would be both noisy and uninformative about
adoption of the SDK.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any, NoReturn

import litellm

from sap_cloud_sdk.core.telemetry.metrics_decorator import record_metrics
from sap_cloud_sdk.core.telemetry.module import Module
from sap_cloud_sdk.core.telemetry.operation import Operation
from .filtering.filters import _parse_input_filter_error
from .filtering import _patch as _filtering_patch
from .filtering._patch import _parse_output_filter_stream_error
from .filtering.config import load_strict_from_env
from .filtering.exceptions import ContentFilteringNotConfiguredError
from . import _rotation

logger = logging.getLogger(__name__)

_unconfigured_warned = False  # emit the "never configured" warning at most once


@record_metrics(Module.AICORE, Operation.AICORE_REACTIVE_RELOAD)
def _reload_reactive() -> None:
    # Local import avoids circular dep: completion ← __init__ ← completion
    from sap_cloud_sdk.aicore import set_aicore_config

    logger.info("AI Core credentials reloading after authentication failure")
    # Keep the configured instance name; a bare set_aicore_config() would fall
    # back to the default instance and drop a custom one.
    set_aicore_config(instance_name=_rotation.get_configured_instance_name())
    # AI Core rejected the request: drop cached bearer tokens so the retry
    # (and every held model) mints a fresh token from the current credential.
    _rotation.invalidate_cached_tokens()


def _maybe_translate_filter_error(exc: BaseException) -> BaseException:
    """Return a :class:`ContentFilteredError` if ``exc`` is a wrapped
    input-filter rejection, otherwise return ``exc`` unchanged.

    Uses ``BaseException`` so non-Exception derivatives flowing through here
    (e.g. ``KeyboardInterrupt``) pass through without parser invocation.
    """
    if not isinstance(exc, Exception):
        return exc
    blocked = _parse_input_filter_error(exc)
    return blocked if blocked is not None else exc


def _raise_translated(exc: BaseException) -> NoReturn:
    """Re-raise ``exc``, turning an input-filter rejection into
    :class:`ContentFilteredError` (chained to the original)."""
    translated = _maybe_translate_filter_error(exc)
    if translated is exc:
        raise exc
    raise translated from exc


def _is_stale_credential(exc: BaseException) -> bool:
    """True if ``exc`` is an auth rejection worth one reload + retry."""
    if isinstance(exc, litellm.AuthenticationError):
        return True
    return isinstance(exc, litellm.APIConnectionError) and _rotation._is_auth_rejection(
        exc
    )


def _output_filtering_active() -> bool:
    cfg = _filtering_patch._active_cfg
    return cfg is not None and cfg.output_filtering is not None


def _assert_filtering_ready() -> None:
    """Pre-flight guard against calling completion with filtering never configured.

    Fires only when neither :func:`set_aicore_config` nor :func:`set_filtering`
    has run in this process (``_filtering_patch._configured`` is ``False``). An
    intentional opt-out — ``disable_filtering()`` or ``AICORE_FILTER_ENABLED=false``
    — sets ``_configured`` and stays silent; the empty-config case is handled at
    request time inside ``transform_request``. In strict mode this raises; in the
    default mode it emits a one-time warning.
    """
    global _unconfigured_warned
    if _filtering_patch._configured:
        return
    if load_strict_from_env():
        raise ContentFilteringNotConfiguredError(
            "completion() called but content filtering was never configured"
        )
    if not _unconfigured_warned:
        logger.warning(
            "completion() called but content filtering was never configured — "
            "request is UNFILTERED (call set_aicore_config() or set_filtering())"
        )
        _unconfigured_warned = True


class _FilteringStreamWrapper:
    """Sync iterator wrapper that converts in-stream output-filter errors."""

    def __init__(self, stream: Iterator) -> None:
        self._stream = stream

    def __iter__(self) -> Iterator:
        return self

    def __next__(self) -> Any:
        try:
            return next(self._stream)
        except StopIteration:
            raise
        except ValueError as exc:
            translated = _parse_output_filter_stream_error(exc)
            if translated is not None:
                raise translated from exc
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _AsyncFilteringStreamWrapper:
    """Async iterator wrapper that converts in-stream output-filter errors."""

    def __init__(self, stream: AsyncIterator) -> None:
        self._stream = stream

    def __aiter__(self) -> AsyncIterator:
        return self

    async def __anext__(self) -> Any:
        try:
            return await self._stream.__anext__()
        except StopAsyncIteration:
            raise
        except (ValueError, Exception) as exc:
            translated = _parse_output_filter_stream_error(exc)
            if translated is not None:
                raise translated from exc
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def completion(*args: Any, **kwargs: Any) -> Any:
    """Wrapper around :func:`litellm.completion` that normalises filter errors
    and handles credential rotation transparently.

    On ``AuthenticationError``, or on an ``APIConnectionError`` whose cause
    chain carries ``invalid_client`` / ``Bad credentials`` (e.g. rotated
    client_secret or mTLS cert), reloads credentials from the mounted secret
    volume and retries once.

    When output filtering is active and ``stream=True``, wraps the returned
    iterator so that in-stream output-filter rejections surface as
    :class:`ContentFilteredError` rather than a raw ``ValueError``.

    Model strings (e.g. ``sap/<model>``) are passed verbatim to LiteLLM in all
    routing modes — proxy routing is handled by ``litellm.api_base`` configured
    in :func:`set_aicore_config`, not by rewriting the model name.
    """
    is_streaming = kwargs.get("stream", False)
    _assert_filtering_ready()
    try:
        result = litellm.completion(*args, **kwargs)
    except Exception as exc:
        # A rotated secret surfaces as AuthenticationError, as invalid_client
        # nested in an APIConnectionError, or as an AI Core 401. Retry once for
        # those only. The retry's own errors get the same filter-error
        # translation, and a second auth rejection is not retried again.
        if not _is_stale_credential(exc):
            _raise_translated(exc)
        _reload_reactive()
        try:
            result = litellm.completion(*args, **kwargs)
        except Exception as retry_exc:
            _raise_translated(retry_exc)

    if is_streaming and _output_filtering_active():
        return _FilteringStreamWrapper(result)
    return result


async def acompletion(*args: Any, **kwargs: Any) -> Any:
    """Async wrapper around :func:`litellm.acompletion`.

    Same credential-rotation and output-filter stream-wrapping semantics as
    :func:`completion`.
    Model strings are passed verbatim to LiteLLM in all routing modes.
    """
    is_streaming = kwargs.get("stream", False)
    _assert_filtering_ready()
    try:
        result = await litellm.acompletion(*args, **kwargs)
    except Exception as exc:
        # Same rules as completion(): one bounded retry for an auth
        # rejection, with filter-error translation on both attempts.
        if not _is_stale_credential(exc):
            _raise_translated(exc)
        _reload_reactive()
        try:
            result = await litellm.acompletion(*args, **kwargs)
        except Exception as retry_exc:
            _raise_translated(retry_exc)

    if is_streaming and _output_filtering_active():
        return _AsyncFilteringStreamWrapper(result)
    return result


__all__ = ["completion", "acompletion"]
