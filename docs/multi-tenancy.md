# Multi-Tenancy Guide

Host a single Google Workspace MCP server instance that serves users across multiple organizations, where each tenant manages their own OAuth credentials and Google Workspace access.

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [How It Works](#how-it-works)
- [Configuration](#configuration)
- [OAuth Client Credentials Explained](#oauth-client-credentials-explained)
- [Upstream Proxy Requirements](#upstream-proxy-requirements)
- [Tenant Isolation](#tenant-isolation)
- [Known Gaps and Recommendations](#known-gaps-and-recommendations)
- [Deployment](#deployment)
- [FAQ](#faq)

---

## Overview

In a multi-tenant deployment, one MCP server process handles requests from users across many organizations. Each tenant brings their own Google OAuth tokens — the server never manages OAuth client registrations, consent screens, or token issuance on behalf of tenants.

This is achieved through **External OAuth Provider mode**, where:

- Each tenant operates their own Google OAuth application in their own Google Cloud project
- An upstream proxy (your responsibility) obtains access tokens on behalf of users
- The MCP server receives bearer tokens, validates them against Google, and makes API calls using the user's own token
- No tenant-specific configuration exists on the server — it's fully stateless

This means tenants retain full control over their OAuth scopes, consent screens, and API quotas, while you operate a single shared MCP integration.

---

## Architecture

```
┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  Tenant A's  │  │  Tenant B's  │  │  Tenant C's  │
│  OAuth App   │  │  OAuth App   │  │  OAuth App   │
│  (their GCP  │  │  (their GCP  │  │  (their GCP  │
│   project)   │  │   project)   │  │   project)   │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                 │                 │
       │  access tokens  │                 │
       ▼                 ▼                 ▼
┌─────────────────────────────────────────────────┐
│              Your Upstream Proxy                 │
│                                                  │
│  - Manages per-tenant OAuth apps                 │
│  - Handles token acquisition and refresh         │
│  - Forwards bearer tokens to MCP server          │
└────────────────────┬────────────────────────────┘
                     │  Authorization: Bearer ya29.xxx
                     ▼
┌─────────────────────────────────────────────────┐
│           Google Workspace MCP Server            │
│                                                  │
│  MCP_ENABLE_OAUTH21=true                         │
│  EXTERNAL_OAUTH21_PROVIDER=true                  │
│  WORKSPACE_MCP_STATELESS_MODE=true               │
│                                                  │
│  - Validates token via Google userinfo API        │
│  - Creates per-request Google API client          │
│  - Tears down client after each request           │
│  - No tenant state stored                         │
└────────────────────┬────────────────────────────┘
                     │  API calls using user's token
                     ▼
┌─────────────────────────────────────────────────┐
│              Google Workspace APIs               │
│  (Gmail, Drive, Calendar, Docs, Sheets, etc.)    │
└─────────────────────────────────────────────────┘
```

Key property: every request is self-contained. The token arrives, gets validated, gets used for Google API calls, and the service client is destroyed. No per-tenant configuration, no session accumulation, no shared state between requests from different tenants.

---

## How It Works

### Request Lifecycle

Here is what happens for each incoming tool call, traced through the codebase:

**1. Bearer token arrives**

The MCP client sends a request with an `Authorization: Bearer ya29.xxx` header. The `MCPSessionMiddleware` (`auth/mcp_session_middleware.py`) extracts session info from the request.

**2. Token validation via Google**

`ExternalOAuthProvider.verify_token()` (`auth/external_oauth_provider.py`) detects the `ya29.*` prefix and validates the token by calling Google's userinfo API:

```python
# external_oauth_provider.py - verify_token()
credentials = Credentials(token=token, ...)
user_info = get_user_info(credentials, skip_valid_check=True)
# Returns { "email": "user@tenant-a.com", "id": "..." }
```

This call uses only the bearer token itself. Google validates that the token is active and returns the associated user's email. The server's own OAuth client credentials are not sent in this call.

**3. User identity flows into request context**

The validated email is attached to the `AccessToken` object and the `AuthInfoMiddleware` (`auth/auth_info_middleware.py`) sets `authenticated_user_email` on the request context using Python's `contextvars`, ensuring per-request isolation in async environments.

**4. Per-request Google API client**

The `@require_google_service` decorator (`auth/service_decorator.py`) creates a fresh Google API client for each tool call:

```python
# service_decorator.py - for each request:
credentials = ensure_session_from_access_token(access_token, resolved_email, session_id)
service = build(service_name, version, credentials=credentials)
# ... tool executes using this service ...
service.close()  # cleaned up in finally block
```

The Google API call is authenticated using the user's own bearer token. The API quota consumed counts against the tenant's Google Cloud project, not yours.

**5. Session storage is skipped**

In external provider mode, the server explicitly does not store session data for ephemeral tokens (`auth/oauth21_session_store.py`):

```python
# oauth21_session_store.py - ensure_session_from_access_token()
if email and not is_external_oauth21_provider():
    store.store_session(...)  # only runs when NOT in external mode
```

This prevents memory leaks from accumulating per-request tokens and ensures no cross-tenant state persists.

---

## Configuration

### Required Environment Variables

| Variable | Value | Purpose |
|----------|-------|---------|
| `MCP_ENABLE_OAUTH21` | `true` | Enables OAuth 2.1 protocol-level authentication |
| `EXTERNAL_OAUTH21_PROVIDER` | `true` | Switches to external token validation mode |
| `WORKSPACE_MCP_STATELESS_MODE` | `true` | Disables file-based credential storage |
| `GOOGLE_OAUTH_CLIENT_ID` | Any valid client ID | Required by constructor (see [explanation below](#oauth-client-credentials-explained)) |
| `GOOGLE_OAUTH_CLIENT_SECRET` | Any valid client secret | Required by constructor (see [explanation below](#oauth-client-credentials-explained)) |

### Optional Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `SESSION_TIME` | `3600` | Token session validity in seconds (max: 86400) |
| `WORKSPACE_MCP_PORT` | `8000` | HTTP server port |
| `WORKSPACE_MCP_HOST` | `0.0.0.0` | HTTP server bind address |
| `WORKSPACE_EXTERNAL_URL` | None | Public URL if behind a reverse proxy |
| `WORKSPACE_MCP_OAUTH_PROXY_STORAGE_BACKEND` | `memory` | Storage backend: `memory`, `disk`, or `valkey` |

### Minimal Docker Compose Example

```yaml
services:
  workspace-mcp:
    build: .
    environment:
      - MCP_ENABLE_OAUTH21=true
      - EXTERNAL_OAUTH21_PROVIDER=true
      - WORKSPACE_MCP_STATELESS_MODE=true
      - GOOGLE_OAUTH_CLIENT_ID=placeholder.apps.googleusercontent.com
      - GOOGLE_OAUTH_CLIENT_SECRET=placeholder-secret
      - WORKSPACE_MCP_PORT=8000
    ports:
      - "8000:8000"
    command: uv run main.py --transport streamable-http
```

### Using the FastMCP Entry Point

The `fastmcp_server.py` entry point automatically enforces `MCP_ENABLE_OAUTH21=true` and `WORKSPACE_MCP_STATELESS_MODE=true`, making it a simpler option for cloud deployments:

```bash
fastmcp run fastmcp_server.py
```

You still need to set `EXTERNAL_OAUTH21_PROVIDER=true` separately.

---

## OAuth Client Credentials Explained

A common question: if each tenant has their own OAuth app, why does the MCP server still need `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`?

### Why they're required

The `ExternalOAuthProvider` class extends `GoogleProvider` from the FastMCP framework, which requires client credentials in its constructor. The credentials are also passed to the `google.oauth2.credentials.Credentials` constructor when building objects for token validation.

### Why they don't matter for tenants

In external provider mode, the server's client credentials are **never sent to Google** during normal operation:

- **Token validation**: `verify_token()` calls Google's userinfo API using only the bearer token in the `Authorization` header. The client_id/secret on the `Credentials` object are ignored by the HTTP call.
- **API calls**: Each Google API call uses the tenant's bearer token directly. Google sees the token and its associated scopes, not the server's client credentials.
- **Token refresh**: If a token expires mid-request, the google-auth library would attempt to refresh using the server's client credentials — but this correctly fails because the token was issued by a different OAuth app. The error handling tells the user to re-authenticate through their own flow, pushing refresh responsibility back to the upstream proxy where it belongs.

### What this means for your tenants

- Tenants **do not** need to approve, whitelist, or even know about your server's OAuth app registration
- Tenants **do not** share API quotas with your OAuth app — their API usage counts against their own Google Cloud project
- Each tenant controls their own consent screen, scopes, and access policies
- If one tenant's OAuth app is suspended by Google, other tenants are unaffected

You can register a minimal OAuth app in your own Google Cloud project purely to satisfy the constructor, or use placeholder values.

---

## Upstream Proxy Requirements

Your upstream proxy sits between tenants and the MCP server. It is responsible for everything the MCP server deliberately does not handle in external provider mode.

### Must Do

| Responsibility | Details |
|---------------|---------|
| **Token acquisition** | Implement the OAuth 2.0 authorization code flow against each tenant's Google OAuth app |
| **Token refresh** | Monitor token expiry and refresh proactively before forwarding to MCP server |
| **Token forwarding** | Pass the access token in the `Authorization: Bearer <token>` header on every MCP request |
| **Per-tenant OAuth app config** | Store and manage each tenant's `client_id` and `client_secret` |
| **Scope management** | Request appropriate Google API scopes during the OAuth flow based on which MCP tools the tenant needs |

### Should Do

| Responsibility | Details |
|---------------|---------|
| **Rate limiting** | Throttle requests per tenant to prevent one tenant from overwhelming the server (the MCP server does not implement rate limiting) |
| **Tenant authentication** | Authenticate the tenant/user before proxying to the MCP server — the MCP server only validates the Google token, not the tenant's identity with you |
| **Audit logging** | Log which tenant made which requests for compliance and debugging |
| **Token rotation** | Refresh tokens before they expire rather than letting requests fail mid-call |
| **Scope validation** | Ensure tenants only request scopes appropriate for their subscription tier |

### Scopes Reference

The MCP server requires different Google API scopes depending on which tools are used. The upstream proxy should request these scopes when obtaining tokens for a tenant:

| Tool Module | Read-Only Scope | Read-Write Scope |
|-------------|----------------|-----------------|
| Gmail | `gmail.readonly` | `gmail.modify`, `gmail.send`, `gmail.compose` |
| Drive | `drive.readonly` | `drive.file` |
| Calendar | `calendar.readonly` | `calendar.events` |
| Docs | `documents.readonly` | `documents` |
| Sheets | `spreadsheets.readonly` | `spreadsheets` |
| Chat | `chat.messages.readonly` | `chat.messages` |
| Forms | `forms.body.readonly` | `forms.body` |
| Slides | `presentations.readonly` | `presentations` |
| Tasks | `tasks.readonly` | `tasks` |
| Contacts | `contacts.readonly` | `contacts` |

See `auth/scopes.py` for the full scope definitions and hierarchy.

---

## Tenant Isolation

### What's Isolated (Per-Request)

| Component | Mechanism | Code Location |
|-----------|-----------|---------------|
| Google API service clients | Created fresh per-request, closed in `finally` block | `auth/service_decorator.py:694-696` |
| Authentication context | Python `contextvars` — per-coroutine isolation | `core/context.py`, `auth/oauth21_session_store.py:57` |
| User identity | Extracted from Google's token validation response per-request | `auth/external_oauth_provider.py:121` |
| Credentials | Built from the request's bearer token, not shared | `auth/oauth21_session_store.py:826-834` |
| Session storage | Explicitly skipped in external provider mode | `auth/oauth21_session_store.py:840` |

### What's Shared (Process-Wide)

| Component | Risk | Mitigation |
|-----------|------|------------|
| Attachment metadata (`core/attachment_storage.py:46`) | UUIDs are unguessable but metadata is not user-partitioned — a user with a file_id could access another user's attachment metadata | See [Known Gaps](#known-gaps-and-recommendations) |
| Contacts search cache (`gcontacts/contacts_tools.py:33`) | Global dict tracking cache warmup per user email, no lock protection | Low risk — cache warmup flag only, no sensitive data |
| Server process and memory | All tenants share the same process | Standard for multi-tenant services; no credential persistence in external mode |
| Log output | User emails appear in log messages | Configure log access controls; consider structured logging for audit separation |

---

## Known Gaps and Recommendations

The following issues should be addressed before deploying in production as a multi-tenant service.

### Critical

#### Attachment Metadata Not User-Partitioned

**File:** `core/attachment_storage.py`

The `AttachmentStorage._metadata` dict is keyed only by UUID file_id, with no user scoping. While UUIDs are random and unguessable, the `get_attachment_path()` and `get_attachment_metadata()` methods do not verify that the requesting user owns the attachment. Additionally, the `/attachments/{file_id}` HTTP endpoint (`core/server.py:440-461`) serves files without authentication.

**Recommendation:** Add `user_email` to stored metadata and validate ownership on retrieval. Add authentication to the attachment serving endpoint.

#### No Rate Limiting

The server has no request throttling at any level — no per-user, per-session, or global rate limits. A single tenant could exhaust server resources or trigger Google API rate limits affecting the process.

**Recommendation:** Implement rate limiting in the upstream proxy (preferred, since it has tenant context) or add middleware-level rate limiting using a library like `slowapi`. At minimum, handle Google API 429 responses gracefully with backoff.

### High

#### Thread Safety on Shared Globals

Both `_credential_store` (`auth/credential_store.py:236`) and `_attachment_storage` (`core/attachment_storage.py:228`) use lazy initialization without lock protection. While `_credential_store` is unused in stateless mode, `_attachment_storage` is always active.

**Recommendation:** Add `threading.Lock()` around lazy initialization or switch to eager initialization at module load time.

### Medium

#### No Audit Logging

Security-relevant events (authentication failures, cross-tenant access attempts, OAuth validation errors) are logged as regular application errors, making them difficult to monitor and alert on.

**Recommendation:** Add a dedicated audit logger with structured JSON events suitable for SIEM integration.

#### No Cross-Tenant Isolation Tests

There are no automated tests verifying that one tenant's requests cannot access another tenant's data, attachments, or credentials.

**Recommendation:** Add integration tests that simulate concurrent multi-tenant requests and verify isolation properties.

#### Log Rotation

The debug log file (`mcp_server_debug.log`) is created without rotation or size limits. In a long-running multi-tenant deployment, this can exhaust disk space. Log entries include user emails, which are cross-tenant PII.

**Recommendation:** Use `RotatingFileHandler` with appropriate size and retention limits.

---

## Deployment

### Single Instance

The simplest deployment — one server process behind your proxy:

```
Proxy → MCP Server (port 8000)
```

Suitable for moderate load. All requests are handled by one async Python process.

### Horizontal Scaling

For higher throughput, run multiple MCP server instances behind a load balancer:

```
Proxy → Load Balancer → MCP Instance 1
                       → MCP Instance 2
                       → MCP Instance N
```

Since external provider mode is stateless (no session storage, no credential files), any instance can handle any request. No sticky sessions or shared storage required.

If you use attachment storage, note that attachment metadata is in-memory per-process. An attachment saved on Instance 1 cannot be retrieved from Instance 2. For multi-instance deployments with attachments, either:
- Use sticky sessions for attachment-related tool sequences
- Put attachment storage on shared infrastructure (not currently supported — would need a code change)

### Valkey/Redis Backend

If you need session persistence (e.g., for non-external OAuth modes or hybrid deployments), configure Valkey:

```bash
WORKSPACE_MCP_OAUTH_PROXY_STORAGE_BACKEND=valkey
WORKSPACE_MCP_OAUTH_PROXY_VALKEY_HOST=your-valkey-host
WORKSPACE_MCP_OAUTH_PROXY_VALKEY_PORT=6379
WORKSPACE_MCP_OAUTH_PROXY_VALKEY_PASSWORD=your-password
WORKSPACE_MCP_OAUTH_PROXY_VALKEY_USE_TLS=true
```

Storage is automatically encrypted with Fernet encryption derived from the JWT signing key.

### Docker Production Configuration

```yaml
services:
  workspace-mcp:
    build: .
    environment:
      - MCP_ENABLE_OAUTH21=true
      - EXTERNAL_OAUTH21_PROVIDER=true
      - WORKSPACE_MCP_STATELESS_MODE=true
      - GOOGLE_OAUTH_CLIENT_ID=${GOOGLE_OAUTH_CLIENT_ID}
      - GOOGLE_OAUTH_CLIENT_SECRET=${GOOGLE_OAUTH_CLIENT_SECRET}
      - WORKSPACE_MCP_PORT=8000
      - WORKSPACE_EXTERNAL_URL=https://mcp.yourdomain.com
    ports:
      - "8000:8000"
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/health"]
      interval: 30s
      timeout: 10s
      start_period: 30s
      retries: 3
    deploy:
      replicas: 3
      resources:
        limits:
          memory: 512M
    command: uv run main.py --transport streamable-http
```

---

## FAQ

### Do my tenants need to approve or whitelist my OAuth app?

No. In external provider mode, the server validates tokens by calling Google's userinfo API using the bearer token itself. Google doesn't check which OAuth app is making the validation call — it just checks if the token is valid. Your tenants' users authenticate against their tenant's own OAuth app, and the resulting tokens work with any Google API client that holds them.

### Can one server instance handle multiple tenants simultaneously?

Yes. Every request is self-contained: the bearer token arrives, gets validated, a Google API client is created with that token, the tool executes, and the client is destroyed. There is no per-tenant configuration or accumulated state on the server. Multiple tenants can make concurrent requests to the same server process.

### What happens if a token expires during a request?

The google-auth library will attempt to refresh the token using the client credentials on the `Credentials` object. Since these are the server's credentials (not the tenant's), the refresh will fail. The error handling in `service_decorator.py` returns a message telling the user to re-authenticate through the external OAuth flow. This is the correct behavior — token refresh is the upstream proxy's responsibility.

### Do all tenants share API quotas?

No. Google API quota consumption is tied to the OAuth application (Google Cloud project) that issued the access token, not the application making the API call. Since each tenant uses tokens from their own OAuth app, quota usage is charged to their own Google Cloud project.

### What Google API scopes do tokens need?

Tokens must include the scopes required by the MCP tools being called. See the [Scopes Reference](#scopes-reference) table above. If a token lacks required scopes, the server returns a clear error indicating which scopes are missing. The `--read-only` server flag can restrict tools to read-only scopes only.

### Can I restrict which tools a tenant can use?

The server supports tool filtering via `--tools` (by service module) and `--tool-tier` (by tier level). However, these are server-wide settings, not per-tenant. For per-tenant tool restrictions, implement scope-based filtering in your upstream proxy — if a tenant's token only has `gmail.readonly` scope, Gmail write tools will fail with a clear scopes error.

### What if I don't have an upstream proxy yet?

You can still use the standard OAuth 2.1 mode (without `EXTERNAL_OAUTH21_PROVIDER`) where the MCP server handles the OAuth flow directly via FastMCP's `GoogleProvider`. This uses a single shared OAuth app and is suitable for development or single-tenant deployments. The external provider mode is specifically for multi-tenant production scenarios where tenant isolation of OAuth credentials matters.

### How do I monitor for cross-tenant issues?

Currently, security violations are logged as regular application errors (search for `SECURITY VIOLATION` and `SECURITY:` in log output). For production monitoring, implement log aggregation and alert on these patterns. See [Known Gaps](#known-gaps-and-recommendations) for the recommendation to add structured audit logging.
