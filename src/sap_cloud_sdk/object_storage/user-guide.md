# Object Storage User Guide

Provides a simple and unified way to connect to Object Store services on SAP BTP. It abstracts configuration, authentication, and transport, making it easy to upload and download files without dealing with provider-specific details.

**Supported providers:** Amazon S3 (and S3-compatible services like MinIO), Azure Blob Storage, and Google Cloud Storage.

## Installation

```bash
uv add sap-cloud-sdk
```

See further information about installation in the [main documentation](../../../README.md#installation).

## Import

```python
from sap_cloud_sdk.object_storage import ObjectStoreClient, create_client
```

---

## Quick Start

```python
from sap_cloud_sdk.object_storage import create_client

client = create_client(instance="default")

client.put_object_from_bytes(
    name="hello.txt", data=b"Hello, World!", content_type="text/plain"
)

with client.get_object("hello.txt") as reader:
    print(reader.read().decode("utf-8"))

client.delete_object("hello.txt")
```

---

## Getting Started

Use `create_client()` with the logical instance name associated with your service binding.
When no configuration is supplied, it reads the binding, detects S3, Azure, or
GCS from its keys, and creates the matching client.

```python
from sap_cloud_sdk.object_storage import create_client

client = create_client(instance="default")
```

`instance` selects the instance-specific mounted secrets or environment variables.
It defaults to `"default"`. An explicit `config` takes precedence over `instance`.

### Explicit Configuration

Pass a public configuration type to bypass service-binding discovery:

```python
import os

from sap_cloud_sdk.object_storage import S3Config, create_client

client = create_client(
    config=S3Config(
        access_key_id=os.environ["OBJECT_STORE_ACCESS_KEY_ID"],
        secret_access_key=os.environ["OBJECT_STORE_SECRET_ACCESS_KEY"],
        bucket="my-bucket",
        host="localhost:9000",
        disable_ssl=True,  # Plain HTTP; (default is False)
    ),
)
```

S3 uses TLS by default. Set `S3Config.disable_ssl=True` for an HTTP-only local
endpoint. Supply credentials from secure application configuration.

For Azure Blob Storage and GCS, pass `AzureConfig` or `GcsConfig` respectively:

```python
import os

from sap_cloud_sdk.object_storage import AzureConfig, GcsConfig, create_client

azure_client = create_client(
    config=AzureConfig(
        container_name="my-container",
        container_uri="https://my-account.blob.core.windows.net/my-container",
        sas_token=os.environ["OBJECT_STORE_SAS_TOKEN"],
    ),
)

gcs_client = create_client(
    config=GcsConfig(
        base64_encoded_private_key_data=os.environ["OBJECT_STORE_GCS_KEY_BASE64"],
        project_id="my-project",
        bucket="my-bucket",
    ),
)
```

---

## Portable Interface

Every provider returns the same concrete `ObjectStoreClient` class.

Regardless of the detected provider, `create_client()` returns an
`ObjectStoreClient`. The following surface is guaranteed to behave the same
across S3, Azure, and GCS:

- The eight client methods (`put_object*`, `get_object`, `delete_object`,
  `list_objects`, `head_object`, `object_exists`).
- The `ObjectReader` returned by `get_object()` — `read()`, `read(size)`, and
  `close()`.
- The `ObjectMetadata` fields returned by `head_object()` and `list_objects()`.
- `delete_object()` is idempotent, and the exception hierarchy is shared.

Concrete provider clients are internal; do not import or depend on them.

---

## Uploading Objects

### From Bytes

```python
data = b"Hello, World!"
client.put_object_from_bytes(name="hello.txt", data=data, content_type="text/plain")
```

### From File

```python
client.put_object_from_file(
    name="document.pdf",
    file_path="/path/to/local/document.pdf",
    content_type="application/pdf",
)
```

### From Stream

```python
import io
import os

stream = io.BytesIO(b"Streamed content")
client.put_object(
    name="stream.txt",
    stream=stream,
    size=len(b"Streamed content"),
    content_type="text/plain",
)

with open("/path/to/file.txt", "rb") as file:
    client.put_object(
        name="uploaded.txt",
        stream=file,
        size=os.fstat(file.fileno()).st_size,
        content_type="text/plain",
    )
```

Stream uploads start at the current position. The caller owns a supplied stream.
A credential retry restores that position; streams that cannot be rewound are
not replayed. The SDK closes streams it creates for bytes or files.

---

## Retrieving and Inspecting Objects

### Get Object Content

`get_object()` returns an `ObjectReader`. Read its content with `read()` or
`read(size)`, then release it with `close()`:

```python
response = client.get_object("hello.txt")
try:
    content = response.read()
    text_content = content.decode("utf-8")
finally:
    response.close()
```

Use a context manager or call `close()` to release the reader. Closing is
idempotent; reading a closed reader raises `ValueError`. Credential rejection
can be retried while opening the download. Later read failures raise
`ObjectOperationError` without reopening or resuming it.

### Check Object Existence

```python
if client.object_exists("hello.txt"):
    print("File exists!")
else:
    print("File not found")
```

`object_exists()` returns `False` only when the object is genuinely absent.
Authorization or network failures raise `ObjectOperationError` rather than
reporting the object as missing.

### Get Object Metadata

```python
metadata = client.head_object("hello.txt")

print(f"Key: {metadata.key}")
print(f"Size: {metadata.size} bytes")
print(f"ETag: {metadata.etag}")
print(f"Last Modified: {metadata.last_modified}")
print(f"Storage Class: {metadata.storage_class}")
```

`storage_class` and `owner` are provider-dependent optional fields. ETags are
opaque values rather than portable content checksums.

### List Objects

```python
# An empty prefix lists all objects.
all_objects = client.list_objects(prefix="")

documents = client.list_objects(prefix="documents/")
for obj in documents:
    print(f"{obj.key} - {obj.size} bytes - {obj.last_modified}")
```

Listing includes nested keys on all providers. Pagination is handled internally,
and the returned list uses memory proportional to the object count.

---

## Deleting Objects

```python
client.delete_object("hello.txt")

# Deletion is idempotent: no error if the object does not exist.
client.delete_object("non-existent.txt")
```

---

## Multi-tenancy

- **Supported:** No (Object Storage does not enforce tenant isolation)
- **Authentication:** Other — provider credentials from a service binding or config
- **How to use:** Object Store uses static access-key or provider service
  credentials. Each service binding is scoped to one storage container or bucket.
  Applications must provision and select isolated storage and credentials for
  their tenants; object key prefixes alone do not enforce isolation.
- **Further reading:**
  [SAP Object Store Service — SAP Help Portal](https://help.sap.com/docs/object-store)

## Error Handling

The module exposes specific exceptions for configuration, client creation, and
object operations.

```python
from sap_cloud_sdk.object_storage import (
    ClientCreationError,
    ConfigError,
    ListObjectsError,
    ObjectNotFoundError,
    ObjectOperationError,
)

try:
    response = client.get_object("missing-file.txt")
    try:
        content = response.read()
    finally:
        response.close()
except ObjectNotFoundError:
    print("File not found")
except ObjectOperationError as error:
    print(f"Operation failed: {error}")

try:
    client = create_client(instance="default")
except ConfigError as error:
    print(f"Invalid or incomplete binding: {error}")
except ClientCreationError as error:
    print(f"Could not detect or create a client: {error}")

try:
    objects = client.list_objects(prefix="folder/")
except ListObjectsError as error:
    print(f"Failed to list objects: {error}")
```

---

`ConfigError` and `ClientCreationError` can also occur during credential refresh.
Handle these at the appropriate application boundary. Avoid exposing raw provider
exception causes, which may contain request details.

## Configuration

### Provider Detection and Binding Discovery

With no explicit `config`, `create_client()` detects the provider from binding
keys. The instance defaults to `"default"`. When both `instance` and `config`
are supplied, the explicit configuration takes precedence and the instance is
ignored. Detection is case-insensitive. Binding values are loaded in this order:

1. When `SERVICE_BINDING_ROOT` is set, the servicebinding.io flat path:
   `$SERVICE_BINDING_ROOT/objectstore/<field>`.
2. The legacy instance path: `$SERVICE_BINDING_ROOT/objectstore/{instance}/<field>`
   (or `/etc/secrets/appfnd/objectstore/{instance}/<field>` when
   `SERVICE_BINDING_ROOT` is unset).
3. Environment variables named
   `CLOUD_SDK_CFG_OBJECTSTORE_{INSTANCE}_{FIELD}`, with the instance and field
   uppercased and hyphens in the instance replaced by underscores.

The provider is inferred from the first source that contains a *complete*
provider signature; a source with only partial keys is skipped in favour of a
later, complete one. A binding whose keys match more than one provider is
rejected with `ClientCreationError`, since one binding must belong to exactly
one provider.

Credential loading and reloads use the shared Secret Resolver's fallback
policy: an incomplete or unreadable mount can fall back to a later source, and
resolved credentials are validated before use.

See the [Secret Resolver guide](../core/secret_resolver/user-guide.md) for the
general mounting conventions.

### Amazon S3 Configuration

**Required binding keys (mounted files or env vars):**
- `access_key_id` — S3 access key ID
- `secret_access_key` — S3 secret access key
- `bucket` — Bucket name
- `host` — S3-compatible endpoint (e.g. `s3.eu-central-1.amazonaws.com`)

**Environment variables** for instance `default`:

```bash
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_ACCESS_KEY_ID="your-access-key"
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_SECRET_ACCESS_KEY="your-secret-key"
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_BUCKET="your-bucket-name"
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_HOST="s3.eu-central-1.amazonaws.com"
```

Supported S3 endpoints: `s3.{region}.amazonaws.com`, MinIO (`localhost:9000`), or any S3-compatible service.

### Azure Blob Storage Configuration

**Required binding keys (mounted files or env vars):**
- `container_uri` — Full Azure container URI (e.g. `https://{account}.blob.core.windows.net/{container}`)
- `sas_token` — Shared Access Signature (SAS) token
- `container_name` — Azure container name

**Environment variables** for instance `default`:

```bash
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_CONTAINER_URI="https://mystorageaccount.blob.core.windows.net/my-container"
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_SAS_TOKEN="sp=racwdl&st=2024-01-01T00:00:00Z&..."
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_CONTAINER_NAME="my-container"
```

The URI must identify `container_name` and must not contain a query, fragment,
or embedded credentials. Supply the SAS separately.

### Google Cloud Storage Configuration

**Required binding keys (mounted files or env vars):**
- `base64EncodedPrivateKeyData` — Base64-encoded service account JSON (camelCase filename for mounted bindings)
- `projectId` — GCP project ID (camelCase filename for mounted bindings)
- `bucket` — Bucket name

**Environment variables** for instance `default`:

```bash
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_BASE64ENCODEDPRIVATEKEYDATA="..."
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_PROJECTID="my-gcp-project"
export CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_BUCKET="my-bucket"
```

The client uses the supplied service account and does not fall back to ambient
Application Default Credentials.
