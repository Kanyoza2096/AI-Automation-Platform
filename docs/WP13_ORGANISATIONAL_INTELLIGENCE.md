# WP13 — Organisational Intelligence

Status: local deterministic proof. Not a production/live acceptance claim.
Independent review remains pending.

## Branch and base

- Branch: `feat/wp13-organisational-intelligence`
- Base: `6d73f36eaf15bfe4d6eae5ee0898915696ef7518` (WP12 checkpoint)
- WP12 feature commit: `d3afa5e`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP13 proves the existing workspace-scoped organisational intelligence surfaces:

- durable active objective context,
- objective binding and fail-closed missing context,
- provenance-aware advisory memory,
- operational objective projection,
- and measurable outcome attribution.

The proof uses a fake objective table and in-memory registries. It does not use
production Supabase, real tenant data, provider APIs or external side effects.

## Added files

- `tests/reliability/test_wp13_organisational_intelligence.py`
  - Nine focused tests.
- `scripts/run_wp13_organisational_intelligence.sh`
  - Repeatable WP13 + existing objective/memory/knowledge runner.

## Proofs

### Durable active objective context

- `resolve_active_objective_context` selects the latest active objective for
  the requested workspace from the durable objective table.
- The context carries objective ID, workspace ID, state, envelope ID,
  observation time and a canonical fingerprint.
- `authority` is always `none`.

### Fail-closed missing or cross-workspace context

- An empty objective table returns `None`.
- Validating the context against another workspace raises
  `objective context workspace mismatch`.
- Binding a candidate with no context marks
  `objective_binding_status="missing"`, sets `status="review_required"` and adds
  `active_business_objective_required`.

### Objective binding

- A tenant-matched context binds the candidate to `objective-org` without
  granting authority.

### Provenance-aware advisory memory

- Memory records workspace, agent, kind, subject, content, source, confidence
  and metadata.
- The source and metadata preserve mission/task/intent provenance.
- Recall is `advisory=True`; `usable_context` exposes no authority or execution
  fields.
- Revoked and expired memories are not recalled.
- Conflicting memories are withheld unless conflicts are explicitly requested.

### Tenant isolation

- A memory registry rejects a cross-workspace identity registry.

### Operational objective projection

- A plan objective projects as `available` with success criteria and
  constraints.
- Missing plan data projects as `unavailable`.
- Both projections are `advisory_only=True` and
  `execution_authority_granted=False`.

### Measurable outcomes

- A DecisionGate decision records a success outcome with score `0.87`.
- The decision metadata retains `objective_id`, `mission_id` and `task_id`, and
  the decision remains workspace-scoped.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp13_organisational_intelligence.sh
```

Result: **51 passed** (9 WP13 + 42 existing objective/memory/knowledge tests).

WP13 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp13_organisational_intelligence.py
```

Result: **9 passed**.

### WP4–WP12 regression baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp9_adaptive_intelligence.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp10_mission_control.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp11_ooda_learning.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp12_controlled_autonomy.sh
```

Actual results: **156**, **199**, **76**, **69**, **47**, **53**, **96**, **29**
and **37** passed.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **402 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP13 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,102 passed, 40 skipped, 6 subtests passed**.

WP12 base `6d73f36`, same command:

Result: **102 failed, 5,093 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP13: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+9**, matching the 9 WP13 tests.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP13 limitations:

- The objective table is a deterministic fake; no Supabase or migration is
  used.
- Memory is in-process. Durable memory persistence is covered by existing
  repository tests, not by a live service.
- The proof does not introduce new organisational-intelligence architecture; it
  exercises existing objective, memory and projection components.
- No production tenant, provider, worker or database is used.

## Verdict

WP13 local deterministic acceptance: **PASS** for the workspace-scoped
organisational-intelligence scope.

Production/live acceptance is not claimed. Independent review remains pending.
