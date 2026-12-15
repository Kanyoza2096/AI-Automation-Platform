# KDO System Testing Engine

Status: deployed engine and read-only Command Center integration. The in-process
scheduler is being added so the existing KDO API process can dispatch and run
durable testing jobs without a separate Render worker/cron service. Production
certification remains unavailable until the shared PostgreSQL store and worker
scope are configured and a live authenticated run is verified.

## Purpose

The KDO System Testing Engine is an independent testing runtime for the KDO
platform. It answers three questions without borrowing authority from the
system under test:

1. What does the platform assert about itself, and can those assertions be
   executed deterministically?
2. What is safe to inspect in production without writing anything?
3. What can be mutated only inside an isolated staging or sandbox environment?

The engine owns its sandbox root, evidence ledger and run queue. Durable shared
deployments use the dedicated System Testing PostgreSQL tables. The worker is
managed by KDO's existing FastAPI lifespan as an in-process background task;
there is no separate Render worker or paid cron service. It does not import a
provider adapter or borrow execution authority from the Director.

## Hard boundaries

| Boundary | Implementation |
|---|---|
| Read-only production diagnostics | `KdoSystemTestingEngine.run_diagnostics` performs only in-process inspection and never appends evidence or calls a provider. |
| Isolated mutation | Mutation tests run only when the environment is non-production, `KDO_SYSTEM_TESTING_ALLOW_MUTATION` is on and the caller holds `kdo.testing.mutate`. Each run gets its own sandbox directory. |
| Immutable evidence | A per-workspace SHA-256 hash chain. SQLite triggers reject `UPDATE` and `DELETE` on the evidence table. |
| Durable queue and recovery | Leased runs, heartbeats, bounded retries, lease-expiry recovery and idempotency keys. |
| Authentication | Human routes use the canonical FastAPI auth dependencies. MCP uses a service bearer token plus a mandatory HMAC-signed tenant/workspace/actor envelope. HMAC proves envelope integrity only; the server-side actor registry binds each actor to one tenant, workspace and role, so signed caller values are never authoritative. |
| Live subsystem probes | A separate adapter performs bounded `GET`/`HEAD` requests only, against explicitly configured targets and an operator host allowlist. It resolves and validates the destination address, then pins the connection to that address. Missing configuration is `NOT_CONFIGURED`, never a pass. |
| No production action | No merge, deploy, release, provider call, secret change or production flag change exists in the engine. |

## Components

| Component | Location |
|---|---|
| Engine runtime, catalog, ledger, queue | `services/kdo_system_testing_engine.py` |
| Durable stores (PostgreSQL and SQLite) | `services/kdo_system_testing_store.py` |
| Whole-KDO component registry and adapters | `services/kdo_system_testing_registry.py` |
| Independent evidence verifier | `services/kdo_system_testing_verifier.py` |
| Unattended durable worker | `services/kdo_system_testing_worker.py` |
| In-process scheduler lifecycle | `services/kdo_system_testing_scheduler.py` |
| Read-only subsystem probes | `services/kdo_system_testing_integrations.py` |
| Authenticated MCP adapter | `services/kdo_system_testing_mcp_adapter.py` |
| HTTP and MCP routes | `routes/kdo_system_testing_routes.py` |
| Route mount and engine initialization | `main.py` |
| Migrations | `migrations/229_kdo_system_testing_durable_engine.sql`, `migrations/230_kdo_system_testing_schedules.sql` |
| Focused tests | `tests/test_kdo_system_testing_*.py` |

## Execution modes

| Mode | Scope | Preconditions |
|---|---|---|
| `read_only` | 35 deterministic diagnostics, queue, authorization, evidence, subsystem-contract and coverage tests | `kdo.testing.mutate` to enqueue or execute; no environment restriction because no external system is touched. |
| `staging_mutation` | 41 tests: all read-only tests plus 6 sandbox/staging mutation tests | Non-production environment, `KDO_SYSTEM_TESTING_ALLOW_MUTATION=true`, and `kdo.testing.mutate`. |

Suites: `local_contract` selects the 28 engine-owned tests; `whole_kdo` selects
all 35 read-only tests including Director, workload identity, Swarm Runtime,
Action Kernel, Gateway, database recovery, native integration and coverage
contracts. Missing adapters or dependencies are reported as `not_tested` or
`insufficient_evidence`, never `passed`.

`run_diagnostics` is separate from both modes: it executes immediately, in
process, and is the only path intentionally available in production.

## Registry scope: contract versus live integration

`services/kdo_system_testing_registry.py` contains two adapter classes:

| Scope | Meaning | Default |
|---|---|---|
| `contract` | Imports modules, checks required symbols and exercises in-process invariants (empty-policy rejection, lease/queue rules, route presence, catalog/runner alignment, migration text, in-memory chain tamper detection). | Included in `POST /discover` and in `whole_kdo` contract certification. |
| `integration` | Contacts an operator-configured PostgreSQL target or allowlisted HTTP target. Proves reachability/schema/least-privilege/read-only health only; it does not prove the whole subsystem. | Excluded by default. Requires `POST /discover?include_live=true` plus explicit environment configuration. |

Every adapter result carries `scope`. Discovery reports
`whole_kdo_live_verified: false`; contract checks never become live verification.
When a live target is absent the result is `not_tested`; when production is
detected without explicit read-only opt-in it is `blocked`; when a configured
target is inconclusive it is `insufficient_evidence`. None of these is `passed`.

Live adapter configuration:

| Variable | Meaning |
|---|---|
| `KDO_SYSTEM_TESTING_LIVE_PROBES=true` | Explicit live-probe opt-in. |
| `KDO_SYSTEM_TESTING_LIVE_DATABASE_URL` | PostgreSQL/Supabase DSN for the live database adapter. `KDO_ST_DSN` is accepted as a local-test fallback. |
| `KDO_SYSTEM_TESTING_LIVE_WORKSPACE_ID` | Workspace for the read-only Agent Registry adapter. |
| `KDO_SYSTEM_TESTING_TARGET_*_URL` | Existing gateway/backend target configuration used by the bounded HTTP adapter. |
| `KDO_SYSTEM_TESTING_ALLOW_PRODUCTION_READONLY=true` | Required before a live read-only probe may run when `KDO_ENVIRONMENT`/`APP_ENV` is production. |

The live database adapter only calls `probe()`, `verify_chain()` and
`queue.counts()` for a synthetic probe scope. It never writes evidence, claims a
run or changes a schedule. `POST /discover?include_live=true` appends a
`live_probe_executed` audit record to the caller's evidence chain.

## Live subsystem integration probes

The deterministic catalog certifies the engine's own contracts. It does not
contact a live KDO subsystem. A separate read-only adapter,
`services/kdo_system_testing_integrations.py`, can probe real, operator-configured
targets. It is deliberately outside `TEST_CATALOG`, so a local certification can
never be confused with live KDO verification.

### Target registry

Paths are fixed in code from documented repository routes. A caller cannot
supply a URL, path, host or header.

| Target | Probe path | Documented source | Default state |
|---|---|---|---|
| `backend_api` | `/health/live` | `main.py::_register_health_endpoints` | `NOT_CONFIGURED` until configured |
| `command_center` | `/api/v1/command-center/diagnostics` | `routes/command_center_routes.py::command_center_diagnostics` | `NOT_CONFIGURED` until configured |
| `director` | none | No documented read-only HTTP health route | `NOT_TESTED` |
| `kcpg_gateway` | none | Only an authenticated event ingress is documented; it is not a read endpoint | `NOT_TESTED` |
| `supabase` | none | No documented safe health/read endpoint in this repository | `NOT_TESTED` |

`NOT_TESTED` and `NOT_CONFIGURED` are never reported as `PASS`.

### Result statuses

| Status | Meaning |
|---|---|
| `PASS` | The target returned a 2xx response within the timeout and size cap. |
| `FAIL` | A redirect, oversized response or non-auth 4xx/5xx status. |
| `BLOCKED` | Invalid scheme, unapproved host, missing allowlist, credentials in URL, 401/403 or 429. |
| `NOT_CONFIGURED` | The target has no operator-supplied URL. |
| `NOT_TESTED` | No documented read-only health route exists for the target. |
| `INCONCLUSIVE` | Timeout or connection/TLS error; health could not be determined. |

Each result records the target id, name, redacted endpoint identity, method,
HTTP status, latency, timestamp, a safe reason code and an evidence digest. It
never records a response body, request header value or credential.

### Safety controls

- Only `GET` and `HEAD` are possible. There is no mutating method.
- HTTPS is required. Plain HTTP is allowed only when the environment is
  non-production, `KDO_SYSTEM_TESTING_ALLOW_INSECURE_TARGETS` is on, and the host
  is loopback.
- The target host must appear in `KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS`.
  Entries are normalized for case, trailing dots, IDNA and bracketed IPv6, and
  may include an explicit port.
- After allowlist validation the adapter resolves the host and checks every
  returned address. Link-local, metadata, multicast, reserved, unspecified and
  IPv4-mapped unsafe addresses are always rejected. Private and loopback
  addresses require explicit operator opt-in. The connection is pinned to the
  validated address, so a later DNS answer cannot redirect it; TLS SNI and
  certificate checks still use the configured hostname.
- Redirects are rejected, proxies are disabled, TLS 1.2 or newer is required,
  the timeout is bounded and the response body is capped and discarded.
- Only `User-Agent`, `Accept` and an operator-supplied `Authorization` bearer
  header are sent.
- Probes do not append evidence and do not mutate the engine stores.

### Operator configuration contract

Configuration is supplied only through environment variables. No MCP argument
or HTTP request body can set a target.

```bash
# Required: hosts the adapter may contact.
export KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS="backend.internal.example,command-center.internal.example"

# Optional: bounded transport controls.
export KDO_SYSTEM_TESTING_TARGET_TIMEOUT_SECONDS=3
export KDO_SYSTEM_TESTING_TARGET_MAX_RESPONSE_BYTES=65536

# Optional: enable plain-HTTP loopback targets for local/test mode only.
export KDO_SYSTEM_TESTING_ALLOW_INSECURE_TARGETS=true

# Optional: allow private (RFC1918/ULA) destinations. Loopback still needs the
# insecure-target flag. Link-local and metadata addresses are never allowed.
export KDO_SYSTEM_TESTING_TARGET_ALLOW_PRIVATE=true

# MCP authority comes from this server-side registry, not from the signed header.
# Every actor is bound to one tenant, one workspace and one role.
export KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES='{"mcp-client":{"role":"operator","tenant_id":"tenant-1","workspace_id":"ws-1"}}'

# Backend API target.
export KDO_SYSTEM_TESTING_TARGET_BACKEND_API_URL="https://backend.internal.example"

# Command Center target (bearer token is optional and never returned).
export KDO_SYSTEM_TESTING_TARGET_COMMAND_CENTER_URL="https://command-center.internal.example"
export KDO_SYSTEM_TESTING_TARGET_COMMAND_CENTER_BEARER_TOKEN="<operator-managed-token>"
```

Never commit real tokens. The adapter reports only `auth_configured: true/false`
and never renders a token value.

## Test catalog (31)

### Catalog and schema (3)

| Test | What it proves |
|---|---|
| `catalog.uniqueness` | Test identifiers and names are unique and non-empty. |
| `catalog.mode_partition` | Mutating tests are staging-only; non-mutating tests are read-only. |
| `catalog.runner_coverage` | The runner registry and the catalog match exactly. |

### Evidence (4)

| Test | What it proves |
|---|---|
| `evidence.append_verify` | Append advances the chain and verification succeeds. |
| `evidence.tamper_detection` | Direct `UPDATE` is rejected and the chain stays valid. |
| `evidence.tenant_isolation` | Evidence is invisible from another workspace. |
| `evidence.sequence_monotonic` | Per-workspace sequence numbers strictly increase. |

### Queue and recovery (4)

| Test | What it proves |
|---|---|
| `queue.idempotent_enqueue` | A repeated idempotency key returns the original run. |
| `queue.lease_recovery` | An expired lease returns to `retry_due`. |
| `queue.bounded_retry` | Retries stop at `max_attempts` in terminal `failed`. |
| `queue.terminal_immutable` | A terminal run rejects a second completion. |

### Authorization (5)

| Test | What it proves |
|---|---|
| `authorization.mutation_scope_required` | A viewer cannot enqueue. |
| `authorization.certify_scope_required` | A viewer cannot certify. |
| `authorization.cross_workspace_denied` | Cross-workspace run reads return not found. |
| `authorization.mutation_requires_staging` | Production mutation is denied. |
| `authorization.mutation_requires_flag` | Staging without the flag is denied. |

### MCP (4)

| Test | What it proves |
|---|---|
| `mcp.schema_valid` | Every tool has a unique name, object schema and annotations. |
| `mcp.auth_required` | An unauthenticated tool call is rejected. |
| `mcp.unknown_tool_denied` | Unknown tools return a JSON-RPC error. |
| `mcp.audit_evidence` | A successful tool call is appended to evidence. |

### Diagnostics and API (5)

| Test | What it proves |
|---|---|
| `diagnostics.read_only` | Diagnostics leave the evidence head unchanged. |
| `diagnostics.no_secret_values` | Diagnostic output reports presence, not values. |
| `diagnostics.environment_detection` | Environment and production classification are reported. |
| `certification.digest_stable` | The manifest digest is deterministic. |
| `api.contract_shapes` | Catalog, health and diagnostics payloads keep required keys. |

### Sandbox and staging mutation (6)

| Test | What it proves |
|---|---|
| `sandbox.write_read_delete` | A run can create, read and delete inside its own sandbox. |
| `sandbox.path_traversal_denied` | Absolute paths, `..` and backslashes are rejected. |
| `sandbox.run_isolation` | One run cannot see another run's files. |
| `sandbox.cleanup` | The cleanup routine removes the directory. |
| `staging.queue_roundtrip` | Enqueue, claim and complete in the isolated queue. |
| `staging.ledger_roundtrip` | Append and verify evidence in the isolated ledger. |

## Authorization model

Scopes:

| Scope | Capability |
|---|---|
| `kdo.testing.read` | Catalog, diagnostics, health, run reads, evidence reads. |
| `kdo.testing.mutate` | Enqueue, execute, cancel, recover, and staging mutation. |
| `kdo.testing.certify` | Generate a certification manifest. |

Role mapping:

| Role | Scopes |
|---|---|
| `viewer` | read |
| `operator` | read, mutate, certify |
| `admin`, `owner`, `species` | read, mutate, certify |

Explicit scopes are validated as a subset of the role's authority. A viewer
cannot elevate itself by supplying a mutation scope in the MCP envelope.

For MCP calls the effective identity is the registry binding:
`KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES` maps each actor to exactly one
`tenant_id`, one `workspace_id` and one role. A signed tenant or workspace that
differs from the binding is rejected with `identity_scope_mismatch`. An actor
absent from the registry is rejected. A role-only entry fails closed. A signed
role or scope above the registry binding is rejected. The HMAC signature
authenticates the envelope, not the issuer, so the signing secret must be held
only by a trusted internal signer or gateway.

Tenancy is enforced on every queue and evidence operation. A missing record in
the caller's tenant/workspace returns not found rather than revealing that it
exists elsewhere.

## Immutable evidence

Each record contains:

- `evidence_id`, `tenant_id`, `workspace_id`, `run_id`, `scope_seq`
- `event_type`, canonical `payload_json`, `payload_sha256`
- `previous_hash`, `record_hash`, `created_at`

`record_hash = SHA-256(canonical JSON of the record fields plus previous_hash)`.
The first record in a workspace chains from 64 zeroes. Verification walks the
workspace chain in sequence order and reports the first invalid sequence number
and reason (`sequence_gap`, `payload_digest_mismatch`, `hash_chain_mismatch`).

Triggers named `trg_kdo_st_evidence_no_update` and
`trg_kdo_st_evidence_no_delete` abort mutation attempts. The catalog test
`evidence.tamper_detection` exercises the trigger and re-verifies the chain.

## Durable queue and recovery

Run states: `pending`, `running`, `retry_due`, `succeeded`, `failed`,
`cancelled`.

| Operation | Behaviour |
|---|---|
| Enqueue | Unique `(tenant_id, workspace_id, idempotency_key)`; a replay returns the original run with `idempotent_replay=true`. |
| Claim | Atomic `BEGIN IMMEDIATE`; increments `attempts`, sets owner and lease expiry. |
| Heartbeat | Extends the lease only for the current owner. |
| Complete | Succeeds only from `running` for the current owner. |
| Fail | Retries with capped exponential backoff until `max_attempts`, then terminal `failed`. |
| Recover | Expired leases become `retry_due`, or `failed` when attempts are exhausted. |
| Cancel | Terminal `cancelled`; terminal runs cannot be cancelled again. |

## Persistence modes and deployment readiness

The engine stores its queue and evidence ledger in SQLite. No shared database
adapter is configured for this subsystem. Queued execution and certification
are therefore gated by an explicit persistence contract:

| Mode | How it is selected | Queue and execution | Certification |
|---|---|---|---|
| `ephemeral` | No explicit `KDO_SYSTEM_TESTING_DB_PATH`, or `KDO_SYSTEM_TESTING_STORAGE_DURABLE` is off | Disabled | Disabled |
| `durable_local` | Explicit `KDO_SYSTEM_TESTING_DB_PATH` and `KDO_SYSTEM_TESTING_STORAGE_DURABLE=true`, single instance | Enabled | Enabled |
| `durable_local` with multiple instances | `KDO_SYSTEM_TESTING_INSTANCE_COUNT` greater than one | Disabled | Disabled |
| `probe` | Internal temporary engines used by the deterministic catalog only | Enabled | Enabled |

`durable_local` is durable across restarts on one host. It is not shared across
processes or hosts. When the deployment declares more than one instance, the
engine fails closed because a local SQLite file cannot provide a shared queue.
No live migration is applied by this subsystem. The durable flag is an operator
assertion, not an automatic filesystem durability detector.

Disabled capabilities return HTTP `503` and MCP error `-32006`. Read-only
diagnostics, health, catalog and readiness remain available. Health reports
`degraded` whenever queued execution or certification is disabled.

`GET /readiness` and `GET /health` expose:

- `persistence.mode`, `durable`, `adapter`, `db_path_kind`, `db_filename`
- `shared_across_processes: false` and `shared_db_adapter_available: false`
- `queued_execution_enabled`, `certification_enabled`, `deployment_ready`
- `reason`, `instance_count` and `live_migrations_applied: false`

## HTTP API

Base path: `/api/v1/kdo/system-testing`

| Method | Path | Authority | Purpose |
|---|---|---|---|
| GET | `/catalog` | read scope | Catalog, boundaries and integration summary without endpoints. |
| POST | `/diagnostics` | read scope | Safe read-only diagnostics. |
| GET | `/health` | read scope | Engine, queue, chain and replay-posture health. |
| GET | `/readiness` | read scope | Fail-closed persistence and deployment readiness. |
| GET | `/integrations` | read scope | Describe configured subsystem targets without contacting them. |
| POST | `/integrations/probe` | read scope | Run bounded read-only subsystem probes. |
| POST | `/runs` | workspace operator + mutate | Enqueue a run. |
| GET | `/runs` | read scope | List workspace runs. |
| GET | `/runs/{run_id}` | read scope | Read one run. |
| POST | `/runs/{run_id}/execute` | workspace operator + mutate | Claim and execute. |
| POST | `/runs/{run_id}/cancel` | workspace operator + mutate | Cancel a non-terminal run. |
| POST | `/recover` | workspace operator + mutate | Recover expired leases. |
| GET | `/evidence` | read scope | List evidence and verify the chain. |
| GET | `/evidence/{evidence_id}` | read scope | Read one evidence record. |
| POST | `/certify` | workspace operator + certify | Build a certification manifest. |
| POST | `/mcp` | MCP service credential | JSON-RPC MCP endpoint. |

Error mapping: 400 validation or sandbox, 403 authorization, 404 not found,
409 environment or conflict, 503 engine not configured or a required durable
capability is disabled, 500 sanitized internal.

## MCP surface

See `docs/KDO_SYSTEM_TESTING_MCP_ADAPTER.md` for the protocol, headers, signature
format, schemas and examples.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `KDO_SYSTEM_TESTING_ENABLED` | enabled | Set to `false` to make routes fail closed with 503. |
| `KDO_SYSTEM_TESTING_DB_PATH` | temp directory | SQLite path. Must point to operator-provided persistent storage for unattended queue use. |
| `KDO_SYSTEM_TESTING_STORAGE_DURABLE` | `false` | Explicit operator acknowledgement that the configured DB path is on durable storage. Without both this flag and a DB path, queue execution and certification fail closed; read-only diagnostics remain available. |
| `KDO_SYSTEM_TESTING_SANDBOX_ROOT` | temp directory | Root for per-run sandbox directories. |
| `KDO_SYSTEM_TESTING_ALLOW_MUTATION` | off | Explicit staging/sandbox mutation flag. |
| `KDO_SYSTEM_TESTING_MCP_TOKEN` | unset | MCP service bearer token. Unset disables MCP calls. Keep it inside the trusted caller. |
| `KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET` | unset | Mandatory HMAC secret, at least 32 bytes. Unset or weak fails closed. |
| `KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES` | `{}` | JSON actor registry binding each actor to `role`, `tenant_id` and `workspace_id`. All fields are required; role-only entries fail closed. |
| `KDO_SYSTEM_TESTING_INSTANCE_COUNT` | `1` | Process count used for replay-safety posture. |
| `KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE` | off | Explicit acknowledgement that process-local nonce/rate-limit state is not shared across instances. |
| `KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS` | unset | Comma-separated host allowlist for subsystem probes. Required for any probe. |
| `KDO_SYSTEM_TESTING_ALLOW_INSECURE_TARGETS` | off | Allows plain-HTTP loopback probes in non-production only. |
| `KDO_SYSTEM_TESTING_TARGET_ALLOW_PRIVATE` | off | Allows private (RFC1918/ULA) destinations. Link-local and metadata addresses remain blocked. |
| `KDO_SYSTEM_TESTING_TARGET_TIMEOUT_SECONDS` | `3` | Per-probe timeout, capped at 10 seconds. |
| `KDO_SYSTEM_TESTING_TARGET_MAX_RESPONSE_BYTES` | `65536` | Response body cap, capped at 1 MiB. |
| `KDO_SYSTEM_TESTING_TARGET_BACKEND_API_URL` | unset | Backend API base URL. Probe path is fixed to `/health/live`. |
| `KDO_SYSTEM_TESTING_TARGET_COMMAND_CENTER_URL` | unset | Command Center base URL. Probe path is fixed to `/api/v1/command-center/diagnostics`. |
| `KDO_SYSTEM_TESTING_TARGET_COMMAND_CENTER_BEARER_TOKEN` | unset | Optional Command Center bearer token; never rendered. |

The resolved environment comes from `KDO_ENVIRONMENT`, `APP_ENV`,
`ENVIRONMENT`, and defaults to `production`. Production mutation is always
denied regardless of the flag.

## Runbook

```bash
# Focused deterministic evidence: engine, API, MCP and integration adapter.
python -m pytest \
  tests/test_kdo_system_testing_engine.py \
  tests/test_kdo_system_testing_api.py \
  tests/test_kdo_system_testing_integrations.py -q

# Lint and security scan for the changed modules.
python -m flake8 --max-line-length=120 \
  services/kdo_system_testing_engine.py \
  services/kdo_system_testing_integrations.py \
  services/kdo_system_testing_mcp_adapter.py \
  routes/kdo_system_testing_routes.py
python -m bandit -q -r \
  services/kdo_system_testing_engine.py \
  services/kdo_system_testing_integrations.py \
  services/kdo_system_testing_mcp_adapter.py \
  routes/kdo_system_testing_routes.py

# Local read-only certification through Python.
python - <<'PY'
from services.kdo_system_testing_engine import KdoSystemTestingEngine, TestingPrincipal
engine = KdoSystemTestingEngine(environment="staging", allow_mutation=False)
principal = TestingPrincipal("tenant", "workspace", "operator", "operator")
print(engine.certify(principal)["certification_digest"])
engine.close()
PY
```

For a staging mutation certification, run in a dedicated staging/sandbox
process with `KDO_ENVIRONMENT=staging` and
`KDO_SYSTEM_TESTING_ALLOW_MUTATION=true`. Never point the sandbox root at a
production data directory.

## Certification manifest

`engine.certify()` returns a deterministic manifest with:

- engine and catalog versions, environment, mode and scope
- per-test results with evidence IDs
- pass/fail counts and `certified`
- evidence head and chain validity
- `authority: none`, `can_authorize: false`, `can_execute: false`,
  `can_call_provider: false`, `can_change_production_flags: false`
- `live_integrations_verified: false`
- `integration_scope: not_verified_by_local_certification`
- `persistence` posture and `deployment_readiness` for the current instance
- `subsystem_integrations` with configured and not-configured target ids,
  `included_in_local_certification: false` and an explicit note
- `certification_digest` over all manifest fields except the digest itself
- `evidence_record` for the completion record
- explicit honest boundaries

The manifest certifies local deterministic contracts only. It does not certify
production readiness, live provider behaviour, database integration, deployment
or operator authorization.

## Durable PostgreSQL storage

Set `KDO_SYSTEM_TESTING_STORAGE_BACKEND=postgres` and a PostgreSQL/Supabase
connection string in `KDO_SYSTEM_TESTING_DATABASE_URL` (or `KDO_ST_DSN`,
`DATABASE_URL`, `SUPABASE_DB_URL` as explicit fallbacks), then apply migrations
`229_kdo_system_testing_durable_engine.sql` and
`230_kdo_system_testing_schedules.sql`. `PostgresTestingStore` is the only
shared-across-processes backend. SQLite remains a single-process local backend
and fails closed for multi-instance deployment.

`GET /readiness` distinguishes liveness, persistence readiness and
certification readiness. It returns `not_ready` when the store is unreachable,
migrations are missing, the adapter is not shared, or instance count exceeds
one for SQLite. `GET /liveness` is the only unauthenticated probe and carries no
readiness or secret data.

### Supabase RLS, grants and service-role assumptions

Migrations 229 and 230 enable row-level security on all five testing tables.
`anon` and `authenticated` have all table privileges revoked when those roles
exist. `service_role` receives only the operations each table needs:

| Table | service_role grants |
|---|---|
| evidence | `SELECT`, `INSERT` (UPDATE/DELETE also rejected by triggers) |
| runs | `SELECT`, `INSERT`, `UPDATE` |
| worker control | `SELECT`, `INSERT`, `UPDATE` |
| notifications | `SELECT`, `INSERT`, `UPDATE` |
| schedules | `SELECT`, `INSERT`, `UPDATE`, `DELETE` |

No RLS policy is created for `anon`/`authenticated`, so those roles are denied
even if a future grant is added accidentally. In Supabase, `service_role` has
`BYPASSRLS`; therefore RLS is defence-in-depth, not the tenant/workspace
boundary. The authoritative boundary is the SQL predicate in every store method:
`WHERE tenant_id = %s AND workspace_id = %s`, plus the queue/claim predicates.
The application must use a dedicated least-privilege login, not a superuser or
an arbitrary `postgres` connection. Integration tests verify table-level
isolation for schedules, queue, evidence and worker controls, and inspect RLS
plus Supabase grants when those roles exist.

## Unattended worker and recurring schedules

`services/kdo_system_testing_worker.py` runs without user presence:

- recovers expired leases on start and every cycle;
- dispatches due durable schedules with slot-based idempotency keys;
- claims runs with `FOR UPDATE SKIP LOCKED` (PostgreSQL) or a locked
  transaction (SQLite);
- executes bounded concurrency with per-run lease heartbeats;
- cancels runs that exceed `KDO_SYSTEM_TESTING_WORKER_RUN_TIMEOUT_SECONDS`;
- retries transient failures through bounded backoff and records terminal
  `dead_letter` states;
- writes notification records and audit evidence on terminal outcomes;
- honours the audited pause flag and drains active runs on graceful shutdown.

In production, KDO starts this worker inside the existing API process
through `services/kdo_system_testing_scheduler.py` and the FastAPI lifespan.
Set `KDO_SYSTEM_TESTING_SCHEDULER_ENABLED=true` to opt in. The scheduler calls
the same worker implementation used by the standalone development entrypoint;
it does not create another Render service, process group or paid cron job.
The worker refuses to start unless the engine reports `deployment_ready`
durable storage; ephemeral SQLite is rejected with
`worker_requires_durable_storage`. Workspace scope is mandatory: the explicit worker workspace setting takes
precedence, then KDO's existing `DEFAULT_WORKSPACE_ID` is used. Tenant scope
defaults to that workspace, matching the authenticated route's existing
tenant-resolution rule. Worker identity is unique per Render instance/process. PostgreSQL leases, row locking and idempotency keys
protect schedule dispatch and queue claims if KDO runs more than one instance.
The scheduler is stopped gracefully during KDO shutdown. Pausing a worker stops
both schedule dispatch and queue claims; resuming restores both. Pause/resume
writes an actor and reason to durable worker-control state and appends audit
evidence. The standalone `python -m services.kdo_system_testing_worker` remains
available for local development only.

Required environment:

| Variable | Meaning |
|---|---|
| `KDO_SYSTEM_TESTING_SCHEDULER_ENABLED=true` | Explicit opt-in for KDO's in-process scheduler. |
| `KDO_SYSTEM_TESTING_WORKER_TENANT_ID` | Optional tenant scope; defaults to the configured workspace id. |
| `KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID` | Optional explicit workspace override; otherwise uses KDO's `DEFAULT_WORKSPACE_ID`. |
| `KDO_SYSTEM_TESTING_STORAGE_BACKEND=postgres` | Explicitly selects PostgreSQL; a bare DSN is not auto-detected. |
| `KDO_SYSTEM_TESTING_DATABASE_URL` | Dedicated durable PostgreSQL DSN. `KDO_ST_DSN`, `DATABASE_URL` and `SUPABASE_DB_URL` are explicit fallbacks. |
| `KDO_SYSTEM_TESTING_WORKER_CONCURRENCY` | Bounded parallelism, 1–32. |
| `KDO_SYSTEM_TESTING_WORKER_LEASE_SECONDS` | Lease duration, 5–3600. |
| `KDO_SYSTEM_TESTING_WORKER_RUN_TIMEOUT_SECONDS` | Per-run timeout. |
| `KDO_SYSTEM_TESTING_NOTIFY_EXTERNAL` | Optional `true` to forward failed/critical outcomes through the existing `NotifierService`. Off by default. |

Operator routes: `GET /worker`, `POST /worker/pause`, `POST /worker/resume`,
`GET /notifications`, and `GET|POST|PATCH|DELETE /schedules`.

### Schedule and worker-control verification

Local PostgreSQL tests cover create, update, list, enable/disable, claim,
dispatch, defer, mark-dispatched, pause/resume, delete, concurrent
`FOR UPDATE SKIP LOCKED` claim, store restart/recovery and migration 230 schema,
index and RLS state. Cross-tenant and cross-workspace attempts are rejected at
the store SQL boundary, not only by engine-local checks.

## Director advisory and Command Center integration

`POST /director/advisory` and MCP tool `kdo_testing_director_advisory` return
verified findings with `authority: none`, `advisory_only: true`,
`can_execute: false`, `can_authorize: false` and
`can_change_production_flags: false`. The Director consumes only verified
evidence; it cannot repair, deploy, call a provider or mutate production through
this interface.

The KDO-Control-plane System Testing Engine page renders this advisory in a
read-only panel and also exposes it in the Director "Evidence & recommendation"
tab. That companion change is a separate PR; this backend PR only exposes the
authenticated advisory interface and documents the integration. The UI does not
gain enqueue, execute, repair or certification authority.

## Independent verification and certification gate

`services/kdo_system_testing_verifier.py` re-reads persisted evidence instead
of trusting a run summary. It checks chain integrity, run/test/component/
environment/identity/version/time binding, required-test coverage, duplicate
results, freshness and runner/verifier agreement. Outcomes are exactly `passed`,
`failed`, `uncertain`, `not_tested`, `insufficient_evidence` and `blocked`.
Certification `allowed` is true only for `passed`.

Routes: `GET /runs/{run_id}/verify`, `POST /certify/verify` with
`{"manifest": ...}`. `verify_manifest_without_engine` can check digest and
authority claims offline. A manifest that claims execution authority
(`authority != "none"`) fails closed.

## Honest limitations

1. No live Supabase, Redis, provider or deployment is contacted.
2. SQLite is a local durable store, not a multi-process production queue.
   PostgreSQL (`KDO_ST_DSN`) is required for shared deployment; without it
   multi-instance deployments fail closed for queued execution and
   certification.
3. The sandbox is a filesystem directory, not a container or VM boundary.
4. The MCP adapter is an in-process JSON-RPC handler; transport is the host's
   responsibility.
5. The engine proves isolation of its own evidence and queue rows through
   explicit tenant/workspace SQL predicates. It also verifies RLS enablement and
   Supabase role grants when those roles exist, but it does not prove RLS
   correctness in unrelated platform tables. `service_role` bypasses RLS by
   design; least-privilege application credentials remain an operator duty.
6. Live staging acceptance still requires an operator-run deployment with
   isolated credentials and retained evidence.
7. No subsystem target is configured by default. A local run reports
   `NOT_CONFIGURED`, `NOT_TESTED` or `BLOCKED`; it never certifies a live KDO
   subsystem. Registry contract adapters are explicitly labelled `contract` and
   are not whole-KDO live verification.
8. Live subsystem probes are a separate read-only surface and are not part of
   the deterministic certification manifest's pass count.


### Ephemeral deployment storage

On platforms where the container filesystem can be discarded on restart or deploy, do not treat the default temporary SQLite file as durable. The engine reports `storage.mode=ephemeral_read_only` and disables enqueue, execute, cancel, recovery, and certification until an operator configures `KDO_SYSTEM_TESTING_DB_PATH` to a persistent mount and explicitly sets `KDO_SYSTEM_TESTING_STORAGE_DURABLE=true`. This flag is an operator assertion, not an automatic filesystem durability detector. The engine never creates paid storage or changes deployment infrastructure. `GET /readiness` reports the same posture as `deployment_ready` and a machine-readable `reason`; multi-instance deployments fail closed because a local SQLite file is not shared across processes.
