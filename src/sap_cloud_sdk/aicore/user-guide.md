# AI Core User Guide

This module provides utilities to configure SAP AI Core credentials for use with AI frameworks like LiteLLM. It automatically loads credentials from mounted secrets or environment variables and sets them up for seamless integration with AI Core services.

## Installation

The AI Core module is part of the SAP Cloud SDK for Python and is automatically available when the SDK is installed.

## Import

```python
from sap_cloud_sdk.aicore import set_aicore_config
```

---

## Quick Start

### Basic Setup

Use `set_aicore_config()` to automatically load and configure AI Core credentials:

```python
from sap_cloud_sdk.aicore import set_aicore_config

# Load credentials and configure environment for AI Core
set_aicore_config()

# Now use LiteLLM with AI Core
from litellm import completion

response = completion(
    model="sap/gpt-4", messages=[{"role": "user", "content": "Hello!"}]
)
```

### Custom Instance

If you have multiple AI Core instances, specify the instance name:

```python
from sap_cloud_sdk.aicore import set_aicore_config

# Load credentials for a specific AI Core instance
set_aicore_config(instance_name="aicore-production")
```

---

## Routing Modes

`set_aicore_config()` detects which routing mode to activate based on environment variables.
**Agent code is identical in all three modes** — the deployer controls routing by choosing which
env vars to inject.

### Direct mode (default)

No extra env vars required. Credentials are loaded from the mounted K8s secret volume
(`/etc/secrets/appfnd/aicore/<instance>/`) or from `AICORE_*` environment variables.
This is the standard mode for agents deployed on BTP managed runtime.

```python
set_aicore_config()  # reads mounted secret or AICORE_* env vars
```

### Proxy mode (`AICORE_PROXY_URL`)

Set `AICORE_PROXY_URL` to route all LiteLLM calls through a LiteLLM-compatible proxy.
No AI Core credentials are written to the process environment — the proxy handles
authentication. Optionally set `AICORE_PROXY_API_KEY` for proxy-level auth.

```bash
# Injected by the deployer (e.g. K8s ConfigMap / Helm values)
AICORE_PROXY_URL=https://your-litellm-proxy.example.com
AICORE_PROXY_API_KEY=sk-...  # optional
```

```python
set_aicore_config()  # detects AICORE_PROXY_URL, sets litellm.api_base
# AICORE_CLIENT_SECRET is NOT written to env in this mode
```

Model strings (`sap/<model>`) are passed verbatim — no rewriting.

### Destination mode (`AICORE_DESTINATION_NAME`)

Set `AICORE_DESTINATION_NAME` to load AI Core credentials at startup from a BTP Destination
Service destination. The deployer only needs to inject Destination Service binding credentials;
the AI Core `client_secret` never needs to be in the K8s Secret directly.

```bash
AICORE_DESTINATION_NAME=aicore-destination  # name of the BTP destination
```

```python
set_aicore_config()  # calls Destination Service, writes AICORE_* env vars
```

The destination must use **OAuth2ClientCredentials** authentication with `clientId`,
`clientSecret`, and `tokenServiceURL` as destination configuration properties.

---

## Credential Rotation

BTP rotates AI Core service binding credentials automatically. The SDK handles
this transparently — **no pod restart and no extra code required beyond
`set_aicore_config()`**.

### Automatic self-heal (default)

When you call `set_aicore_config()` in direct mode, the SDK
installs a rotating hook on the LiteLLM SAP provider's token-creator factory.
On the next request after a rotation, the token creator re-reads the mounted
secret and mints with the new `client_secret` — so even a model, graph, or
agent object that was **already built** keeps working across rotations without
being recreated.

```python
from sap_cloud_sdk.aicore import set_aicore_config

set_aicore_config()  # that's it — rotation is handled automatically
```

Why this works where an env reload alone does not: the LiteLLM SAP config
captures its token creator once per instance and never re-reads the environment
afterwards. Reloading `os.environ` therefore cannot heal a model that is already
built; returning a *rotating* token creator from the factory does.

**How a rotation is detected.** The token creator re-reads the managed
credential when any of these happens:

| Signal | When it fires |
| --- | --- |
| Secret directory mtime change | Kubelet swaps a projected/secret volume (normal BTP rotation) |
| Periodic re-read (every 60 s) | Env-refreshed deployments, filesystems whose directory mtime does not move, a missed swap |
| `invalid_client` on the token mint | The cached credential is rejected while minting a token |
| HTTP 401 from AI Core on a request | A cached bearer token is no longer accepted (handled by the `completion` wrapper and the global patch) |

It rebuilds the token creator only when the credential changed. A 401 always
drops the cached tokens and retries once with a freshly minted token. A
credential that is still rejected after that raises, so it is never retried in
a loop. HTTP 403 is not retried: it means "not allowed", and a new token from
the same credential does not change that.

**One token per credential, not per request.** LiteLLM builds a new SAP config
on every `litellm.completion` call. The SDK shares one token creator per
credential generation, so requests reuse the cached bearer token instead of
minting a new OAuth token every time. A rotation replaces the cached creator.

**Token refresh buffer.** An AI Core token lives about one hour
(`expires_in` 3599 s). LiteLLM's default refresh buffer is 60 minutes, so with
that default every request would mint a new token. For the SDK-managed
credential path the SDK uses a 5-minute buffer instead: a token is reused until
5 minutes before it expires. Set `AICORE_TOKEN_EXPIRY_BUFFER_MINUTES` to change
it (a non-negative integer; an invalid value falls back to 5). A caller that
passes `expiry_buffer_minutes` explicitly keeps its own value, and calls with
explicit credentials keep LiteLLM's default.

**Environment kept in sync.** When a rotation is detected, `AICORE_*` in
`os.environ` is refreshed from the mounted secret, so code that reads the
environment directly does not keep the old secret.

**Coverage:** litellm, pydantic-ai, LangChain (`ChatLiteLLM`) and LangGraph —
they all route through the same SAP provider, so the single hook covers them.

**Call order.** Call `set_aicore_config()` once at startup, **before** you
build models, embeddings, agents or graphs. A LiteLLM embedding config resolves
its token creator when it is constructed, so an object built before the hook
is installed keeps the provider's original, non-rotating token creator.

**Requirements and limits:**

- The new secret must be **readable in-process** — a projected secret volume
  (atomic symlink swap) or a refreshed env var. `subPath` mounts and env-only
  deployments are not updatable in place and still need a restart.
- **Keep the old binding valid while the new one propagates.** The kubelet
  needs up to about a minute (its sync period plus the cache TTL) to update a
  mounted secret. If the BTP Service Operator deletes the old binding before
  that, requests fail until the new secret arrives. Keep
  `credentialsRotationPolicy.rotatedBindingTTL` well above that delay (the
  default `24h` is fine).
- Covers **client-secret rotation of the same binding**. `base_url` /
  `resource_group` are treated as stable; switching to a different destination
  is a reconfiguration, not a rotation.
- **One managed instance per process.** The hook follows the instance name of
  the last `set_aicore_config()` call. A process that talks to two AI Core
  instances should pass explicit credentials for the second one.
- **One token request at a time.** When a token must be minted, concurrent
  requests wait for that single mint instead of each calling the token
  endpoint. If the endpoint hangs, they wait up to the HTTP timeout (30 s by
  default) and then fail.
- Calls that pass an explicit `service_key` or explicit credential overrides
  (or set `AICORE_SERVICE_KEY` / `litellm.sap_service_key`) are left untouched —
  the SDK only manages its own credential path.
- **Direct mode only.** In destination mode (`AICORE_DESTINATION_NAME`) the
  credentials come from the Destination Service, and in proxy mode
  (`AICORE_PROXY_URL`) no AI Core credential is used, so the hook is not
  installed. Restart the pod to pick up a rotated destination secret.
- **Transparent TLS** (`AICORE_TRANSPARENT_TLS=true`): the hook defers to the
  provider so the token request carries only `client_id`, even if a
  `clientsecret` file is still mounted.
- The hook fails closed: if `client_id` or `client_secret` is empty, it uses
  the provider's original factory instead of building a managed token creator.

### Optional backstops

You do not need any of these for rotation: `set_aicore_config()` alone is
enough. What each one still adds:

| API | Needed? | What it adds |
| --- | --- | --- |
| `completion()` / `acompletion()` | Optional | Retry once after an AI Core 401 on a cached token |
| `patch_litellm_for_credential_rotation()` | Optional | The same 401 retry for code that calls `litellm.completion` directly (for example LangChain `ChatLiteLLM`) |
| `watch_aicore_config()` | No | Nothing for rotation (the hook already re-reads the secret and refreshes `os.environ`). Kept for backward compatibility |

Agents that already call `watch_aicore_config()` or
`patch_litellm_for_credential_rotation()` keep working. Removing those calls
is safe.

**Reactive reload (completion wrapper).** `sap_cloud_sdk.aicore.completion` /
`acompletion` catch a stale-credential rejection — `AuthenticationError`, the
nested `APIConnectionError`/`invalid_client` seen in production, and an AI Core
HTTP 401 (which the SAP provider wraps in an `APIConnectionError`). They reload
via `set_aicore_config()`, drop every cached bearer token, and retry once.

```python
from sap_cloud_sdk.aicore import completion, set_aicore_config

set_aicore_config()
response = completion(model="sap/anthropic--claude-4.5-sonnet", messages=[...])
```

**Proactive watcher (legacy).** `watch_aicore_config()` starts a daemon thread
that polls the mounted secret directory and reloads `os.environ` on mtime
change. The rotation hook already does this, so new agents should not add it.
Pass a `stop_event` to stop it cleanly.

```python
import threading
from sap_cloud_sdk.aicore import set_aicore_config, watch_aicore_config

_stop = threading.Event()
set_aicore_config()
watch_aicore_config(stop_event=_stop)
# at shutdown: _stop.set()
```

**Global litellm patch.** `patch_litellm_for_credential_rotation()` wraps
`litellm.completion` / `acompletion` for every caller in the process, with the
same retry rules as the completion wrapper. Use it when your framework calls
`litellm.completion` directly (for example LangChain `ChatLiteLLM`), so an AI
Core 401 on a cached token also heals there. Idempotent; call once at startup.

```python
from sap_cloud_sdk.aicore import (
    set_aicore_config,
    patch_litellm_for_credential_rotation,
)

set_aicore_config()
patch_litellm_for_credential_rotation()
```

---

## What It Does

The `set_aicore_config()` function:

1. **Loads credentials** from mounted secrets (Kubernetes) or environment variables
2. **Configures environment variables** for LiteLLM to use AI Core
3. **Normalizes URLs** by adding required suffixes (`/oauth/token` for auth, `/v2` for base URL)
4. **Sets resource group** (defaults to "default" if not specified)
5. **Activates content filtering** — Azure Content Safety + prompt shield enabled by default *(new in 0.32.0)*

---

## Content Filtering (enabled by default from 0.32.0)

`set_aicore_config()` automatically activates content filtering for all `sap/*`
model calls. No additional code is required. Filtering applies Azure Content
Safety to input and output plus Prompt Shield (jailbreak + indirect injection
detection) on input.

### Default policy

| Category | Default | Meaning |
|---|---|---|
| Hate | `Severity.MEDIUM` (4) | Block medium+ severity |
| Violence | `Severity.MEDIUM` (4) | Block medium+ severity |
| Sexual | `Severity.MEDIUM` (4) | Block medium+ severity |
| Self-harm | `Severity.MEDIUM` (4) | Block medium+ severity |
| Prompt shield | enabled | Block jailbreak + indirect injection attempts (input-only) |

Severity scale: `Severity.STRICT` (0, block any detected content), `Severity.LOW` (2),
`Severity.MEDIUM` (4, default), `Severity.OFF` (6, disabled).

### Override via environment variables

Set these **before** calling `set_aicore_config()`:

| Variable | Default | Description |
|---|---|---|
| `AICORE_FILTER_ENABLED` | `true` | Set `false` to disable filtering entirely |
| `AICORE_FILTER_DIRECTIONS` | `input,output` | Comma-list: `input`, `output`, or both |
| `AICORE_FILTER_HATE` | `4` | Azure severity threshold (0/2/4/6) |
| `AICORE_FILTER_VIOLENCE` | `4` | Azure severity threshold |
| `AICORE_FILTER_SEXUAL` | `4` | Azure severity threshold |
| `AICORE_FILTER_SELF_HARM` | `4` | Azure severity threshold |
| `AICORE_FILTER_PROMPT_SHIELD` | `true` | Enable/disable prompt shield |
| `AICORE_FILTER_STRICT` | `false` | Fail-closed mode — raise instead of sending an unfiltered request |

Example — strict self-harm and violence:

```bash
AICORE_FILTER_SELF_HARM=0
AICORE_FILTER_VIOLENCE=0
```

### Override programmatically

Build a `ContentFiltering` and pass it to `set_filtering()`:

```python
from sap_cloud_sdk.aicore import (
    AzureContentFilter,
    ContentFiltering,
    InputFiltering,
    OutputFiltering,
    Severity,
    set_filtering,
)

set_filtering(
    ContentFiltering(
        input_filtering=InputFiltering(
            filters=[
                AzureContentFilter(
                    hate=Severity.STRICT,
                    violence=Severity.STRICT,
                    sexual=Severity.STRICT,
                    self_harm=Severity.STRICT,
                    prompt_shield=True,
                ),
            ]
        ),
        output_filtering=OutputFiltering(
            filters=[
                AzureContentFilter(
                    hate=Severity.MEDIUM,
                    violence=Severity.MEDIUM,
                    sexual=Severity.MEDIUM,
                    self_harm=Severity.MEDIUM,
                ),
            ]
        ),
    )
)
```

To re-apply env-based config (e.g. after changing `AICORE_FILTER_*`):

```python
set_filtering()
```

The `ContentFiltering` class mirrors the shape used by
`generative-ai-hub-sdk` (`ContentFiltering` / `InputFiltering` /
`OutputFiltering`) so call-site code migrates by changing the threshold
enum from `AzureThreshold` to `Severity` and the import paths.

### Multiple filter providers

A direction can stack multiple filters. The server applies them in order;
the first to reject wins.

```python
from sap_cloud_sdk.aicore import (
    AzureContentFilter,
    ContentFiltering,
    InputFiltering,
    LlamaGuard38bFilter,
    set_filtering,
)

set_filtering(
    ContentFiltering(
        input_filtering=InputFiltering(
            filters=[
                AzureContentFilter(prompt_shield=True),
                LlamaGuard38bFilter(hate=True, violent_crimes=True),
            ]
        ),
    )
)
```

`LlamaGuard38bFilter` takes 14 boolean category toggles (`hate`,
`violent_crimes`, `sex_crimes`, `self_harm`, etc.). All default to
`False`; set a category to `True` to block matching content. The
implementation follows the SAP AI Core orchestration v2 spec for
`llama_guard_3_8b` and is wire-format-equivalent to the
`generative-ai-hub-sdk` reference. Live coverage in this SDK validates
the `AzureContentFilter` path; LlamaGuard is validated by unit tests
against the documented wire format.

### Disable filtering

To turn filtering off at runtime, call `disable_filtering()`:

```python
from sap_cloud_sdk.aicore import disable_filtering

disable_filtering()
```

Or disable entirely via env (before `set_aicore_config()`):

```bash
AICORE_FILTER_ENABLED=false
```

### Strict (fail-closed) mode

By default, if a request would be sent without a content filter — because
filtering was never configured, or because the active configuration is empty —
the SDK emits a `logging.WARNING` and sends the request **unfiltered**. This
fail-open behaviour keeps calls working, but a silently-disabled filter can go
unnoticed.

Enable **strict mode** to fail closed instead: the SDK raises
`ContentFilteringNotConfiguredError` rather than sending an unfiltered body.

```python
from sap_cloud_sdk.aicore import set_filtering

set_filtering(my_config, strict=True)  # programmatic
```

```bash
AICORE_FILTER_STRICT=true    # or via env, before set_aicore_config()
```

The `strict=` argument takes precedence over `AICORE_FILTER_STRICT`; when it is
omitted (or `None`), the env var decides (default `false`). `disable_filtering()`
is an explicit opt-out and always clears strict mode. The strict guard covers
both calling `completion()` before any filtering setup and an empty
`ContentFiltering()` config.

### Handle blocked requests

Use `sap_cloud_sdk.aicore.completion` (or `acompletion` for the async path)
instead of importing `completion` directly from LiteLLM. The wrappers
normalise filter rejections so callers only have to catch a single
exception type:

```python
from sap_cloud_sdk.aicore import ContentFilteredError, completion

try:
    response = completion(
        model="sap/anthropic--claude-4.5-sonnet",
        messages=[{"role": "user", "content": "Hello!"}],
    )
except ContentFilteredError as e:
    # e.direction: "input" or "output"
    # e.details:   severity scores (safe to log — does not contain the prompt)
    # e.request_id: for debugging
    return "Your request was blocked by content safety policy."
```

The wrapper forwards every argument verbatim to `litellm.completion`,
including `stream=True`. Both input and output filtering work with streaming —
filter rejections surface as `ContentFilteredError` regardless. See the
[Streaming Responses](#streaming-responses) section for details.

All other exceptions surface unchanged.

`ContentFilteredError` exposes three attributes — `direction`, `details`,
`request_id`. The `details` field contains severity scalars from the server,
**not** the original prompt or completion content. Safe to log.

### Migration from prior versions

If your agent previously imported from `sap_cloud_sdk.orchestration` (an
in-flight name during 0.32 development) or used the keyword form
`set_filtering(hate=...)`, update to:

```python
# Before (orchestration namespace, kwarg form):
from sap_cloud_sdk.orchestration import set_filtering, ContentFilteredError

set_filtering(hate=0, violence=0)

# After (aicore namespace with class API):
from sap_cloud_sdk.aicore import (
    AzureContentFilter,
    ContentFiltering,
    InputFiltering,
    Severity,
    ContentFilteredError,
    set_filtering,
)

set_filtering(
    ContentFiltering(
        input_filtering=InputFiltering(
            filters=[
                AzureContentFilter(hate=Severity.STRICT, violence=Severity.STRICT),
            ]
        ),
    )
)
```

Env vars also renamed: `ORCH_FILTER_*` → `AICORE_FILTER_*`. The
`set_filtering(enabled=False)` form was replaced by `disable_filtering()`.

---

### Credentials Loaded

The function loads and configures these credentials:

- **AICORE_CLIENT_ID** - OAuth2 client ID for authentication
- **AICORE_CLIENT_SECRET** - OAuth2 client secret
- **AICORE_AUTH_URL** - Authentication endpoint (auto-appends `/oauth/token` if needed)
- **AICORE_BASE_URL** - AI Core service base URL (auto-appends `/v2` if needed)
- **AICORE_RESOURCE_GROUP** - Resource group name (defaults to "default")

---

## Usage with LiteLLM

After calling `set_aicore_config()`, LiteLLM automatically uses the configured AI Core credentials:

```python
from sap_cloud_sdk.aicore import set_aicore_config
from litellm import completion

# Configure AI Core
set_aicore_config()

# Use AI Core models through LiteLLM
response = completion(
    model="sap/gpt-4",
    messages=[
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "What is SAP AI Core?"},
    ],
)

print(response.choices[0].message.content)
```

### Streaming Responses

`stream=True` is fully supported, including when output filtering is active.
When the server rejects a streamed response via an in-stream filter event, the
SDK raises `ContentFilteredError(direction="output")` from inside the iterator
— the same exception type used for buffered (non-streaming) rejections.

**Important:** this translation only applies when you use
`sap_cloud_sdk.aicore.completion` / `acompletion`. If agent frameworks such as
`ChatLiteLLM` or LangGraph call `litellm.completion` directly, mid-stream
output-filter rejections surface as a raw `ValueError` from the iterator.

```python
from sap_cloud_sdk.aicore import ContentFilteredError, completion, set_aicore_config

set_aicore_config()

try:
    response = completion(
        model="sap/gpt-4",
        messages=[{"role": "user", "content": "Tell me a story"}],
        stream=True,
    )

    for chunk in response:
        if chunk.choices[0].delta.content:
            print(chunk.choices[0].delta.content, end="")
except ContentFilteredError as e:
    print(f"Blocked ({e.direction}): {e.details}")
```

### Using Different Models

```python
from sap_cloud_sdk.aicore import set_aicore_config
from litellm import completion, embedding

set_aicore_config()

# Chat completion
chat_response = completion(
    model="sap/gpt-4", messages=[{"role": "user", "content": "Hello!"}]
)

# Text embeddings
embedding_response = embedding(
    model="sap/text-embedding-ada-002", input=["Hello world", "How are you?"]
)
```

---

## Complete Example

```python
from sap_cloud_sdk.aicore import set_aicore_config
from litellm import completion
import logging

# Configure logging to see credential loading messages
logging.basicConfig(level=logging.INFO)

# Load and configure AI Core credentials
try:
    set_aicore_config(instance_name="aicore-instance")
    print("AI Core configuration successful")
except Exception as e:
    print(f"Failed to configure AI Core: {e}")
    exit(1)

# Use AI Core through LiteLLM
try:
    response = completion(
        model="sap/gpt-4",
        messages=[
            {"role": "system", "content": "You are a helpful AI assistant."},
            {"role": "user", "content": "Explain SAP AI Core in one sentence."},
        ],
        temperature=0.7,
        max_tokens=100,
    )

    print(f"Response: {response.choices[0].message.content}")

except Exception as e:
    print(f"AI Core request failed: {e}")
```

---

## Logging

The module uses Python's standard logging to provide visibility into the credential loading process:

```python
import logging
from sap_cloud_sdk.aicore import set_aicore_config

# Enable INFO logging to see which credentials were loaded
logging.basicConfig(level=logging.INFO)

set_aicore_config()
# Logs will show:
# INFO:sap_cloud_sdk.aicore:Loaded AICORE_CLIENT_ID from file: /etc/secrets/appfnd/aicore/aicore-instance/clientid
# INFO:sap_cloud_sdk.aicore:Loaded AICORE_CLIENT_SECRET from file: /etc/secrets/appfnd/aicore/aicore-instance/clientsecret
# etc.
```

---

## Multi-tenancy

- **Supported:** No
- **Authentication:** XSUAA (written to litellm environment variables)
- **How to use:** Not supported. This module is a process-level bootstrap that writes XSUAA credentials to environment variables consumed by litellm. Multi-tenant routing is out of scope at this layer.
- **Further reading:**
  - [SAP AI Core — SAP Help Portal](https://help.sap.com/docs/sap-ai-core)

## Error Handling

Always handle potential configuration errors:

```python
from sap_cloud_sdk.aicore import set_aicore_config
import logging

logging.basicConfig(level=logging.WARNING)

try:
    set_aicore_config()
except Exception as e:
    logging.error(f"Failed to configure AI Core: {e}")
    # Handle the error appropriately
    # - Use default/fallback configuration
    # - Notify monitoring system
    # - Exit gracefully
```

---

## Best Practices

1. **Call once at startup**: Configure AI Core credentials once at application startup, before making any LiteLLM calls

2. **Use instance names**: When deploying to multiple environments, use descriptive instance names:
   ```python
   set_aicore_config(instance_name="aicore-prod")
   ```

3. **Enable logging**: Use logging to troubleshoot credential loading issues:
   ```python
   logging.basicConfig(level=logging.INFO)
   ```

4. **Handle errors gracefully**: Wrap configuration in try-except to handle missing credentials:
   ```python
   try:
       set_aicore_config()
   except Exception as e:
       # Fallback or exit
       pass
   ```

5. **Keep secrets secure**: Never hardcode credentials; always use mounted secrets or environment variables

---

## Troubleshooting

### Credentials Not Found

If you see warnings about missing credentials:

```
WARNING:sap_cloud_sdk.aicore:No value found for AICORE_CLIENT_ID, using default
```

**Solution**: Ensure either:
- Mounted secrets exist at `/etc/secrets/appfnd/aicore/{instance_name}/`
- Environment variables are set with the correct naming pattern

### Authentication Errors

If LiteLLM fails with authentication errors:

1. **Check credentials are loaded**: Enable INFO logging to verify credentials were found
2. **Verify URLs**: Ensure AICORE_AUTH_URL and AICORE_BASE_URL are correct
3. **Check resource group**: Verify AICORE_RESOURCE_GROUP matches your AI Core setup

### Wrong Instance

If credentials from the wrong instance are loaded:

```python
# Explicitly specify the correct instance name
set_aicore_config(instance_name="correct-instance-name")
```

---

## Integration with Telemetry

The AI Core configuration function includes built-in telemetry support using the SDK's telemetry module. All calls to `set_aicore_config()` are automatically tracked with metrics.

To enable telemetry tracking:

```python
from sap_cloud_sdk.core.telemetry import auto_instrument
from sap_cloud_sdk.aicore import set_aicore_config

# Enable auto-instrumentation
auto_instrument()

# Configuration calls are now tracked
set_aicore_config()
```

---

## Configuration

### Service Binding

- **Mount path**: `$SERVICE_BINDING_ROOT/aicore/{instance}/` (defaults to `/etc/secrets/appfnd/aicore/{instance}/`)
- **Required Keys**: `clientid`, `clientsecret`, `url` (auth server), `serviceurls` (JSON with `AI_API_URL`)
- **Env var fallback**: `CLOUD_SDK_CFG_AICORE_{INSTANCE}_{FIELD}` (uppercased, hyphens in instance replaced with `_`)

> **Note:** `SERVICE_BINDING_ROOT` defaults to `/etc/secrets/appfnd` when not set. See the [Secret Resolver guide](../core/secret_resolver/user-guide.md) for details.

#### Mounted Secrets (Kubernetes)

```
$SERVICE_BINDING_ROOT/aicore/{instance}/
├── clientid              # OAuth2 client ID
├── clientsecret          # OAuth2 client secret
├── url                   # Authentication server URL
└── serviceurls           # JSON file with AI_API_URL field
```

#### Environment Variables

```bash
# Authentication credentials
export AICORE_CLIENT_ID="your-client-id"
export AICORE_CLIENT_SECRET="your-client-secret"

# Service endpoints
export AICORE_AUTH_URL="https://your-subdomain.authentication.eu10.hana.ondemand.com/oauth/token"
export AICORE_BASE_URL="https://aicore.example.com"

# Optional: Resource group (defaults to "default")
export AICORE_RESOURCE_GROUP="my-resource-group"
```

#### ServiceURLs JSON Schema

The `serviceurls` file must contain:

```json
{
  "AI_API_URL": "https://aicore.example.com"
}
```

#### URL Normalization

This module automatically normalizes URLs to ensure compatibility:

##### Authentication URL
- **Input**: `https://subdomain.authentication.region.hana.ondemand.com`
- **Output**: `https://subdomain.authentication.region.hana.ondemand.com/oauth/token`

##### Base URL
- **Input**: `https://api.ai.prod.region.aws.ml.hana.ondemand.com`
- **Output**: `https://api.ai.prod.region.aws.ml.hana.ondemand.com/v2`

---

## Notes

- The `set_aicore_config()` function sets environment variables that persist for the lifetime of the Python process
- If you need to switch between multiple AI Core instances at runtime, call `set_aicore_config()` with different instance names
- The function is safe to call multiple times; subsequent calls will overwrite the environment variables
- Resource group defaults to "default" if not specified in secrets or environment variables
