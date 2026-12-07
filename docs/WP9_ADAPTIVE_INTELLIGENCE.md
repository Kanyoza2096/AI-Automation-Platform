# WP9 — Adaptive Intelligence

Status: local deterministic proof. Not a production provider or live-tenant
acceptance claim. Independent review remains pending.

## Branch and base

- Branch: `feat/wp9-adaptive-intelligence`
- Base: `47982b0799da1d1ca6db3c0b30483e2dc6296fb9` (WP8 checkpoint)
- WP8 feature commit: `ae2d4b1`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP9 composes existing Director boundaries:

1. **Decomposition** — the real `Director.plan_objective` strategic-planning
   boundary converts a bounded objective into ordered advisory steps with
   dependencies. It creates no tasks, grants no authority and starts no
   execution.
2. **Complexity assessment and specialist selection** — the real
   `assess_swarm_roster` contract asks the Director model gateway for a
   complexity score and bounded advisory assignments. Only registered
   engine/capability pairs and in-scope task IDs survive validation.
3. **Bounded planning** — the real `plan_swarm` applies complexity-derived
   target size, per-task diversity, concurrency and token ceilings.
4. **Conditional spawning** — the real `run_spawned_wave` runner executes only
   already-spawned advisory agents and returns an advisory-only receipt.
5. **Stop conditions** — no spawn when the model reports no unresolved evidence
   gap; completed assignments are not repeated; unregistered specialists fail
   closed before spawn.

The model gateway and runtime are local deterministic fakes. No provider is
called.

## Added files

- `tests/reliability/wp9_adaptive_intelligence_harness.py`
  - `build_strategic_plan`, `tasks_from_plan`, `make_gateway`,
    `AdapterRegistry`, `WP9SwarmRuntime`, `run_adaptive_swarm`.
- `tests/reliability/test_wp9_adaptive_intelligence.py`
  - Seven focused tests.
- `scripts/run_wp9_adaptive_intelligence.sh`
  - Repeatable WP9 + Director planning/swarm runner.

## Proofs

### Decomposition

- A bounded objective produces two ordered advisory steps with one dependency
  edge.
- The plan is `advisory_only`, `execution_started=false`,
  `tasks_created=false`, and every step has `authority="none"`.

### Complexity assessment and registered-specialist selection

- A complexity score of 0.65 with two assignments selects two candidates and
  runs two advisory agents.
- The wave receipt is `completed`, `authority="advisory_only"` and
  `external_actions_permitted=false`.
- The prompt contains only registered adapter pairs and bounded task snapshots.

### Conditional spawn and evidence-based stop

- With prior completed findings that close the gap, the model returns
  `spawn_recommended=false`, the harness stops with `no_evidence_gap`, and no
  wave runs.
- Prior findings are included in the assessment prompt.

### Fail-closed selection

- An unregistered engine/capability assignment is rejected with
  `outside_registered_scope` before any spawn.
- A completed assignment is rejected with `assignment_already_covered`; the
  follow-up wave does not repeat it.

### Budgets and stop conditions

- A parallel cap of one selects one agent and defers the other with
  `cap_hit:max_parallel_agents`.
- A token ceiling of 1,000 selects one 800-token agent, defers the other with
  `cap_hit:max_total_estimated_tokens`, and records the stop reason.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp9_adaptive_intelligence.sh
```

Result: **53 passed** (7 WP9 + 46 Director planning/swarm tests).

WP9 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp9_adaptive_intelligence.py
```

Result: **7 passed**.

### WP4–WP8 regression baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
```

Actual results: **156**, **199**, **76**, **69** and **47 passed**.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **374 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP9 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,074 passed, 40 skipped, 6 subtests passed**.

WP8 base `47982b0`, same command:

Result: **102 failed, 5,067 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP9: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+7**, matching the 7 WP9 tests.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP9 limitations:

- The model gateway is a deterministic local fake. Real model quality and
  provider failure behavior remain unproven.
- Decomposition is the existing Director strategic-plan boundary. No new
  production decomposition engine was invented.
- The runtime is a local fake. Durable multi-process swarm admission remains
  covered by the existing Director worker-wave tests, not by a live service.
- No production tenant, provider, worker or database is used.

## Verdict

WP9 local deterministic acceptance: **PASS** for the bounded adaptive-
intelligence scope.

Production/live acceptance is not claimed. Independent review remains pending.
