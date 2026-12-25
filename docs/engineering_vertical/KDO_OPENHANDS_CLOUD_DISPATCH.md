# KDO engineering vertical - authorized OpenHands Cloud dispatch

Status: **implemented, not activated.** `KDO_OPENHANDS_CLOUD_ENABLED` is still
off by default, migration 243 is **not applied** to any environment, and no
deployment secret was added. This document records exactly what is now
operational, what is still blocked, and why.

Modules:

| File | Role |
| --- | --- |
| `services/kdo_engineering_openhands_cloud.py` | provider adapter (PR #939) plus the auth-scheme setting and the per-dispatch `autorun` parameter |
| `services/kdo_engineering_openhands_links.py` | durable conversation-link stores (PostgreSQL production path, SQLite local/test path) |
| `services/kdo_engineering_openhands_dispatch.py` | authorized dispatch facade, readiness, status, host composition |
| `services/kdo_engineering_console_provider.py` | host composition: owns the dispatch facade, exposes the durable audit chain |
| `routes/kdo_engineering_console.py` | readiness / dispatch / status routes on the existing operator surface |
| `migrations/243_kdo_engineering_openhands_conversations.sql` | `public.kdo_engineering_openhands_conversations` |

## 1. What became operational

Before this change the adapter failed closed at every dispatch because no
durable link store existed, nothing was wired into the host, and no route could
reach it. Now:

- **Durable tracking.** One row per `(tenant_id, workspace_id, task_id)` records
  the provider conversation: approved plan digest, repository, immutable base
  revision, start-task id, app conversation id, sandbox id, start-task status,
  correlation id, timestamps. The primary key is KDO's idempotency key, because
  the provider publishes no idempotency contract.
- **Idempotent, revision-guarded writes.** A repeated dispatch for the same
  approved plan digest and base revision returns the recorded conversation and
  never posts twice. A link recorded for a different digest or revision is
  refused as `openhands_conversation_link_stale` (HTTP 409); an operator
  reconciles instead of silently creating a second conversation.
- **Append-only audit.** The link store appends `openhands_conversation_linked`
  to the existing hash-chained `kdo_engineering_console_events` table on every
  write (`inserted` distinguishes a first write from a replay). The dispatch
  facade appends `openhands_task_dispatched` for every accepted dispatch and
  `openhands_dispatch_rejected` for refusals that reach the task. The PostgreSQL
  store refuses to construct without an audit sink.
- **Authorized dispatch call site.** See section 2.
- **Operator visibility.** Non-mutating readiness and read-only task status on
  the existing authenticated console surface. Neither is in the global health
  gate.
- **Clean client lifetime.** Every provider operation runs in its own short-lived
  loop inside the calling worker thread and closes the `httpx.AsyncClient` in a
  `finally` block. `PostgresEngineeringConsoleProvider.close()` (called from
  `main.lifespan` shutdown, off-loop) releases anything remaining and is
  idempotent. A disabled deployment constructs no client at all.

## 2. The authority boundary

`POST /api/v1/engineering/console/tasks/{task_id}/openhands/dispatch` is the only
path that can create a provider conversation. It requires, in order:

| Requirement | Enforced by | Failure |
| --- | --- | --- |
| Authenticated workspace operator, not the anonymous sentinel `authenticated_user` | `require_workspace_operator` + `_actor_id` | 403 |
| Exact authenticated tenant + workspace; the task is read from the durable task store for that scope only | `OpenHandsDispatchService._require_scope` / `_load_task` | 403 / 404 |
| `planned` lifecycle state (plan approved, not yet handed to the internal build lane) | `_DISPATCHABLE_STATUSES` | 409 `openhands_dispatch_task_state_not_dispatchable` |
| Approved plan whose step digest, `approved_digest` and reviewer survive re-verification | `trusted_scope_from_task` | 409 |
| Verified GitHub `repository_binding` whose `commit_sha` equals the immutable `base_revision` | `trusted_scope_from_task` | 409 `openhands_cloud_repository_binding_unverified` |
| Durable audited link store and provider configuration | `_require_dispatch_readiness` | 503 |

The route accepts exactly one caller-controlled field, `autorun`. Repository,
branch, base revision, plan, tenant, workspace and actor identity come from the
persisted task and the authenticated request. `dispatch`'s signature is asserted
in test to contain no repository/branch/plan parameter.

`queued` is deliberately not dispatchable. That revision has already been
admitted to the internal build lane, so a second external execution of the same
revision would duplicate work.

No new approval step was added: the existing approved-plan + verified-binding +
operator authority is sufficient, and the Council/Action Kernel admission lane is
untouched. Provider output still cannot mark a task complete, approve a plan,
grant execution/publish authority, merge, or deploy. `dispatch` and `status`
return `dispatch_authorized=false`, `execution_authority_granted=false`,
`publish_authorized=false`, `authoritative=false`,
`verification_status="not_verified"`, and `task_lifecycle_modified=false`, and the
task row is asserted unchanged after both calls.

KDO-internal (non-operator) handoff: Phase 3 adds
`services/kdo_engineering_openhands_dispatch_authority.py`, which hands a task to
this same facade only after the canonical Director authorization chain (durable
plan review -> DecisionGate decision -> Action Kernel -> verified receipt) has
authorized it. It adds no route, client, queue or store. See
`KDO_OPENHANDS_DIRECTOR_AUTHORIZED_HANDOFF.md`.

## 3. Routes

| Method | Path | Auth | Effect |
| --- | --- | --- | --- |
| GET | `/api/v1/engineering/console/openhands/readiness` | workspace operator | at most one documented `GET .../app-conversations/search?limit=1`; never mutates |
| POST | `/api/v1/engineering/console/tasks/{task_id}/openhands/dispatch` | workspace operator | one conversation per task revision, recorded and audited |
| GET | `/api/v1/engineering/console/tasks/{task_id}/openhands` | authenticated | read-only provider state for the recorded conversation |

Error mapping is stable: `unauthorized` -> 403, `not_found` -> 404,
`conflict` -> 409, `unavailable` -> 503. An ambiguous mutation returns 503 with
`error="openhands_dispatch_reconciliation_required"`,
`reconciliation_required=true` and, when the conversation is known, the
non-secret `link` projection so an operator reconciles instead of re-dispatching.

Readiness never performs a mutating request, is never part of `/health/ready`, and
is not a boot dependency: with the flag off the route answers
`status="disabled"` from constants alone.

## 4. Auth header discrepancy (pre-activation blocker)

Evidence gathered 2026-12-25 without any credential:

| Source | Claim |
| --- | --- |
| Cloud API guide `https://docs.openhands.dev/openhands/usage/cloud/cloud-api` | `Authorization: Bearer YOUR_API_KEY` in every example |
| OpenAPI document served by the same host, `https://app.all-hands.dev/openapi.json` (OpenAPI 3.1.0, `info.version` 1.116.2) | exactly one security scheme, `APIKeyHeader` = API key in header `X-Access-Token`; every `/api/v1/app-conversations*` operation declares `security: [{"APIKeyHeader": []}]` |
| `GET /api/v1/app-conversations/search?limit=1` with no credentials | `401 {"error":"NoCredentialsError"}` |
| Same request with a syntactically plausible bogus `X-Access-Token` | `401 {"error":"NoCredentialsError"}` |
| Same request with a syntactically plausible bogus `Authorization: Bearer ...` | `401 {"error":"NoCredentialsError"}` |

The runtime collapses both schemes to the same unauthenticated error, so the
question cannot be settled without a real key. Behaviour preserved and improved:

- Exactly one credential header is ever sent. Sending both would copy the key
  into a header the provider may not expect, which is a leak surface.
- `KDO_OPENHANDS_CLOUD_AUTH_SCHEME` selects the scheme: `bearer` (default, the
  documented usage-guide flow) or `x-access-token` (the served OpenAPI contract).
  An unknown value fails closed with `openhands_cloud_auth_scheme_invalid`.
- Activation therefore resolves the question with the non-mutating readiness
  probe: whichever scheme returns `status: ready` instead of `unauthorized` is
  correct. Until that is observed, this stays a **pre-activation blocker**: the
  integration must not be enabled in any environment on a guess.

## 5. `initial_message.run` decision

The provider documents `initial_message.run` as "whether the agent loop should
automatically run if not running". Previously the environment default was `true`.

Decision: **the configuration default is now `false`, and the authorized dispatch
call site sets it explicitly** (`autorun`, default `true` for the dispatch
request). A configuration default can never start an agent loop on its own; only
the call that already passed every authorization check in section 2 can. The
request field only controls whether the agent loop starts inside that authorized
conversation and grants nothing. Passing a non-boolean is rejected with
`openhands_cloud_autorun_flag_invalid`.

## 6. Status of each gap listed in the adapter document

| Adapter doc item | State |
| --- | --- |
| Durable link store | **closed** - migration 243 + PostgreSQL/SQLite stores |
| Dispatch call site | **closed** - operator route + dispatch facade |
| Readiness wiring | **closed** - authenticated operator route (not `/health/ready`) |
| Live contract confirmation (auth header, observed statuses) | **open** - needs one real key; blocker above |
| Result ingestion into KDO as untrusted evidence | **open** - `status` only reports provider state |
| Cancellation / stop | **open** - deliberately not added before review of the ingestion path |

## 7. Still blocked / not done here

- Migration 243 is **not applied** to staging or production. Until it is, every
  dispatch fails closed with `openhands_conversation_link_persistence_failed` or
  an equivalent persistence reason.
- `KDO_OPENHANDS_CLOUD_ENABLED` remains off. No environment, Render service,
  schedule, or secret was changed.
- No automatic merge, deploy, publish, or task completion exists on this path.
- Provider result ingestion (diffs, PRs, test output) is not implemented, so a
  finished conversation produces no KDO evidence record yet.
- The link store records one conversation per task, not per revision. A changed
  plan is a reconciliation event for an operator, by design.

## 8. Local verification performed

```
python -m pytest -q tests/engineering_vertical/test_openhands_cloud_provider.py \
  tests/engineering_vertical/test_openhands_conversation_link_store.py \
  tests/engineering_vertical/test_openhands_conversation_migration.py \
  tests/engineering_vertical/test_openhands_dispatch_service.py \
  tests/engineering_vertical/test_openhands_dispatch_routes.py
```

- All offline suites pass with mocked HTTP and the real SQLite stores.
- The PostgreSQL suites (`KDO_ENGINEERING_TEST_POSTGRES_DSN`) were executed
  against a disposable **PostgreSQL 17** database with migrations 150, 151, 142
  and 243 applied: migration security contract (RLS, `service_role`-only
  SELECT/INSERT/UPDATE, no DELETE, no `anon`/`authenticated` access), constraint
  rejections, store round-trip, idempotent replay, and four-way concurrent insert
  producing exactly one row.
- `tests/engineering_vertical` full run: 9 pre-existing failures in
  `test_agent_team.py`, `test_daytona_provider_host.py` and
  `test_trusted_worker_host.py`, identical on a clean `staging` worktree.

Rollback: `DROP TABLE public.kdo_engineering_openhands_conversations;` (the
migration carries the same statement). Nothing else was altered.

## 9. Test coverage added

| File | Tests | Covers |
| --- | --- | --- |
| `tests/engineering_vertical/test_openhands_conversation_link_store.py` | 20 | SQLite + PostgreSQL persistence, idempotency, stale digest/revision, scope isolation, authority-claiming link rejection, audit emission, audit failure and repair, concurrent writes |
| `tests/engineering_vertical/test_openhands_conversation_migration.py` | 10 | migration key/FK/checks, RLS + grants, rollback, live privilege matrix and constraint rejections |
| `tests/engineering_vertical/test_openhands_dispatch_service.py` | 44 | disabled inertness, missing key/persistence fail-closed, authorized dispatch, 12 rejection shapes, identity/scope isolation, provider failure mapping, ambiguous POST, persistence failure with pending link, audit-repair replay, plan change conflict, readiness/status, client lifetime, concurrent dispatch |
| `tests/engineering_vertical/test_openhands_dispatch_routes.py` | 20 | disabled surface, caller-supplied field rejection, operator identity, error mapping, reconciliation payload, authority-claiming response rejection, end-to-end dispatch + status through the real service |
