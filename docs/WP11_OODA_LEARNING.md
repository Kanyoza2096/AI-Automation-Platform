# WP11 — OODA Learning

Status: local deterministic proof. Not a production/live acceptance claim.
Independent review remains pending.

## Branch and base

- Branch: `feat/wp11-ooda-learning`
- Base: `2937a30512c6800f985e22e383d2388409562cc3` (WP10 checkpoint)
- WP10 feature commit: `6e846db`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP11 proves the existing outcome-feedback and OODA boundaries accept only
verified outcomes, preserve decision provenance on the feedback record, and
learn success, failure and partial outcomes without turning an unverified claim
into knowledge.

## Added files

- `tests/reliability/test_wp11_ooda_learning.py`
  - Five focused tests.
- `scripts/run_wp11_ooda_learning.sh`
  - Repeatable WP11 + existing OODA/outcome runner.

## Proofs

### Verified outcome with provenance

- A canonical DecisionGate decision is issued for one workspace.
- `record_action_outcome` stores the outcome and provenance metadata
  (`mission_id`, `task_id`, `intent_id`, `execution_id`, `workspace_id`) on the
  decision.
- The OODA loop learns the outcome only after `deliver_verified_outcome`
  receives a verified receipt, incrementing
  `verified_outcomes_learned` exactly once and recording outcome/score.

### Unverified claim withheld

- A non-authoritative pending result delivered as unverified does not increment
  learning and leaves the decision-history entry without an outcome.

### Cross-workspace rejection

- An outcome for a decision owned by `ws-owner` submitted for `ws-attacker`
  raises `PermissionError` before the decision outcome or metadata changes.

### Failure and partial outcomes

- Verified failure is learned as `failure` with score `0.0` and
  `success=False`.
- Verified partial is learned as `partial` with score `0.5` and
  `success=False`.
- Neither is relabelled as success.

### Missing decision identity

- A verified claim without a matching decision identity is withheld.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp11_ooda_learning.sh
```

Result: **29 passed** (5 WP11 + 24 existing OODA/outcome tests).

WP11 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp11_ooda_learning.py
```

Result: **5 passed**.

### WP4–WP10 regression baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp9_adaptive_intelligence.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp10_mission_control.sh
```

Actual results: **156**, **199**, **76**, **69**, **47**, **53** and **96
passed**.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **382 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP11 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,082 passed, 40 skipped, 6 subtests passed**.

WP10 base `2937a30`, same command:

Result: **102 failed, 5,077 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP11: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+5**, matching the 5 WP11 tests.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP11 limitations:

- Provenance is stored on the DecisionGate outcome feedback record. The
  in-memory OODA decision-history entry stores decision/outcome/score, not a
  duplicate copy of mission/task/intent identifiers.
- Duplicate delivery of the same verified outcome is not deduplicated by the
  in-memory loop. A retry can increment the learning counter again. This is a
  non-blocking reliability-hardening item, not a governance bypass.
- The loop is local and in-memory. Durable multi-process learning remains
  covered by the existing persistence tests, not by a live service.
- No production tenant, provider, worker or database is used.

## Verdict

WP11 local deterministic acceptance: **PASS** for the verified-outcome
learning scope.

Production/live acceptance is not claimed. Independent review remains pending.
