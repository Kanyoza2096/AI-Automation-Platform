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

The adapter also requires a trusted identity envelope signed by an internal KDO identity issuer. The HMAC secret must be at least 32 bytes; unsigned identity is rejected even when a bearer token is valid.

| Header | Required | Meaning |
|---|---|---|
| `X-KDO-MCP-Tenant-Id` | yes | Tenant scope. |
| `X-KDO-MCP-Workspace-Id` | yes | Workspace scope. |
| `X-KDO-MCP-Actor-Id` | yes | Audited actor identifier. |
| `X-KDO-MCP-Role` | no | `viewer`, `operator`, `admin`, `owner`. Default `viewer`. |
| `X-KDO-MCP-Scopes` | no | Comma-separated scopes. Must be a subset of the role's authority. |

Roles grant scopes as follows: viewer `read`; operator `read`, `mutate`,
`certify`; admin/owner all three. Supplying a scope outside the role's authority
is rejected with `-32002`.

### Mandatory HMAC signature

When `KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET` is set, the envelope must also
include:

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
signatures return `-32001`. A missing/weak signing secret fails closed. The adapter
is cached per application so its in-memory replay and rate-limit windows persist
across requests within that process; ingress-level rate limiting is still required
across multiple processes.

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
| `-32029` | Rate limit exceeded. |

## Rate limiting

Each actor is limited to 60 calls per rolling minute by default. The limit is
in-memory and per adapter instance; a multi-process deployment should also rate
limit at the ingress.

## Audit evidence

Every `tools/call` that reaches the engine appends an `mcp_tool_call` evidence
record containing the tool name, actor, role, outcome, argument keys, argument
SHA-256 and optional error code. Argument values are never written to evidence.

## Examples

Initialize:

```bash
curl -sS -X POST "$BASE/api/v1/kdo/system-testing/mcp" \
  -H "Authorization: Bearer $KDO_SYSTEM_TESTING_MCP_TOKEN" \
  -H "X-KDO-MCP-Tenant-Id: tenant-1" \
  -H "X-KDO-MCP-Workspace-Id: ws-1" \
  -H "X-KDO-MCP-Actor-Id: mcp-client" \
  -H "X-KDO-MCP-Role: operator" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize"}'
```

List tools:

```bash
curl -sS -X POST "$BASE/api/v1/kdo/system-testing/mcp" \
  -H "Authorization: Bearer $KDO_SYSTEM_TESTING_MCP_TOKEN" \
  -H "X-KDO-MCP-Tenant-Id: tenant-1" \
  -H "X-KDO-MCP-Workspace-Id: ws-1" \
  -H "X-KDO-MCP-Actor-Id: mcp-client" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
```

Run read-only diagnostics:

```bash
curl -sS -X POST "$BASE/api/v1/kdo/system-testing/mcp" \
  -H "Authorization: Bearer $KDO_SYSTEM_TESTING_MCP_TOKEN" \
  -H "X-KDO-MCP-Tenant-Id: tenant-1" \
  -H "X-KDO-MCP-Workspace-Id: ws-1" \
  -H "X-KDO-MCP-Actor-Id: mcp-client" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"kdo_testing_diagnostics","arguments":{}}}'
```

## Boundaries

- The adapter has no production mutation tool.
- Staging mutation requires the engine environment and flag checks in addition
  to the MCP scope.
- The adapter does not read request bodies from disk or spawn a subprocess.
- The MCP route is intentionally not protected by the Supabase human session;
  the service token and identity envelope are its authentication boundary.
- No live integration is claimed by passing MCP tests.
- `kdo_testing_integration_probes` takes no arguments. It can only reach
  operator-configured targets, uses `GET`/`HEAD` only, rejects redirects and
  returns `NOT_CONFIGURED` or `NOT_TESTED` rather than a pass when a target is
  absent or undocumented.
