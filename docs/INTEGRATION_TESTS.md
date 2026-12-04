# Integration Tests

This document describes how to run integration tests for the Cloud SDK for Python.

## Overview

Integration tests verify that the SDK modules work correctly with real external services. They use actual dependencies to validate end-to-end functionality.

## Prerequisites

### Required Tools

- **Python 3.11+**: Required for running the tests
- **uv**: Package manager for dependency management

### Install Dependencies

```bash
# Install all dependencies including test dependencies
uv sync --all-extras
```

## Configuration

### Environment Variables

Integration tests require specific environment variables to be configured. These are managed through the `.env_integration_tests` file in the project root.

### ADMS Integration Tests

For ADMS (Advanced Document Management Service) integration tests, configure the following variables in `.env_integration_tests`:

```bash
# ADMS Configuration
CLOUD_SDK_CFG_ADMS_DEFAULT_URL=https://your-tenant.accounts.ondemand.com
CLOUD_SDK_CFG_ADMS_DEFAULT_URI=https://your-adm-instance.cfapps.eu20.hana.ondemand.com
CLOUD_SDK_CFG_ADMS_DEFAULT_CLIENTID=your-ias-client-id
CLOUD_SDK_CFG_ADMS_DEFAULT_CLIENTSECRET=your-ias-client-secret
CLOUD_SDK_CFG_ADMS_DEFAULT_RESOURCE=urn:sap:identity:application:provider:name:your-app
```

`CLOUD_SDK_CFG_ADMS_DEFAULT_URI` points the tests at the target ADM service. The other `CLOUD_SDK_CFG_ADMS_DEFAULT_*` variables hold the IAS service-binding credentials used by the SDK to fetch Bearer tokens. Tests are skipped automatically when any of these are missing.

### Agent Gateway Integration Tests

Agent Gateway integration tests use the LoB agent flow via the Destination Service. Configure the following variables in `.env_integration_tests`:

```bash
# Destination Service (required by the LoB agent flow)
CLOUD_SDK_CFG_DESTINATION_DEFAULT_CLIENTID=your-destination-client-id-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_CLIENTSECRET=your-destination-client-secret-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_URL=https://your-destination-auth-url-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_URI=https://your-destination-configuration-uri-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_IDENTITYZONE=your-identity-zone-here

# Landscape suffix used to resolve the IAS destination name
CLOUD_SDK_CFG_AGW_DEFAULT_LANDSCAPE=your-landscape-here

# Tenant subdomain for multi-tenant lookup
CLOUD_SDK_CFG_AGW_DEFAULT_TENANT_SUBDOMAIN=your-tenant-subdomain-here

# User JWT for token exchange scenarios (get_user_auth)
# If not set, user auth scenarios are automatically skipped
CLOUD_SDK_CFG_AGW_DEFAULT_USER_TOKEN=your-user-jwt-here

# Name of a MCP tool available in your environment
CLOUD_SDK_CFG_AGW_DEFAULT_SAMPLE_MCP_TOOL=your-sample-mcp-tool-name-here
```

### Agent Memory Integration Tests

For Agent Memory integration tests, configure the following variables in `.env_integration_tests`:

```bash
# Agent Memory Configuration
CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_APPLICATION_URL=https://your-agent-memory-api-url
CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_UAA='{"url":"https://your-auth-url","clientid":"your-client-id","clientsecret":"your-client-secret"}'

## For the multi-tenant scenarios, set the subscriber tenant subdomain. When not set, those scenarios are automatically skipped
CLOUD_SDK_CFG_HANA_AGENT_MEMORY_DEFAULT_SUBSCRIBER_TENANT=your-subscriber-tenant-subdomain-here
```

### AuditLog Integration Tests

For AuditLog integration tests, configure the following variables in `.env_integration_tests`:

```bash
# AuditLog Configuration
CLOUD_SDK_CFG_AUDITLOG_DEFAULT_URL=https://your-auditlog-api-url-here
CLOUD_SDK_CFG_AUDITLOG_DEFAULT_UAA='{"url":"https://your-auth-url","clientid":"your-client-id","clientsecret":"your-client-secret"}'
```

**Note**: AuditLog integration tests are cloud-only and require real SAP Audit Log Service credentials. The secret resolver automatically loads configuration from `/etc/secrets/appfnd` or environment variables - no manual configuration parsing needed in test code.

### Data Anonymization Integration Tests

For Data Anonymization integration tests, configure the following variables in `.env_integration_tests`:

```bash
# Data Anonymization Configuration
CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_URL=https://your-data-anonymization-api-url-here
CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_CERT=your-base64-encoded-client-certificate-pem
CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_KEY=your-base64-encoded-client-private-key-pem
```

`CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_CERT` and `CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_KEY` must contain the base64-encoded PEM content, not filesystem paths.

If the certificate is managed through BTP Destination service, you can use a destination instead of inline certificate values:

```bash
CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_URL=https://your-data-anonymization-api-url-here
CLOUD_SDK_CFG_DATA_ANONYMIZATION_DEFAULT_DESTINATION_NAME=your-client-certificate-destination-name
```

The destination must be configured with `ClientCertificateAuthentication` and reference a certificate bundle containing the client certificate and private key.

### Destination Integration Tests

For Destination integration tests, configure the following variables in `.env_integration_tests`:

```bash
# Destination Configuration
CLOUD_SDK_CFG_DESTINATION_DEFAULT_CLIENTID=your-destination-client-id-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_CLIENTSECRET=your-destination-client-secret-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_URL=https://your-destination-auth-url-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_URI=https://your-destination-configuration-uri-here
CLOUD_SDK_CFG_DESTINATION_DEFAULT_IDENTITYZONE=your-identity-zone-here

# Optional: subscriber tenant subdomain for multi-tenant scenarios
# When set, scenarios using SUBSCRIBER_FIRST, SUBSCRIBER_ONLY, and PROVIDER_FIRST are executed.
# When not set, those scenarios are automatically skipped.
CLOUD_SDK_CFG_DESTINATION_DEFAULT_TENANT_SUBDOMAIN=your-subscriber-tenant-subdomain-here
```

### DMS Integration Tests

For DMS (Document Management Service) integration tests, configure the following variables in `.env_integration_tests`:

```bash
# DMS Configuration
CLOUD_SDK_CFG_SDM_DEFAULT_URI=https://your-sdm-api-uri-here
CLOUD_SDK_CFG_SDM_DEFAULT_UAA='{"url":"https://your-auth-url","clientid":"your-client-id","clientsecret":"your-client-secret","identityzone":"your-identity-zone"}'
```

**Note**: The test fixture automatically onboards test repositories (standard and version-enabled) at session start and cleans them up on teardown. No pre-existing repositories are required.

### DPI NG Consent Integration Tests

For DPI NG Consent integration tests, configure the following variables in `.env_integration_tests`:

```bash
# DPI NG Consent Configuration - use the shared base URL (applies to all DPI NG sub-services)
CLOUD_SDK_CFG_DPI_NG_DEFAULT_BASE_URL=https://your-dpi-ng-service-host
```

Authentication is configurable via one of three methods:

**Option A - Static Bearer Token**

```bash
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_BEARER_TOKEN=your-bearer-token-here
```

**Option B - OAuth 2.0 Client Credentials**

```bash
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_TOKEN_URL=https://your-auth-host/oauth/token
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_CLIENT_ID=your-client-id
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_CLIENT_SECRET=your-client-secret
```

**Option C - Mutual TLS (mTLS)**

```bash
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_CERT_FILE=/path/to/client.crt
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_KEY_FILE=/path/to/client.key
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_CA_FILE=/path/to/ca.crt   # optional
CLOUD_SDK_CFG_DPI_NG_CONSENT_DEFAULT_TENANT_ID=your-tenant-id-here
```

Tests are skipped automatically when `CLOUD_SDK_CFG_DPI_NG_DEFAULT_BASE_URL` or all auth variables are missing.

### ObjectStore Integration Tests

The legacy `objectstore` module is S3-only. Configure the following variables in `.env_integration_tests`:

```bash
# ObjectStore Configuration
CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_HOST=your-host-here
CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_ACCESS_KEY_ID=your-access-key-id-here
CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_SECRET_ACCESS_KEY=your-secret-access-key-here
CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_BUCKET=your-bucket-here
CLOUD_SDK_CFG_OBJECTSTORE_DEFAULT_SSL_ENABLED=false
```

### Object Storage (Multi-provider) Integration Tests

The `object_storage` module exposes one portable client across S3, Azure Blob Storage, and GCS. Each provider is a separate binding instance under the shared `OBJECTSTORE` module prefix. Configure any subset in `.env_integration_tests`:

```bash
# Object Storage Configuration
# S3 reuses the OBJECTSTORE_DEFAULT fields above.

# Azure Blob Storage
CLOUD_SDK_CFG_OBJECTSTORE_AZURE_CONTAINER_NAME=your-container-name-here
CLOUD_SDK_CFG_OBJECTSTORE_AZURE_CONTAINER_URI=https://your-account.blob.core.windows.net/your-container
CLOUD_SDK_CFG_OBJECTSTORE_AZURE_SAS_TOKEN=your-sas-token-here

# Google Cloud Storage
CLOUD_SDK_CFG_OBJECTSTORE_GCS_BASE64ENCODEDPRIVATEKEYDATA=your-base64-service-account-json-here
CLOUD_SDK_CFG_OBJECTSTORE_GCS_PROJECTID=your-project-id-here
CLOUD_SDK_CFG_OBJECTSTORE_GCS_BUCKET=your-bucket-name-here
```

Each provider is skipped independently when its variables are missing.

## CI Behavior

Integration tests run automatically in CI under three different contexts with different scopes:

| Context | Trigger | Scope |
|---|---|---|
| Pull request | changes to `src/**` or `tests/**` | Affected modules only |
| Push to `main` | any push | All modules |
| Release workflow | draft release published | All modules |

### Scope detection on pull requests

On PRs, the `Detect test scope` job compares the changed files against the base branch and runs only the integration tests for affected modules. Some changes always trigger a full run regardless of which module changed:

- `pyproject.toml` or `uv.lock`
- anything under `src/sap_cloud_sdk/core/` or `tests/core/`

If none of the above are touched and no module-specific files changed, the integration test job is skipped entirely.

### Skipping integration tests on release

If you need to publish a release without running the integration test suite (e.g. a docs-only release or when a known flaky test is blocking), add the text `skip-integration-tests` anywhere in the draft release body before publishing it.

---

## Running Integration Tests

```bash
# Run all integration tests
uv run pytest tests/ -m integration -v

# Run specific module integration tests
uv run pytest tests/adms/integration/ -v
uv run pytest tests/agentgateway/integration/ -v
uv run pytest tests/agent_memory/integration/ -v
uv run pytest tests/core/integration/auditlog -v
uv run pytest tests/core/integration/data_anonymization -v
uv run pytest tests/destination/integration/ -v
uv run pytest tests/dms/integration/ -v
uv run pytest tests/dpi_ng/integration/consent/ -v
uv run pytest tests/objectstore/integration/ -v
uv run pytest tests/object_storage/integration/ -v
```

### BDD Scenarios

Tests are written in Gherkin format for readability:

```gherkin
Scenario: Upload object from bytes
  Given I have test content as bytes "Hello, Object Store!"
  And I have an object named "test-file.txt"
  When I upload the object from bytes with content type "text/plain"
  Then the upload should be successful
  And the object should exist in the store
```
