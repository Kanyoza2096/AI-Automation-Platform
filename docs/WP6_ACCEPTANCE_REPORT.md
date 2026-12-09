# WP6 Acceptance Report — Truthful Operational Readiness and Observability

Status: local deterministic acceptance evidence. Not a production or live-provider
certification. Independent ChatGPT review remains pending.

## Branch and evidence

- Branch: `feat/wp6-truthful-operational-readiness`
- Base: `bcd89f66b7fab3ac0e2376d8183701680a7bf04c` (WP5 HEAD)
- HEAD at verification: `7e5981541e15bbd0572cbbb62b663f6f0968e0b5`
- Ancestry: base is an ancestor of HEAD.
- Worktree: clean before the acceptance report was added.
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production Supabase access, tenant data access or provider call.

## Commands and results

### WP6 focused readiness proof

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
```

Result: **76 passed**.

The runner covers:

| Suite | Tests |
|---|---:|
| `tests/test_wp6_truthful_operational_readiness.py` | 35 |
| `tests/test_platform_state_health.py` | 14 |
| `tests/test_platform_state.py` | 9 |
| `tests/test_health_monitor_observability.py` | 4 |
| `tests/test_runtime_architecture.py` | 3 |
| `tests/test_c9_runtime_hardening.py` | 3 |
| `tests/test_v72_2_command_center_read_model.py` | 4 |
| `tests/architecture/test_vnext_platform_control_plane_read_model.py` | 3 |
| `tests/test_live_runtime_truth.py` | 1 |
| **Total** | **76** |

### WP4 regression

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
```

Result: **156 passed**.

### WP5 mission proof

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
```

Result: **199 passed**.

### Broader health/worker regression

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/test_operational_readiness.py \
  tests/test_phase3714_health_truth.py \
  tests/test_c11_8_runtime_truth.py \
  tests/test_health_monitor_observability.py \
  tests/test_platform_state.py \
  tests/test_platform_state_health.py \
  tests/test_runtime_architecture.py \
  tests/test_live_runtime_truth.py \
  tests/test_c9_runtime_hardening.py
```

Result: **49 passed**.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **352 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP6 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,052 passed, 40 skipped, 6 subtests passed**.

WP5 base worktree at `bcd89f6`, same command:

Result: **102 failed, 5,017 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP6: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+35**, exactly the new WP6 tests.

The two ignored files are untouched by WP6 and fail at collection:
`tests/test_legacy_devotional_source.py` (SyntaxError) and
`tests/test_trend_smart_sensor.py` (ImportError).

## Endpoint contract verified

| Endpoint | Verified behaviour |
|---|---|
| `/health`, `/health/live` | Liveness only. No readiness or worker-health claim. |
| `/health/ready` | 503 during boot or when API evidence is not ready; 200 when API is ready. Payload reports `api_state`, `platform_state`, `platform_ready`, workers, liveness and evidence separately. |
| `/health/detailed` | Overall status follows `platform_state`; includes readiness, services and public workers. |
| `/api/v1/system/health` | Legacy status derives from `platform_state`; includes `readiness_state`, `platform_state` and `platform_ready`. |
| `/api/v1/system/readiness` | Authenticated, read-only readiness contract. |
| `/health/deep` | Configuration presence only; `live_evidence=false`. |
| `/api/v1/command-center/diagnostics` | `LIVE` only when `platform_ready`; `DEGRADED` when API ready but platform not; boot wiring labelled wiring-only. |
| Control-plane read model | Observability and workforce include readiness and public worker evidence. |

## State semantics verified

- Service states: `healthy`, `degraded`, `unavailable`, `stale`, `unknown`.
- API states: `ready`, `degraded`, `not_ready`, `unknown`.
- Worker states: `healthy`, `running`, `degraded`, `stale`, `not_running`,
  `disabled`, `unavailable`, `unknown`.
- Heartbeat evidence: `ok`, `missing`, `invalid`, `mode_mismatch`, `stale`,
  `pid_dead`.
- A fresh heartbeat is `running`, not `healthy`.
- Missing, stale, invalid, mismatched and dead-PID heartbeats are never healthy.
- Dependency probe timeout or exception is `unknown`.
- `HealthMonitorService.health_check()` returns `unknown` or `degraded` when
  services are unverified, never `healthy`.
- `unified_health.ok` is false when readiness is unknown; the numeric score is
  advisory.
- Public worker projections omit local paths and PIDs.

## Failure behaviour exercised

- Missing heartbeat → `not_running`.
- Stale heartbeat → `stale`.
- Dead PID → `unavailable`.
- Wrong mode or invalid payload → `unknown`.
- Disabled worker with a live heartbeat → `unknown` conflict.
- Fresh heartbeat without health evidence → `running`.
- Fresh heartbeat with degraded or unhealthy health evidence → `degraded` or
  `unavailable`.
- Dependency timeout/error → `unknown`.
- Unknown service observations → `unknown` or `degraded`.
- Worker health probe rejects a dead PID.

## Residual, non-blocking defects

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Further reliability hardening where evidence exists but no bounded probe
   adapter has been built.
6. Pre-existing `HealthMonitorService._snapshot_age_seconds()` uses
   `asyncio.get_event_loop().time()` and can raise outside a running loop.
   Non-blocking for the async service; tests use the no-snapshot-age path.

## Limitations

- Cross-container PID liveness is not assumed. `pid_probe` is injectable; the
  container probe checks the local PID.
- `/health/ready` HTTP status is API-scoped by design. Platform readiness is in
  `platform_state` and `platform_ready` so a web-only deployment is not
  permanently unavailable because background workers are not co-located.
- `/health/deep` is configuration presence only, not provider reachability.
- No live deployment, real dependency probes or real worker processes were
  used.

## Verdict

WP6 local deterministic acceptance: **PASS**.

Production/live acceptance is not claimed and remains conditional on deployed
evidence for real dependency probes, real worker processes, cross-container PID
behaviour and authenticated production endpoints.
