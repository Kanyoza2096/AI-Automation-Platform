# Director MCP Read-Only Bridge

A narrow, additive MCP surface that lets an authenticated external client ask
the **real Director** about workspace missions, health, task status, evidence
and review-only proposals.

It is **not** the System Testing MCP adapter. No System Testing tool is reused,
renamed or relabelled, and no testing result is reported as a Director fact.

## Status: implemented source, not active

| Layer | State |
| --- | --- |
| Source (adapter, route, middleware skip) | Implemented on this branch. |
| Feature flag `KDO_DIRECTOR_MCP_ENABLED` | Default **off**. A disabled bridge returns `404`. |
| Deployment / environment configuration | **Not done.** No production env change, no deploy. |
| Replay/rate-limit store | **Process-local.** Single-instance only; multi-worker config fails closed. |
| KCPG forwarding route | **Not done.** The bridge is a backend adapter only. |
| External ChatGPT OAuth / client connection | **Not done.** KCPG must front the endpoint and hold the secrets. |

This document describes implemented behaviour. It is not evidence of a live
integration.

## Transport

`POST /director/mcp` (the route is `/mcp` on the Director app, mounted under
`/director`).

One JSON-RPC 2.0 object per request, one response. Supported methods:

| Method | Result |
| --- | --- |
| `initialize` | Protocol version, tool capability, server info. |
| `ping` | Empty result. |
| `tools/list` | The five read-only tool definitions. |
| `tools/call` | Dispatches one read tool. |
| `notifications/*` | No response (HTTP 202). |

Unknown methods return JSON-RPC `-32601`. Malformed JSON returns HTTP 400 with
`-32700`.

### Request size limit

`MAX_REQUEST_BYTES` is enforced by a bounded streaming read, not only by
`Content-Length`. A declared `Content-Length` over the limit is rejected before
the body is read, and the streamed byte count is authoritative afterwards, so a
chunked request (no `Content-Length`) or a request that lies about its length
still gets HTTP 413 `request_too_large`. A body that cannot be read (disconnect)
returns HTTP 400 `parse_error`.

## Trust boundary

The bridge does not accept caller-supplied authority. Identity is the
**KCPG-signed actor envelope**, the same envelope the existing Director routes
verify:

```
X-KCPG-Context-Timestamp
X-KCPG-Context-Request-Id
X-KCPG-Context-Workspace-Id
X-KCPG-Context-Actor-Id
X-KCPG-Context-Actor-Role
X-KCPG-Context-Platform-Role   (optional)
X-KCPG-Context-Signature
```

The signature is HMAC-SHA256 over the same canonical string used by
`core/security/deps.py::_bind_verified_gateway_human_context`. The adapter
re-verifies it with `KCPG_CONTEXT_SIGNING_SECRET` before reading any value.

Three independent checks must all pass:

1. A dedicated bearer token (`KDO_DIRECTOR_MCP_TOKEN`) authenticates the
   transport. It is not a SpeciesAuth credential.
2. The KCPG envelope must be signed, unexpired (±300 s), unreplayed (per
   `request_id`) and carry a valid workspace role.
3. The signed workspace must appear in the operator-owned allowlist
   `KDO_DIRECTOR_MCP_WORKSPACES`, and its entry must be the identity mapping
   (`{"workspace_id": "workspace_id"}`). The tenant is then the verified signed
   workspace under KDO's workspace-as-tenant identity convention
   (`tenant_binding: "workspace_identity"`), never a separate configured value.

Consequences:

* A caller cannot choose a workspace by header; an unmapped workspace fails
  with `workspace_not_authorized_for_mcp`.
* A platform super-admin does not gain cross-workspace access through MCP. The
  signed workspace is still bounded by the allowlist.
* A workload dispatch target (`X-KCPG-Context-Workload-Htu`) is refused; it has
  no meaning on a read-only bridge.
* Missing configuration fails closed: `mcp_not_configured` when the token is
  absent, `kcpg_signing_not_configured` when the signing secret is short or
  absent.
* `platform`, `unbound` and `legacy_unclassified` are Director scopes, not
  tenant workspaces: they fail with `workspace_scope_not_permitted` even if
  someone lists them.
* A non-identity allowlist entry is discarded at construction
  (`workspace_tenant_identity_mismatch`, logged without its value), so the
  bridge can never assert a tenant that is not the workspace's KDO identity.

### Why the tenant is the workspace

KDO's identity model is single-level: `models/workspace.py` calls `Workspace`
the "Top-level tenant entity" and the `workspaces` table is the isolation root.
The live identity paths enforce the same pairing — engineering workload
authorization (`body.tenant_id != principal.workspace_id` → 403), the
production worker bootstrap (`tenant_id != workspace_id` → reject), the
engineering console audit writer, and the System Testing worker scope. There is
no production-wired workspace → distinct-tenant registry. The full audit, the
rejected candidates and the durable registration plan for a future
distinct-tenant model are in
[`docs/DIRECTOR_MCP_TENANT_BINDING.md`](DIRECTOR_MCP_TENANT_BINDING.md).

### Why not the DPoP workload identity?

The Director workload identity (`services/director/workload_identity_api.py`)
is designed for machine agents that hold an enrolled key and produce a fresh
DPoP proof per request, with a live registry grant and an explicit route
allowlist (`_route_policy`). An external MCP client reached through a ChatGPT
OAuth session cannot produce that proof or hold an agent key. Reusing it would
require inventing an agent identity or minting a token, which this work
explicitly does not do. The KCPG-signed human envelope is the existing,
gateway-fronted identity that the Director read routes already trust, so it is
the correct boundary here. No workload scope, grant or DPoP path is changed.

Note also that the workload `_route_policy` allowlist is deliberately narrower
than the human read surface: it permits only `GET /missions` for
`director:read`, while mission health, task evidence and proposals are human
routes. The bridge follows the human/gateway read contract and does not widen
the workload allowlist.

## Tool inventory

Every tool is a workspace-scoped GET projection. `workspace_id` is bound from
the verified identity; mission/task/proposal ids are arguments and are re-scoped
by the same store methods the routes use.

| Tool | Source route | Backing call |
| --- | --- | --- |
| `director_list_missions` | `GET /director/missions` | `store.list_workspace_missions(workspace_id, limit, offset)` |
| `director_mission_health` | `GET /director/missions/{id}/health` | `runtime.assess_mission_health(...)` |
| `director_task_status` | `GET /director/missions/{id}/orchestration/tasks/{task_id}/evidence` | `store.get_workspace_task(...)` + snapshot membership |
| `director_task_evidence` | `GET /director/missions/{id}/orchestration/tasks/{task_id}/evidence` | snapshot `task_results` + `agent_contributions` |
| `director_list_proposals` | `GET /director/scheduled-mission-proposals` | `director_scheduled_mission_proposals` filtered by workspace |

Deliberately **excluded** (they exist as routes but are not exposed here):

* `GET /director/status`, `/platform-state`, `/meta/*`, `/platform/*` — global
  or platform-wide diagnostics.
* Any mutation, dispatch, admission, approval, execution, publishing,
  deployment or certification route.
* Any outbound probe or arbitrary URL fetch.

A call to an unlisted tool returns `unknown_tool`; there is no tool whose name
contains `dispatch`, `publish`, `approve`, `execute`, `admit`, `certify` or
`deploy`.

## Response envelope

Successful tool results carry the Director's authority posture explicitly:

```json
{
  "tool": "director_list_missions",
  "source_route": "GET /director/missions",
  "workspace_id": "ws-1",
  "tenant_id": "ws-1",
  "tenant_binding": "workspace_identity",
  "generated_at": "2026-12-25T13:55:00+00:00",
  "read_only": true,
  "execution_authority_granted": false,
  "publish_authority_granted": false,
  "data": { "...": "..." }
}
```

The envelope is duplicated as `structuredContent` and as a text content block.

## Redaction

* Secret-shaped keys are dropped: `secret`, `token`, `password`, `authorization`,
  `api_key`, `private_key`, `credential`, `dsn`, `connection_string`,
  `signature`, `signer_key_id`.
* Raw provider/model transport keys are dropped: `raw_response`,
  `provider_payload`, `model_payload`, `prompt`, `messages`, `completion`,
  `choices`, `logprobs`.
* Nesting depth, key count, list length and string length are bounded.
* Upstream exception text is never returned. Store/driver errors can embed DSNs,
  so failures surface only as `upstream_unavailable`, `upstream_timeout`,
  `mission_not_found`, `task_not_found`, `mission_version_conflict` or a
  `*_storage_unavailable` / `*_runtime_unavailable` reason code.

## Rate limits, timeouts, audit

* Per-actor sliding-window rate limit, default 60 requests/minute
  (`KDO_DIRECTOR_MCP_RATE_LIMIT_PER_MINUTE`). Exceeding it returns `-32029`.
* Per-call timeout, default 10 s (`KDO_DIRECTOR_MCP_TIMEOUT_SECONDS`). A
  timeout returns the tool error `upstream_timeout`.
* Structured audit log per tool call: tool name, actor, workspace, tenant,
  outcome, arguments SHA-256 and argument key names, plus error code. Headers,
  tokens, bodies and values are never logged.
* Replayed `request_id` values are rejected for the signature window.

## Concurrency and multi-instance constraint

Replay rejection (`_used_nonces`) and the rate-limit window (`_rate_windows`)
are **process-local**. They are correct only while exactly one process serves
the bridge.

* The adapter reports `replay_rate_limit_scope="process_local"` and
  `single_instance_only=True`.
* When a multi-worker configuration is detected (`WEB_CONCURRENCY`,
  `GUNICORN_WORKERS` or `UVICORN_WORKERS` > 1), the adapter **fails closed**:
  authenticated calls return `-32001 multi_worker_not_supported_process_local_state`.
  A warning is logged at construction.
* Horizontal scaling (multiple service instances/replicas) cannot be detected
  from inside a process. It is therefore an operational constraint: run the
  bridge on exactly one instance. Multi-instance deployment requires a shared
  fail-closed replay/rate-limit store, which this bridge deliberately does not
  implement (that would need a new store abstraction and configuration).
* The default deployment (`gunicorn --workers 1`, single Render service) meets
  this constraint today.

## Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `KDO_DIRECTOR_MCP_ENABLED` | yes (default off) | Feature flag. Accepts `1/true/yes/on`. |
| `KDO_DIRECTOR_MCP_TOKEN` | when enabled | Bearer token for the transport. |
| `KCPG_CONTEXT_SIGNING_SECRET` | when enabled | HMAC key (≥32 bytes) held by KCPG and the backend. |
| `KDO_DIRECTOR_MCP_WORKSPACES` | when enabled | JSON identity allowlist `{"workspace_id": "workspace_id"}`. A non-identity entry is discarded and logged. |
| `KDO_DIRECTOR_MCP_RATE_LIMIT_PER_MINUTE` | no | Default `60`. |
| `KDO_DIRECTOR_MCP_TIMEOUT_SECONDS` | optional | Default `10`. |

`KDO_DIRECTOR_MISSION_RUNTIME_ENABLED` must already be enabled for the mission
tools to have a runtime; otherwise they return
`director_mission_runtime_unavailable`.

## Middleware interaction

The exact `POST /director/mcp` path is skipped by
`RequestContextMiddleware` so the adapter can authenticate it. The skip is an
exact method-and-path match (`middleware/request_context_middleware.py::
_is_director_mcp_transport`); every other method and sibling Director path keeps
normal middleware authentication. This is the same pattern used for the System
Testing MCP transport.

## Tests

* `tests/test_director_mcp_readonly.py` — adapter and gateway: tool surface,
  initialize/ping/tools/list, missing/invalid token, missing/incomplete/expired
  envelope, bad signature, unmapped workspace, invalid role, workload target,
  replay, rate limit, process-local scope declaration, multi-worker fail-closed,
  cross-workspace not-found, redaction, upstream error and timeout,
  notifications.
* `tests/test_director_mcp_tenant_binding.py` — tenant identity: binding derived
  from the signed workspace, non-identity and empty configured tenants rejected,
  no fallback to any environment default or engineering scope, no caller-supplied
  tenant, no cross-workspace substitution, reserved scopes refused, mutated
  binding map fails closed, gateway/backend single-identifier consistency.
* `tests/test_director_mcp_route.py` — HTTP transport: flag default-off 404,
  initialize, missing auth, tools/call happy path, non-POST 405, malformed JSON,
  202 notification, declared-length oversized body, chunked oversized body with
  no `Content-Length`, bounded reader unit tests, exact middleware skip, and
  mounted-app bypass proof.

## Remaining blockers to a live ChatGPT connection

These are operational, not code:

1. KCPG must front `POST /director/mcp`, hold `KDO_DIRECTOR_MCP_TOKEN` and
   `KCPG_CONTEXT_SIGNING_SECRET`, authenticate the ChatGPT OAuth session, and
   sign the KCPG envelope from the server-resolved workspace. This PR adds the
   backend adapter only; it does not add the KCPG route or the OAuth client.
2. The workspace allowlist must be provisioned per workspace and must be the
   identity mapping (`workspace -> workspace`); the gateway must sign that same
   workspace and must not send a tenant.
3. The Director mission runtime must be enabled in the target environment.
4. The bridge must run on exactly one instance while replay/rate-limit state is
   process-local. Multi-instance deployment requires a shared fail-closed store
   first.

No production environment, secret, migration, deploy or Director authority
change is part of this work.
