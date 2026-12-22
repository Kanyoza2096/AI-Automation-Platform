# KDO System Testing MCP Adapter

The MCP adapter exposes the KDO System Testing Engine as a JSON-RPC 2.0 MCP
server. It is authenticated, audited and scope-bounded. It does not expose a
generic shell, a provider call or a production mutation tool.

## Transport

`POST /api/v1/kdo/system-testing/mcp`

The route accepts one JSON-RPC object per request and returns one JSON-RPC
response. Notifications return HTTP 202 with no body. Malformed JSON returns
HTTP 400 with JSON-RPC code `-32700`.

Supported methods:

| Method | Result |
|---|---|
| `initialize` | Protocol version, tool capability and server info. |
| `ping` | Empty result. |
| `tools/list` | The eleven tool definitions with JSON Schema inputs. |
| `tools/call` | Dispatches a tool through the engine. |
| `notifications/*` | No response. |

## Authentication

Every method requires a bearer token from `KDO_SYSTEM_TESTING_MCP_TOKEN`:

```http
Authorization: Bearer <token>
```

The token comparison is constant-time. If the token is not configured, every
call fails with `-32001 mcp_not_configured`.

The bearer token and the signing secret are service credentials. They must be
held only by a trusted internal caller or gateway. Do not distribute them to
remote or untrusted MCP clients.

The adapter requires a mandatory identity envelope signed with
`KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET`. The secret must be at least 32 bytes.
Unsigned identity is rejected even when the bearer token is valid, and a
missing or weak secret fails closed.

### Trust boundary

The HMAC proves that the envelope was produced by a holder of the shared
signing secret. It does not prove the issuer's identity, and it does not make
caller-supplied `tenant_id`, `workspace_id`, `role` or `scopes` authoritative.
Authority is taken from a server-side actor registry that binds each actor to
one tenant, one workspace and one role.

| Variable | Meaning |
|---|---|
| `KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES` | Optional JSON object mapping actor id to `{"role", "tenant_id", "workspace_id"}`. All three fields are required. Use this for explicitly provisioned non-gateway MCP actors. |
| `KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES` | Optional exact JSON map of workspace ID to tenant ID for the trusted KCPG gateway signer. Allows verified KCPG human subjects viewer-only MCP access without a per-user environment allowlist. Every request still requires the gateway HMAC, the mapped tenant/workspace, role `viewer`, and exactly `kdo.testing.read`. No mutation or certification scope is possible through this path. |
| `KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET` | HMAC key, at least 32 bytes, held only by the trusted signer. |
| `KDO_SYSTEM_TESTING_MCP_TOKEN` | Bearer token, held only by the trusted caller. |

Example:

```json
{
  "mcp-client": {
    "role": "operator",
    "tenant_id": "tenant-1",
    "workspace_id": "ws-1"
  }
}
```

An actor absent from the registry is rejected with `actor_not_registered`. A
role-only entry is rejected with `mcp_actor_registry_binding_required`. A signed
`tenant_id` or `workspace_id` that differs from the actor binding is rejected
with `identity_scope_mismatch`, so a caller cannot substitute another tenant or
workspace even with a valid signature. A signed role above the registry binding
is rejected with `requested_role_exceeds_registered_authority`. A signed scope
outside the registered role's authority is rejected with
`scope_exceeds_role_authority`. The principal used by the engine takes tenant,
workspace and role from the registry, not from the envelope.

### Trusted KCPG workspace binding (viewer-only)

For the KCPG gateway route, the gateway independently validates the human
session, checks the caller has `control.read`, resolves the active workspace
from its verified session, resolves the tenant from its server-side tenant map,
and signs the identity envelope with the shared gateway-only HMAC secret.
When `KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES` contains that exact
workspace-to-tenant pair, the backend may accept an actor absent from the
per-actor registry only when the signed envelope requests role `viewer` and
exactly the `kdo.testing.read` scope. The backend derives the principal's
tenant/workspace from the configured map and retains the verified human actor
ID for audit attribution.

This path is not a general-purpose identity bypass: the HMAC key is held only
by KCPG and the backend, the gateway enforces the human session and
`control.read`, the backend mapping is exact and workspace-scoped, and
operator/admin/owner roles or mutation/certification scopes are rejected. If
the mapping is absent, malformed, or mismatched, the request fails closed.
Use this path when the gateway is the sole trusted signer; keep explicit
per-actor registry entries for other MCP clients.

If the signing secret is shared with a remote client, that client can assert
any registered actor inside that actor's bound tenant and workspace, up to the
bound role. Deploy the adapter behind a trusted internal signer or gateway that
owns the secret, or terminate the MCP connection at that boundary. Without such
a boundary the design does not provide trusted issuer identity.

| Header | Required | Meaning |
|---|---|---|
| `X-KDO-MCP-Tenant-Id` | yes | Tenant scope; must equal the actor registry binding. |
| `X-KDO-MCP-Workspace-Id` | yes | Workspace scope; must equal the actor registry binding. |
| `X-KDO-MCP-Actor-Id` | yes | Audited actor identifier; must exist in the server registry. |
| `X-KDO-MCP-Role` | no | Requested role. Default `viewer`. Capped by the registry binding. |
| `X-KDO-MCP-Scopes` | no | Requested scopes. Must be a subset of the registered role's authority. |

Roles grant scopes as follows: viewer `read`; operator `read`, `mutate`,
`certify`; admin/owner all three. Supplying a scope outside the role's authority
is rejected with `-32002`.

### Mandatory HMAC signature

The envelope must also include:

| Header | Meaning |
|---|---|
| `X-KDO-MCP-Timestamp` | Milliseconds since the Unix epoch. |
| `X-KDO-MCP-Signature` | Lowercase hex HMAC-SHA256. |
| `X-KDO-MCP-Nonce` | One-time random nonce, 16–128 characters; replay is rejected. |

Canonical string:

```text
tenant_id|workspace_id|actor_id|role|comma_separated_scopes|timestamp|nonce
```

The signature is valid for 300 seconds. Missing, expired, replayed or mismatched
signatures return `-32001`. The adapter is cached per application, so its
in-memory replay and rate-limit windows are process-local.

### Replay state and multi-instance deployments

Nonce replay tracking and per-actor rate limiting are in-process only. They do
not provide replay protection across replicas, workers or a restart. The
engine health output reports this posture as `in_process`.

If `KDO_SYSTEM_TESTING_INSTANCE_COUNT` is greater than 1, the MCP adapter fails
closed unless the operator explicitly acknowledges the limitation with
`KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE=true`. That
acknowledgement means ingress rate limiting and an upstream replay control are
required; it does not make the in-process state shared. For genuine
multi-instance replay protection, terminate MCP at a gateway that enforces
nonce replay, or run a single MCP-serving process.

## Tools

| Tool | Scopes | Read-only | Purpose |
|---|---|---|---|
| `kdo_testing_catalog` | read | yes | Catalog and boundaries. |
| `kdo_testing_diagnostics` | read | yes | Safe read-only diagnostics. |
| `kdo_testing_health` | read | yes | Queue depth and chain integrity. |
| `kdo_testing_integration_probes` | read | yes | Bounded read-only probes of operator-configured KDO subsystems. |
| `kdo_testing_enqueue_run` | mutate | no | Enqueue a bounded run. |
| `kdo_testing_execute_run` | mutate | no | Claim and execute a run. |
| `kdo_testing_run_status` | read | yes | Read one run. |
| `kdo_testing_list_runs` | read | yes | List workspace runs. |
| `kdo_testing_evidence` | read | yes | Read immutable evidence. |
| `kdo_testing_recover` | mutate | no | Recover expired leases. |
| `kdo_testing_certify` | certify | no | Build a certification manifest. |

### Input schemas

All schemas are `type: object` with `additionalProperties: false`.

`kdo_testing_enqueue_run`:

```json
{
  "type": "object",
  "properties": {
    "mode": {"type": "string", "enum": ["read_only", "staging_mutation"]},
    "test_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
    "idempotency_key": {"type": "string", "maxLength": 200},
    "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10}
  },
  "additionalProperties": false
}
```

`kdo_testing_execute_run`:

```json
{
  "type": "object",
  "properties": {
    "run_id": {"type": "string", "minLength": 1},
    "worker_id": {"type": "string", "minLength": 1},
    "lease_seconds": {"type": "integer", "minimum": 1, "maximum": 3600}
  },
  "required": ["run_id"],
  "additionalProperties": false
}
```

`kdo_testing_certify`:

```json
{
  "type": "object",
  "properties": {
    "include_staging_mutation": {"type": "boolean"}
  },
  "additionalProperties": false
}
```

`kdo_testing_run_status` requires `run_id`. `kdo_testing_list_runs` accepts an
optional status enum and a limit from 1 to 1000. `kdo_testing_evidence` accepts
an optional `run_id` and a limit from 1 to 1000. `kdo_testing_integration_probes`
takes no arguments: target URLs, hosts and credentials come only from operator
environment configuration, never from MCP input. The other tools take no
arguments.

## Results

Successful calls return MCP content and structured content:

```json
{
  "jsonrpc": "2.0",
  "id": 4,
  "result": {
    "content": [{"type": "text", "text": "{...}"}],
    "structuredContent": {"status": "ok", "...": "..."},
    "isError": false
  }
}
```

Domain failures (authorization, environment, not found, conflict, validation)
return `isError: true` with a structured error and a stable code. Protocol
failures (unknown tool, malformed params, bad auth) return a JSON-RPC `error`.

## Error codes

| Code | Meaning |
|---|---|
| `-32700` | Parse error. |
| `-32600` | Invalid JSON-RPC request. |
| `-32601` | Unknown method or tool. |
| `-32602` | Invalid params or arguments. |
| `-32603` | Sanitized internal error. |
| `-32001` | Missing, invalid, expired or unconfigured authentication. |
| `-32002` | Scope or role authorization failure. |
| `-32003` | Not found in the caller's tenant/workspace. |
| `-32004` | State conflict. |
| `-32005` | Environment forbids the operation. |
| `-32006` | A required durable storage capability is disabled. |
| `-32029` | Rate limit exceeded. |

Queued execution and certification require explicit durable storage
(`KDO_SYSTEM_TESTING_DB_PATH` plus `KDO_SYSTEM_TESTING_STORAGE_DURABLE=true` on a
single instance). In ephemeral or multi-instance mode the adapter returns
`-32006`; read-only tools and `health` remain available, and `health` reports
`degraded` with the persistence reason.

## Rate limiting

Each actor is limited to 60 calls per rolling minute by default. The limit is
in-memory and per adapter instance; a multi-process deployment should also rate
limit at the ingress.

## Audit evidence

Every `tools/call` that reaches the engine appends an `mcp_tool_call` evidence
record containing the tool name, actor, role, outcome, argument keys, argument
SHA-256 and optional error code. Argument values are never written to evidence.

## Examples

The examples use `requests` and compute every required header. A curl call that
omits the timestamp, nonce or signature headers cannot succeed. The actor
registry must bind `mcp-client` to `tenant-1`, `ws-1` and `operator`.

```bash
export KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES='{"mcp-client":{"role":"operator","tenant_id":"tenant-1","workspace_id":"ws-1"}}'
```

```python
import hashlib
import hmac
import os
import time
import uuid

import requests

BASE = os.environ["KDO_BASE_URL"].rstrip("/")
TOKEN = os.environ["KDO_SYSTEM_TESTING_MCP_TOKEN"]
SECRET = os.environ["KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET"]

tenant, workspace, actor = "tenant-1", "ws-1", "mcp-client"
role = "operator"
scopes = "kdo.testing.read,kdo.testing.mutate,kdo.testing.certify"
timestamp = str(int(time.time() * 1000))
nonce = uuid.uuid4().hex
canonical = "|".join((tenant, workspace, actor, role, scopes, timestamp, nonce))
signature = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()

headers = {
    "Authorization": f"Bearer {TOKEN}",
    "X-KDO-MCP-Tenant-Id": tenant,
    "X-KDO-MCP-Workspace-Id": workspace,
    "X-KDO-MCP-Actor-Id": actor,
    "X-KDO-MCP-Role": role,
    "X-KDO-MCP-Scopes": scopes,
    "X-KDO-MCP-Timestamp": timestamp,
    "X-KDO-MCP-Nonce": nonce,
    "X-KDO-MCP-Signature": signature,
}

for request_id, method in ((1, "initialize"), (2, "tools/list")):
    response = requests.post(
        f"{BASE}/api/v1/kdo/system-testing/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": request_id, "method": method},
        timeout=10,
    )
    print(response.status_code, response.json())
```

Each request needs a fresh nonce. Reusing a nonce returns `-32001`.

## Boundaries

- The adapter has no production mutation tool.
- Staging mutation requires the engine environment and flag checks in addition
  to the MCP scope.
- The adapter does not read request bodies from disk or spawn a subprocess.
- The MCP route is intentionally not protected by the Supabase human session;
  the service token and signed envelope are its authentication boundary, and
  the bearer token and signing secret must stay inside a trusted internal
  caller or gateway.
- HMAC authenticates the envelope, not the issuer. Authority comes from the
  server-side actor registry, which binds each actor to one tenant, one
  workspace and one role. The adapter never trusts a signed tenant, workspace,
  role or scope by itself.
- Nonce replay tracking and rate limiting are in-process. Multi-instance
  deployment fails closed unless explicitly acknowledged, and still needs
  ingress rate limiting and upstream replay control.
- No live integration is claimed by passing MCP tests.
- `kdo_testing_integration_probes` takes no arguments. It can only reach
  operator-configured targets, uses `GET`/`HEAD` only, rejects redirects,
  resolves and validates the destination address before connecting, pins the
  connection to that address, and returns `NOT_CONFIGURED` or `NOT_TESTED`
  rather than a pass when a target is absent or undocumented.
