# WP6 — Truthful Operational Readiness and Observability

Status: local proof, not a production or live-provider certification.

This phase makes readiness and status reporting describe evidence the platform
actually has. It removes optimistic defaults that treated configuration,
registration, boot wiring or a fresh process heartbeat as health.

## Contract

Readiness is a read-only projection. It never starts a worker, opens a
database connection, calls a provider, creates an intent, or grants action
authority.

| Field | Meaning |
|---|---|
| `liveness.api_process` | The API process answered. This is not readiness. |
| `api_state` | Service dependency graph state for this process mode. |
| `api_ready` | `api_state == "ready"`. |
| `platform_state` | `api_state` plus declared worker evidence. |
| `platform_ready` | `platform_state == "ready"`. |
| `services[]` | Owner-attributed service observations with freshness and evidence. |
| `workers[]` | Declared workers with configuration intent and heartbeat evidence. |
| `public_workers[]` | Worker projection without local heartbeat paths or PIDs. |
| `reasons[]` | Non-healthy evidence, never a synthetic success reason. |
| `evidence` | Counts and freshness threshold used to reach the verdict. |

The API and platform states are deliberately separate. A live API process must
not imply that background workers or dependencies are ready.

## Service readiness

Service readiness reuses `core.platform_state` and
`core.platform_state_health.build_platform_state_from_health_reports`.

- Missing owner evidence is `unknown`.
- A stale observation is `stale`.
- An unhealthy observation is `unavailable`.
- A degraded observation is `degraded`.
- A healthy observation with an unknown, stale or unavailable dependency is
  not healthy.
- A wrong provider identity or a missing timestamp is not accepted as evidence.

The asserted graph is the canonical subgraph that the current evidence can
describe: observed services plus their declared dependencies. A service this
process mode does not run is not silently promoted to healthy or failed.

Dependency probes owned by `HealthMonitorService` are included only when the
monitor has a last observed timestamp. A stale monitor snapshot is not
presented as a fresh dependency check.

## Worker readiness

Worker declarations are in `services.operational_readiness.default_worker_specs`:

| Worker | Enable evidence | Heartbeat mode | Default |
|---|---|---|---|
| `engineering-worker` | `KDO_ENGINEERING_WORKER_ENABLED` | `engineering-worker` | Disabled |
| `action-outbox` | None (not in the default Procfile) | `action-outbox` | Unverified |
| `service-workers` | `SERVICE_MODE=workers/full` | `workers` or `full` | Unverified |

Worker states are explicit:

| State | Meaning |
|---|---|
| `healthy` | Fresh heartbeat plus healthy worker health evidence. |
| `running` | Fresh heartbeat. The process wrote a timestamp; health is unverified. |
| `degraded` | Fresh heartbeat plus degraded health evidence. |
| `stale` | The last heartbeat is older than the freshness threshold. |
| `not_running` | Enabled or configured, but no heartbeat. |
| `disabled` | Configuration explicitly disables the worker. |
| `unavailable` | Heartbeat exists, but the recorded process is not alive. |
| `unknown` | Evidence conflicts, is malformed, belongs to another mode, or cannot be validated. |

Rules:

- A fresh heartbeat is never reported as `healthy`.
- A heartbeat with the wrong mode is not accepted for the worker.
- A disabled worker with a fresh heartbeat is a conflict, not a healthy worker.
- An enabled worker without a heartbeat is `not_running`, not `disabled`.
- A required worker that is only `running` makes platform readiness
  `degraded`, not `ready`.
- An optional worker that is `not_running`, `stale`, `unknown` or `unavailable`
  is listed as unverified and prevents `platform_ready`.
- A worker is required when its declaration says so or when the operator
  explicitly enabled it.

The heartbeat reader is `services.worker_heartbeat.read_heartbeat`. The
engineering worker writes `mode=engineering-worker` only when it is enabled and
running. Its disabled path remains inert and writes no heartbeat.

## Endpoint matrix

| Endpoint | Audience | Behavior |
|---|---|---|
| `GET /health` | Public | Liveness only. |
| `GET /health/live` | Public | Liveness only. |
| `GET /health/ready` | Public probe | 503 unless the API's required services have fresh healthy evidence. The payload also reports `platform_ready` and public worker states. |
| `GET /health/detailed` | Operator (protected in production) | Service reports plus the readiness contract. `unknown` is not reported as healthy. |
| `GET /api/v1/system/health` | Public | Legacy status vocabulary derived from the readiness contract. Includes readiness and worker summary. |
| `GET /api/v1/system/readiness` | Authenticated | Full evidence-backed readiness contract. |
| `GET /api/v1/health/deep` | Public | Configuration presence only. Never claims live provider health. |
| `GET /api/v1/command-center/diagnostics` | Authenticated | `boot_verified` is labelled wiring-only; `state` comes from readiness. |
| Control-plane read model | Authenticated | `observability` and `workforce` include readiness and worker evidence. |

`/health/deep` reports `configured` or `unavailable` with
`live_evidence=false`. A configured key is not a reachability probe.

`HealthMonitorService.health_check()` now returns `unknown` or `degraded` when
the last snapshot contains unverified services. It no longer returns `healthy`
just because no service is marked down. The unified health score keeps its
legacy numeric shape for compatibility, but `ok` is derived from readiness and
`overall_is_advisory=true`; the composite number alone is never a health claim.

## Bounded probes

`services.operational_readiness.bounded_dependency_probe` wraps one probe in a
hard timeout. A timeout or exception is `unknown`, never healthy. Callers
should cache probe results at the probe cadence instead of running them on
every request.

## Deterministic verification

```bash
./scripts/run_wp6_readiness.sh
```

The script runs the WP6 tests plus the existing platform-state, health-monitor,
worker-heartbeat and Command Center tests. It uses local fakes and temporary
files only. It does not run migrations, start workers, or call providers.

## Deferred, non-blocking defects

These are recorded for later work and were not changed in WP6:

1. DecisionGate cache-first revocation freshness.
2. The post-side-effect revocation/replay tradeoff.
3. The Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Further reliability hardening where evidence exists but no bounded probe
   adapter has been built yet.

## What this phase does not prove

- No production database, tenant data, provider API or external side effect is
  exercised.
- No worker is activated.
- No migration is applied.
- No deployment or live certification is claimed.
- Worker health evidence is only available when a worker exposes it. A fresh
  heartbeat proves running, not healthy.
