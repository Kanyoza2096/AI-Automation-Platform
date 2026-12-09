# WP8 — Operational Resilience

Status: local deterministic proof. Not a production worker or live-provider
acceptance claim. Independent ChatGPT review remains pending.

## Branch and base

- Branch: `feat/wp8-operational-resilience`
- Base: `07d58a73ac9c9dbc16e5fdd75184ed465b497b5f` (WP7 checkpoint)
- WP7 feature commit: `cf3a0e1976cddf22afd9d589108ae03825275e84`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP8 adds a local composition harness around the WP7 durable-shape Action
Outbox boundary. It does not modify production runtime code and does not start
the Action Outbox worker.

The harness composes:

- the real `services.retry_policy.RetryConfig` and `RetryPolicy` classifier;
- the WP7 in-process `action_outbox` fake;
- a bounded execution timeout;
- cooperative cancellation through a `threading.Event`;
- terminal-state replay protection;
- explicit reconciliation after post-side-effect uncertainty;
- partial-batch reporting.

## Added files

- `tests/reliability/wp8_resilience_harness.py`
  - `ResilientOutboxRunner` with bounded retries, timeout, cancellation,
    terminal-state replay protection, batch processing and reconciliation.
- `tests/reliability/test_wp8_operational_resilience.py`
  - Eight focused tests.
- `scripts/run_wp8_resilience.sh`
  - Repeatable WP8 + WP7 + related resilience runner.

## Proofs

### Bounded retry

- Two transient `ConnectionError` failures followed by success produce
  `attempts=3`, one side effect and a terminal `succeeded` outbox row.
- Persistent retryable failure exhausts exactly three attempts and ends
  `failed`; no side effect occurs.

### Timeout and cancellation

- A handler that exceeds the execution timeout is reported as `timeout`, never
  `succeeded`. The cancellation flag is set, and the worker thread must not
  perform the side effect after the timeout is reported.
- A cancellation set before execution ends `cancelled` with zero handler calls
  and zero side effects.

### Restart and duplicate prevention

- A second runner constructed over the same outbox sees the terminal
  `succeeded` row and returns a replayed receipt without calling its handler.
- Two concurrent `process()` calls for the same intent are serialized; the
  handler runs once and both callers receive `succeeded`, with one replayed
  result.

### Post-side-effect uncertainty and reconciliation

- A handler that performs the side effect and then raises `UncertainOutcome`
  ends `reconciliation_required` after one attempt. It is not retried.
- `reconcile()` resolves the uncertainty without re-running the handler. A
  positive resolver marks the row `succeeded`; the side-effect count stays at
  one.

### Partial failure

- A two-item batch with one success and one non-retryable validation failure
  reports `partial`, with truthful success/failure counts and outbox statuses.

## Test commands and results

### WP8 focused proof

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
```

Result: **47 passed**.

The runner covers 8 WP8 tests, 7 WP7 integration tests and 32 related
recovery/retry/reconciliation tests.

WP8 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp8_operational_resilience.py
```

Result: **8 passed**.

### WP4, WP5, WP6 and WP7 baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
```

Actual results on this branch: **156**, **199**, **76** and **69 passed**
respectively.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **367 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP8 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,067 passed, 40 skipped, 6 subtests passed**.

WP7 base `07d58a7`, same command:

Result: **102 failed, 5,059 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP8: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+8**, matching the 8 WP8 tests.

## Residual defects

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP8 exercises the post-side-effect uncertainty path but does not fix the
production tradeoff. No new deferred defect is added.

## Limitations

- The runner is a local test harness, not a production worker.
- Retries execute in a worker thread because `RetryPolicy` is synchronous. The
  timeout sets a cooperative cancellation flag; Python cannot forcibly kill the
  thread. Handlers must check the flag before crossing a side-effect boundary.
- The outbox is the WP7 in-process fake, not Postgres/Supabase. Database-level
  lease fencing and multi-process duplicate suppression remain unproven.
- Reconciliation is a local resolver callback, not a production reconciliation
  job.
- No provider, Docker build, migration or production tenant data is used.

## Verdict

WP8 local deterministic acceptance: **PASS** for the bounded resilience scope.

Production/live acceptance is not claimed. Independent review remains pending.
