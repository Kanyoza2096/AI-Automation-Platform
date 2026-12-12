# KDO System Testing Engine — Implementation and Certification Report

## Executive result

The KDO System Testing Engine runtime, authenticated MCP adapter, HTTP routes,
immutable evidence ledger, durable queue/recovery and certification manifest are
implemented with deterministic local evidence.

**This is a local deterministic certification, not a production-readiness
claim.** No live database, provider, deployment, merge, release or production
flag was contacted or changed.

## Changes delivered

- `services/kdo_system_testing_engine.py` — independent runtime with a 31-test
  catalog, read-only production diagnostics, isolated staging/sandbox mutation,
  per-workspace SHA-256 evidence chain, SQLite-trigger immutability, leased queue
  with idempotency and bounded retry, recovery, scope/role/tenancy enforcement
  and deterministic certification manifests. Queued execution and certification
  are gated by an explicit durable-persistence contract and fail closed in
  ephemeral or multi-instance mode.
- `services/kdo_system_testing_mcp_adapter.py` — authenticated JSON-RPC 2.0 MCP
  adapter with eleven tool schemas, bearer-token authentication, mandatory
  HMAC-signed identity envelope, nonce replay rejection, rate limiting, audit
  evidence and stable error codes.
- `services/kdo_system_testing_integrations.py` — read-only subsystem
  integration adapter. It probes explicitly configured KDO targets with bounded
  `GET`/`HEAD`, a normalized host allowlist, resolved-address validation,
  connection pinning to the validated IP, redirect rejection, TLS 1.2+, timeout
  and response-size caps, and secret redaction. Missing or undocumented targets
  are `NOT_CONFIGURED`/`NOT_TESTED`, never `PASS`.
- `routes/kdo_system_testing_routes.py` — authenticated HTTP surface plus the
  `/api/v1/kdo/system-testing/mcp` endpoint.
- `main.py` — mounts the router and initializes the engine from environment
  configuration. Mutation remains fail-closed.
- `tests/test_kdo_system_testing_engine.py`,
  `tests/test_kdo_system_testing_api.py` and
  `tests/test_kdo_system_testing_integrations.py` — 83 deterministic tests.
- `docs/KDO_SYSTEM_TESTING_ENGINE.md`,
  `docs/KDO_SYSTEM_TESTING_MCP_ADAPTER.md` and
  `docs/KDO_SYSTEM_TESTING_CERTIFICATION.json`.

## Validation results

| Check | Result |
|---|---|
| Pytest: `tests/test_kdo_system_testing_engine.py` | **20 passed** |
| Pytest: `tests/test_kdo_system_testing_api.py` | **28 passed** |
| Pytest: `tests/test_kdo_system_testing_integrations.py` | **35 passed** (mock transport, no external network) |
| Pytest total | **83 passed, 1 warning** |
| Related existing KDO tests | **25 passed** (`test_kdo_engineering_worker_web.py`, `test_kdo_engineering_workload_identity_client.py`, `test_prompt_builder_kdo_contract.py`) |
| Certification catalog tests executed | **31** (25 read-only, 6 staging mutation; not pytest tests) |
| Read-only certification | **25/25 passed** |
| Staging mutation certification | **31/31 passed** |
| Flake8 (changed modules) | clean |
| Bandit (changed modules) | no findings |
| Route wiring/contract audits | clean; `/api/v1/kdo/system-testing/readiness` registered |
| Evidence chain verification | valid after append, tamper attempt and staging run |
| Sandbox cleanup | verified after every mutation run |
| Python compilation | passed for all changed modules |
| Certification bundle | `docs/KDO_SYSTEM_TESTING_CERTIFICATION.json` |

Run:

```bash
python -m pytest tests/test_kdo_system_testing_engine.py tests/test_kdo_system_testing_api.py tests/test_kdo_system_testing_integrations.py -q
python -m flake8 --max-line-length=120 services/kdo_system_testing_engine.py services/kdo_system_testing_integrations.py services/kdo_system_testing_mcp_adapter.py routes/kdo_system_testing_routes.py
python -m bandit -q -r services/kdo_system_testing_engine.py services/kdo_system_testing_integrations.py services/kdo_system_testing_mcp_adapter.py routes/kdo_system_testing_routes.py
```

## Persistence and deployment readiness

No shared database adapter is configured for this subsystem. The existing
platform database abstractions are domain-specific Postgres repositories that
require migration-managed schemas and injected connection factories; the testing
engine does not reuse them and does not apply migrations. Its only store is
SQLite.

| Mode | Selection | Queued execution | Certification |
|---|---|---|---|
| `ephemeral` | No explicit `KDO_SYSTEM_TESTING_DB_PATH`, durable flag off, or `:memory:` | Disabled | Disabled |
| `durable_local` | Explicit path plus `KDO_SYSTEM_TESTING_DURABLE_PERSISTENCE=true`, one instance | Enabled | Enabled |
| multi-instance durable | Instance count greater than one | Disabled | Disabled |
| `probe` | Internal temporary engines used by catalog tests | Enabled | Enabled |

`GET /readiness`, `GET /health`, `POST /diagnostics` and the certification
manifest expose `persistence.mode`, `durable`, `adapter`, `db_path_kind`,
`db_filename`, `shared_across_processes: false`,
`shared_db_adapter_available: false`, `queued_execution_enabled`,
`certification_enabled`, `deployment_ready`, `reason`, `instance_count` and
`live_migrations_applied: false`.

Disabled capabilities return HTTP 503 and MCP error `-32006`. Health reports
`degraded` whenever queued execution or certification is disabled. Read-only
diagnostics and subsystem probes remain available. This is a fail-closed
deployment boundary, not a claim of shared or multi-instance durability.

## Security review

| Area | Finding | Resolution |
|---|---|---|
| MCP identity trust | HMAC authenticates the envelope, not the issuer. A caller holding the shared secret could assert a tenant, workspace, role or scope. | The adapter requires a server-side actor registry (`KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES`) binding each actor to one `tenant_id`, one `workspace_id` and one role. Unknown actors, role-only entries, tenant/workspace substitution and role/scope elevation are rejected. The engine principal is built from the registry binding, not from the signed envelope. The docs and report state that the signing secret and bearer token must stay inside a trusted internal signer or gateway. |
| Replay state | Nonce and rate-limit state is process-local. | Documented explicitly. Health and certification expose `replay_protection: in_process`. If `KDO_SYSTEM_TESTING_INSTANCE_COUNT > 1`, the adapter fails closed unless the operator sets `KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE=true`, which only acknowledges the limitation. |
| SSRF | A hostname allowlist alone does not stop DNS rebinding or private/metadata resolution. | The adapter resolves the host, validates every returned address, rejects metadata/link-local/multicast/reserved/unspecified and IPv4-mapped unsafe addresses, gates private and loopback addresses behind explicit flags, then pins the connection to the validated IP while keeping hostname SNI and certificate checks. Redirects stay disabled and proxies are bypassed. |
| Route authorization | Mutation and certification checks must be consistent. | Catalog, diagnostics, health, integrations, run reads and evidence reads require read scope. Enqueue, execute, cancel and recover require workspace operator plus mutate. Certification requires operator plus certify. Cancel and evidence routes now go through engine scope checks instead of calling stores directly. |
| Catalog disclosure | `/catalog` must not expose target endpoints or tokens. | `/catalog` returns an integration summary only. Endpoint detail stays on `/integrations`; tokens are never rendered. A regression test asserts that neither the endpoint nor the token appears in `/catalog`. |

## Authorization boundaries

| Operation | Requirement |
|---|---|
| Catalog, diagnostics, health, reads | authenticated principal with `kdo.testing.read` |
| Enqueue, execute, cancel, recover | workspace operator with `kdo.testing.mutate` |
| Certification | `kdo.testing.certify` |
| Staging mutation | non-production environment, `KDO_SYSTEM_TESTING_ALLOW_MUTATION=true`, and mutate scope |
| MCP | service bearer token plus mandatory signed tenant/workspace/actor envelope; effective role and scopes come from the server actor registry |

Explicit scopes cannot exceed the role's authority. Cross-workspace queue and
evidence reads return not found.

## Evidence model

- Per-workspace SHA-256 hash chain, sequence-numbered from one.
- SQLite triggers reject `UPDATE` and `DELETE`.
- Verification reports `sequence_gap`, `payload_digest_mismatch` or
  `hash_chain_mismatch`.
- MCP calls append an audit record with argument keys and a digest, never
  argument values.
- Certification manifests carry a deterministic digest and an explicit
  `authority: none` boundary.

## Honest limitations

1. No live Supabase, Redis, provider or deployment was contacted.
2. SQLite is not a multi-process production queue. Multi-instance deployments
   fail closed for queued execution and certification because no shared adapter
   is configured.
3. The sandbox is a filesystem directory, not a container or VM.
4. Tenant isolation is proven for the testing engine's own stores, not for the
   platform database.
5. The MCP adapter is an in-process handler; the HTTP route supplies transport.
6. Live staging acceptance remains an operator-run step with isolated
   credentials and retained evidence.
7. No subsystem target is configured by default. Local runs report
   `NOT_CONFIGURED` or `NOT_TESTED`; they do not certify a live KDO subsystem.
8. Live subsystem probes are a separate read-only surface and are not part of
   the local certification pass count.
9. The adapter authenticates the envelope, not the issuer. It relies on a
   trusted internal signer or gateway that alone holds the bearer token and
   signing secret. If that boundary is absent, the deployment must not expose
   `/mcp` to untrusted clients.
10. Nonce replay tracking and rate limiting are process-local. A multi-instance
    deployment must fail closed or terminate MCP at a gateway that enforces
    replay protection and rate limits.
11. Address validation and connection pinning cover the probe transport, not
    arbitrary outbound traffic elsewhere in the platform. Egress controls remain
    a deployment responsibility.

## CI baseline evidence

The PR's focused workflows also run two suites outside this change:

- `tests/engineering_vertical/test_worker_composition.py` (8 focused-test
  failures in the Engineering Vertical workflow).
- `tests/test_v71_19_agent_registry_postgres_repository.py` (Agent Registry
  persistence/workload identity workflow).

GitHub Actions has no Engineering Vertical or Agent Registry run for base SHA
`30c43180372baaec9198778a7157e499403d1883`; a query of workflow runs for that
SHA returns only unrelated connector/schema workflows. The evidence is therefore
a clean local worktree at that exact SHA, compared with the PR head:

```bash
git worktree add /tmp/kdo-base 30c43180372baaec9198778a7157e499403d1883
cd /tmp/kdo-base && git rev-parse HEAD
# 30c43180372baaec9198778a7157e499403d1883

python -m pytest tests/engineering_vertical/test_worker_composition.py -q
# base: 8 failed, 3 passed
python -m pytest tests/test_v71_19_agent_registry_postgres_repository.py -q
# base: 2 failed, 24 passed, 1 skipped
```

The same commands at the PR head produce identical results:

```bash
cd /workspace/project/AI-Automation-Platform && git rev-parse HEAD
# PR head SHA

python -m pytest tests/engineering_vertical/test_worker_composition.py -q
# head: 8 failed, 3 passed
python -m pytest tests/test_v71_19_agent_registry_postgres_repository.py -q
# head: 2 failed, 24 passed, 1 skipped
```

The final head CI logs report Engineering Vertical `8 failed, 1290 passed,
1 skipped` (https://github.com/Kanyoza2096/AI-Automation-Platform/actions/runs/48986624679)
and Agent Registry `2 failed, 160 passed`
(https://github.com/Kanyoza2096/AI-Automation-Platform/actions/runs/48986624465).
The pass count rose from 1287 to 1290 because this review added three MCP
identity-binding tests; the failing test set is unchanged. The failures are the
same baseline tests, not regressions from this PR. This PR does not modify the
Engineering Worker, its bootstrap, the Agent Registry repository, or any
production flag.

## Remaining work before production acceptance

1. Provision an explicit durable database path and set
   `KDO_SYSTEM_TESTING_DURABLE_PERSISTENCE=true` for a single-instance staging
   runtime, or add a reviewed shared database adapter before multi-instance use.
2. Run the staging mutation certification in an isolated staging deployment.
3. Retain the certification manifest, evidence head and operator approval.
4. Independently review the MCP token distribution and HMAC envelope.
5. Verify ingress rate limiting and authentication at the deployed edge.
6. Confirm the production environment remains mutation-disabled.
7. Run the subsystem probes against an explicitly authorized non-production
   target with operator-supplied configuration and retain the result digests.

## Closure statement

The engine is implemented, tested and locally certified for deterministic
contracts. It is deliberately not represented as production-ready, deployed or
live-integration-verified.
