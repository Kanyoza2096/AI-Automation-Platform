# KDO System Testing Engine

Status: local implementation with deterministic contract evidence. Not a
production certification, deployment or live-integration verification.

## Purpose

The KDO System Testing Engine is an independent testing runtime for the KDO
platform. It answers three questions without borrowing authority from the
system under test:

1. What does the platform assert about itself, and can those assertions be
   executed deterministically?
2. What is safe to inspect in production without writing anything?
3. What can be mutated only inside an isolated staging or sandbox environment?

The engine owns its own SQLite database, sandbox root, evidence ledger and run
queue. It does not share the platform service container, does not import a
provider adapter and does not start a worker process.

## Hard boundaries

| Boundary | Implementation |
|---|---|
| Read-only production diagnostics | `KdoSystemTestingEngine.run_diagnostics` performs only in-process inspection and never appends evidence or calls a provider. |
| Isolated mutation | Mutation tests run only when the environment is non-production, `KDO_SYSTEM_TESTING_ALLOW_MUTATION` is on and the caller holds `kdo.testing.mutate`. Each run gets its own sandbox directory. |
| Immutable evidence | A per-workspace SHA-256 hash chain. SQLite triggers reject `UPDATE` and `DELETE` on the evidence table. |
| Durable queue and recovery | Leased runs, heartbeats, bounded retries, lease-expiry recovery and idempotency keys. |
| Authentication | Human routes use the canonical FastAPI auth dependencies. MCP uses a service bearer token plus a tenant/workspace/actor envelope, optionally HMAC-signed. |
| No production action | No merge, deploy, release, provider call, secret change or production flag change exists in the engine. |

## Components

| Component | Location |
|---|---|
| Engine runtime, catalog, ledger, queue | `services/kdo_system_testing_engine.py` |
| Authenticated MCP adapter | `services/kdo_system_testing_mcp_adapter.py` |
| HTTP and MCP routes | `routes/kdo_system_testing_routes.py` |
| Route mount and engine initialization | `main.py` |
| Focused tests | `tests/test_kdo_system_testing_engine.py`, `tests/test_kdo_system_testing_api.py` |

## Execution modes

| Mode | Scope | Preconditions |
|---|---|---|
| `read_only` | 25 deterministic diagnostics and contract tests | `kdo.testing.mutate` to enqueue or execute; no environment restriction because no external system is touched. |
| `staging_mutation` | 31 tests: all read-only tests plus 6 sandbox/staging mutation tests | Non-production environment, `KDO_SYSTEM_TESTING_ALLOW_MUTATION=true`, and `kdo.testing.mutate`. |

`run_diagnostics` is separate from both modes: it executes immediately, in
process, and is the only path intentionally available in production.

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

## HTTP API

Base path: `/api/v1/kdo/system-testing`

| Method | Path | Authority | Purpose |
|---|---|---|---|
| GET | `/catalog` | authenticated | Catalog and boundaries. |
| POST | `/diagnostics` | authenticated | Safe read-only diagnostics. |
| GET | `/health` | authenticated | Engine, queue and chain health. |
| POST | `/runs` | workspace operator | Enqueue a run. |
| GET | `/runs` | authenticated | List workspace runs. |
| GET | `/runs/{run_id}` | authenticated | Read one run. |
| POST | `/runs/{run_id}/execute` | workspace operator | Claim and execute. |
| POST | `/runs/{run_id}/cancel` | workspace operator | Cancel a non-terminal run. |
| POST | `/recover` | workspace operator | Recover expired leases. |
| GET | `/evidence` | authenticated | List evidence and verify the chain. |
| GET | `/evidence/{evidence_id}` | authenticated | Read one evidence record. |
| POST | `/certify` | workspace operator | Build a certification manifest. |
| POST | `/mcp` | MCP service credential | JSON-RPC MCP endpoint. |

Error mapping: 400 validation or sandbox, 403 authorization, 404 not found,
409 environment or conflict, 503 engine not configured, 500 sanitized internal.

## MCP surface

See `docs/KDO_SYSTEM_TESTING_MCP_ADAPTER.md` for the protocol, headers, signature
format, schemas and examples.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `KDO_SYSTEM_TESTING_ENABLED` | enabled | Set to `false` to make routes fail closed with 503. |
| `KDO_SYSTEM_TESTING_DB_PATH` | temp directory | SQLite path. Use a durable path in a deployment. |
| `KDO_SYSTEM_TESTING_SANDBOX_ROOT` | temp directory | Root for per-run sandbox directories. |
| `KDO_SYSTEM_TESTING_ALLOW_MUTATION` | off | Explicit staging/sandbox mutation flag. |
| `KDO_SYSTEM_TESTING_MCP_TOKEN` | unset | MCP service bearer token. Unset disables MCP calls. |
| `KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET` | unset | Optional HMAC secret for the identity envelope. |

The resolved environment comes from `KDO_ENVIRONMENT`, `APP_ENV`,
`ENVIRONMENT`, and defaults to `production`. Production mutation is always
denied regardless of the flag.

## Runbook

```bash
# Focused deterministic evidence.
python -m pytest tests/test_kdo_system_testing_engine.py tests/test_kdo_system_testing_api.py -q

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
- `certification_digest` over all manifest fields except the digest itself
- `evidence_record` for the completion record
- explicit honest boundaries

The manifest certifies local deterministic contracts only. It does not certify
production readiness, live provider behaviour, database integration, deployment
or operator authorization.

## Honest limitations

1. No live Supabase, Redis, provider or deployment is contacted.
2. SQLite is a local durable store, not a multi-process production queue.
3. The sandbox is a filesystem directory, not a container or VM boundary.
4. The MCP adapter is an in-process JSON-RPC handler; transport is the host's
   responsibility.
5. The engine does not prove tenant row isolation in the platform's own
   database. It proves the testing engine's own scoping.
6. Live staging acceptance still requires an operator-run deployment with
   isolated credentials and retained evidence.
