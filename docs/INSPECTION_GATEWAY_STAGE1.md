# KDO Read-Only Inspection Gateway — Stage 1

**Status:** Implemented on a feature branch, not merged or deployed.
**Scope:** First controlled backend stage only. Read-only. No execution, admission, dispatch, agent spawn, publishing, mutation, feature flag, production access or deployment.
**Namespace:** `GET /api/v1/inspection/workspace/{workspace_id}/...`

## 1. What Stage 1 does

Stage 1 establishes an explicit inspection-request context and a small set of
GET-only workspace inspection endpoints over durable, workspace-scoped tables.

It makes exactly one middleware exception: a dedicated inspection GET skips
`organism_registry.ensure_started(bound_ws)`. Everything else in the canonical
request path is unchanged:

1. Authentication still runs (`middleware/request_context_middleware.py`,
   `RequestContextMiddleware._authenticate`).
2. `RequestContext` is still bound from the authenticated identity
   (`core/request_context.py`, `bind_from_auth_identity_with_token`). ContextVars
   are reset with the tokens returned by their setters, so a nested/outer context
   is restored instead of being cleared to `None`.
3. Workspace membership / species-selector validation still runs before the
   inspection exception is considered.
4. Tenant isolation still applies. The inspection path workspace must equal the
   bound `RequestContext.workspace_id`.
5. Non-inspection authenticated requests still call
   `organism_registry.ensure_started(bound_ws)` exactly as before.

The skip is recorded as `request.state.organism_lifecycle =
"INSPECTION_SKIPPED"` and as an `InspectionRequestContext` in
`core/inspection_context.py`, so it is explicit and auditable rather than a
silent broad suppression.

## 2. Endpoints

| Method | Path | Durable table | Migration |
|---|---|---|---|
| GET | `/api/v1/inspection/workspace/{workspace_id}/sources` | none (static allowlist) | — |
| GET | `/api/v1/inspection/workspace/{workspace_id}/decisions` | `decisions` | `022_phase2_distributed_authority.sql` |
| GET | `/api/v1/inspection/workspace/{workspace_id}/executions` | `external_execution_ledger` | `027_external_execution_ledger.sql`, normalized to TEXT by `033_durable_authority_hardening.sql` |
| GET | `/api/v1/inspection/workspace/{workspace_id}/action-intents` | `action_outbox` | `045_action_execution_kernel.sql` |
| GET | `/api/v1/inspection/workspace/{workspace_id}/agents` | `agent_identities` | `088_v71_1_agent_identity.sql` |
| GET | `/api/v1/inspection/workspace/{workspace_id}/runs` | `agent_autonomous_runs` | `096_v71_9_bounded_autonomous_operations.sql`, `097_v71_10_durable_workforce_runtime.sql` |

Every collection is read through the existing generic
`services.intelligence_brain_read_model.SupabaseTableSource` adapter, which
filters on `workspace_id`, orders by a fixed column, and uses
`.range(offset, offset + limit - 1)`.

No collection endpoint accepts a client-supplied workspace selector. The path
workspace must match the authenticated context.

## 3. Response contract

Each collection response includes:

- `schema`, `stage`, `collection`, `workspace_id`;
- `observed_at` (server observation time) and `correlation_id` / `request_id`
  when available;
- `source` with table, adapter, migration, `tenant_scope: workspace_id`,
  `read_only: true`;
- `pagination` with `limit`, `offset`, `returned`, `total`, `next_offset`;
- `items` (redacted, bounded);
- `coverage.complete = false` with an explicit limitation note;
- `authority` with `read_only: true`, `action_authority_granted: false`,
  `mutation_allowed: false`, `execution_allowed: false`.

Response headers:

- `Cache-Control: no-store`
- `Pragma: no-cache`
- `Vary: Authorization, Cookie`
- `X-Inspection-Stage: stage1_read_only`
- `X-Correlation-ID` when available

Bounds: `limit` 1–100 (default 25), `offset` 0–10,000. Record redaction bounds
depth, string length, list length and key count.

Stage 1 uses a **tight projection** rather than a general PII classifier. The
following columns are not selected at all, so they cannot appear in a response:

- free text: `reason`, `outcome`, `parameters`, `output`, `error`, `evidence`,
  `objective`, `last_error`, `purpose`, `trigger`, `disposition`;
- opaque JSON: `metadata`, `votes`, `declared_capabilities`, `event_json`,
  `result_summary_json`;
- external/provider identifiers: `provider_request_id`, `provider_object_id`,
  `platform_post_id`;
- client idempotency material: `idempotency_key`;
- identity fingerprints: `identity_fingerprint`.

The remaining columns are stable identifiers, labels, statuses, counters and
timestamps. Structured credential/PII keys (`secret`, `token`, `password`,
`authorization`, `credential`, `api_key`, `private_key`, `cookie`, `session_id`,
`bearer`, `signing_key`, `email`, `phone`, `address`, `ssn`, `passport`,
`date_of_birth`, `full_name`, `first_name`, `last_name`, `recipient`,
`contact_email`) are still replaced with a redaction marker, and bearer tokens,
email addresses and common phone formats in remaining strings are masked. This
does **not** claim to classify arbitrary prose: arbitrary prose is excluded by
projection, not sanitized by a DLP engine.

## 4. Rate limiting

Inspection reads use only the canonical
`core.rate_limiter.RateLimiter` resolved from the application container, and
require its **shared Redis backend** to be active.

- Key: `inspection:read:{principal_id}:{workspace_id}`.
- Limit: 60 requests/minute per principal/workspace.
- The counter is incremented with an atomic Redis `INCR` + `EXPIRE` operation
  (`UpstashRedisClient.incr_with_expiry`). The process-local fallback is never
  used for this namespace.
- Missing limiter: HTTP 503 (`inspection_unavailable:rate_limiter_unavailable`).
- Redis transport absent, disabled, unavailable, or failing: HTTP 503
  (`inspection_unavailable:shared_rate_limiter_unavailable`). The endpoint is
  disabled, not opened.
- Limit exceeded: HTTP 429 with `Retry-After: 60`.

This is intentionally stricter than routes that accept the limiter's
in-process fallback. A multi-instance gateway cannot treat a per-process window
as a shared quota, so inspection fails closed until Redis is ready.

## 5. Sources verified and sources rejected

Audit inputs reviewed (findings treated as leads, then verified in source):

- `docs/architecture/ADVANCED_DIRECTOR_GATE0_IDENTITY_AND_OBSERVABILITY_AUDIT.md`
- `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_READINESS.md`
- `docs/DIRECTOR_ORCHESTRATION_PHASE0_AUDIT.md`

Accepted because the migration and adapter confirm durability and workspace
scope: `decisions`, `external_execution_ledger`, `action_outbox`,
`agent_identities`, `agent_autonomous_runs`.

Deliberately rejected:

| Source | Reason |
|---|---|
| `api/v1_stores.AsyncAuditLog` | In-memory seeded deque; not durable truth. |
| `public.audit_logs` (migration 008) | Table has no `workspace_id` column, so it cannot be tenant-scoped here. `AuditService` attempts to write `workspace_id`, but the base schema does not provide it. |
| `core.publish_outbox` used by `api/outbox_routes.py` | Process-local publisher state, not the durable `action_outbox` table. The route also requires species operator scope. |
| `api/organism_body_routes.py` | Platform organism inspection and mutation share a species check; not a tenant-scoped read-only source. |
| `core.unified_bus` / `core.event_api` / `routes/event_api.py` | In-memory bounded event deques; not durable and not a workspace-scoped read model. |
| `api/timeline_routes.py` | Composes in-memory decision/bus state and has weak correlation-scoped reads; not a durable tenant-scoped source. |
| `services.intelligence_brain_read_model` preconfigured sources | The module's configured columns for `director_decisions` / `council_decisions` do not match the actual migrations (`decision`/`created_at` vs `payload`/`timestamp`, and `payload` vs topic/decision columns). Only its generic `SupabaseTableSource` adapter is reused, with columns verified per table. |
| `recommendation_ledger` in `vnext_platform_control_plane_read_model` | No migration defines this table; the real durable recommendation tables are `business_intelligence_recommendations` / `..._events`. Not exposed in Stage 1. |
| `decisions.reason`, `decisions.outcome`, `decisions.votes`, `decisions.metadata` | Unclassified free text / opaque JSON; excluded by projection. |
| `external_execution_ledger.error`, `...evidence`, `...provider_request_id`, `...provider_object_id` | Provider payload/error material and external identifiers; excluded by projection. |
| `action_outbox.parameters`, `...output`, `...error`, `...provider_object_id`, `...idempotency_key` | Action payloads, errors, provider IDs and client idempotency material; excluded by projection. |
| `agent_identities.name`, `...purpose`, `...declared_capabilities`, `...metadata` | Free-text/opaque identity metadata; excluded by projection. |
| `agent_autonomous_runs.objective`, `...trigger`, `...disposition`, `...last_error`, `...event_json`, `...result_summary_json` | Free text and opaque raw payloads; excluded by projection. |
| Any `platform` scope | Stage 1 refuses platform-wide data. Species principals without an explicit validated tenant selector are rejected. |

## 6. Explicit gaps

- Stage 1 is **not** a complete system view. It exposes five bounded durable
  collections and a source descriptor.
- No platform-wide aggregate is exposed.
- No cross-workspace search or global listing exists.
- Rate limiting requires a ready shared Redis backend. If Redis is absent or
  unavailable, inspection endpoints return 503; there is no permissive local
  fallback.
- Stage 1 excludes unclassified free-text and opaque JSON columns rather than
  claiming full DLP classification. It masks bearer tokens, emails and common
  phone formats in the remaining label/ID strings, but it is not a general
  personal-data classification engine.
- Workspace isolation is enforced by the canonical authenticated context plus a
  query-time `.eq("workspace_id", bound_workspace)` on every collection. Stage 1
  does not add a second membership lookup beyond that canonical path.
- Additional authoritative sources require a separate per-source verification
  of schema, workspace scope, RLS and read-only behavior before exposure.
- No execution, admission, dispatch, agent-spawn, publishing or mutation route
  is added or reachable from this namespace.

## 7. Focused verification

Commands run in this workspace:

```text
python -m pytest tests/test_inspection_gateway_stage1.py -q
# 30 passed

python -m pytest tests/tenancy tests/test_inspection_gateway_stage1.py -q
# 49 passed

python -m pytest tests/security -q
# 119 passed, 2 skipped

python -m pytest tests/test_auth_dependency_direct_call.py \
  tests/test_authenticated_actor_context.py \
  tests/tenancy/test_request_context.py -q
# 17 passed

python -m pytest tests/test_route_hardening_contracts.py -q
# 7 passed

python -m pytest tests/test_distributed_lock.py -q
# 16 passed

python -m pytest tests/test_workspace_context_fail_closed.py \
  tests/security/test_tenant_isolation_matrix.py \
  tests/security/test_global_surface_authorization.py \
  tests/security/test_control_plane_authorization.py \
  tests/security/test_platform_authority.py \
  tests/security/test_phase2_fail_closed.py \
  tests/architecture/test_core_resource_boundaries.py \
  tests/test_route_wiring_audit.py -q
# 40 passed
```

The focused suite proves:

1. Authenticated inspection GETs do not call `ensure_started`.
2. Unauthenticated requests still fail with 401.
3. A path workspace that differs from the bound context fails with 403.
4. A non-species `X-Workspace-ID` cannot select another tenant.
5. Platform scope is refused.
6. Non-inspection authenticated requests still call `ensure_started`.
7. Inspection routes are GET-only; a POST is rejected with 405 and does not
   take the inspection lifecycle exception.
8. Every collection query includes a query-time `workspace_id` equality filter.
9. Responses are bounded, `no-store`, `Vary: Authorization, Cookie`, and
   provenance-bearing; unclassified free-text/opaque columns are not selected.
10. A missing limiter or a non-shared/unavailable Redis backend fails closed with
    503; exceeding the shared limit returns 429.
11. The inspection route module contains no execution/mutation hooks.
12. ContextVar setters return tokens and the middleware resets them in reverse
    order, restoring any outer context.

## 8. PR review follow-up (same branch)

- Rate limiting now requires the shared Redis backend and returns 503 when it is
  absent, disabled, unavailable or failing. The in-process fallback is not used
  for inspection reads.
- Collection projections were tightened. Unclassified free-text, opaque JSON,
  provider identifiers, idempotency material and identity fingerprints are not
  selected.
- Remaining strings are defensively masked for bearer tokens, emails and common
  phone formats. This is not a claim of general DLP coverage.
- ContextVar setters now return tokens; the middleware resets them in reverse
  order so a prior context is restored instead of cleared.
- Tests now assert query-time `workspace_id` filtering for every collection and
  prove forbidden columns never appear in responses.
