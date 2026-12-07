# WP12 — Controlled Autonomy

Status: local deterministic proof. Not a production/live acceptance claim.
Independent review remains pending.

## Branch and base

- Branch: `feat/wp12-controlled-autonomy`
- Base: `bdf3c85c33fde93f40e72885786caf092c9eada3` (WP11 checkpoint)
- WP11 feature commit: `aa44be6`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP12 proves the existing bounded-autonomy controls:

- autonomy modes and action allowlists,
- workforce budgets,
- envelope suspension/revocation as a kill switch,
- human takeover and escalation,
- and the audit trail carried by canonical fingerprints.

The proof composes existing components. It does not grant execution authority,
activate the Engineering Worker or Action Outbox worker, or call a provider.

## Added files

- `tests/reliability/test_wp12_controlled_autonomy.py`
  - Eleven focused tests.
- `scripts/run_wp12_controlled_autonomy.sh`
  - Repeatable WP12 + existing autonomy/budget/takeover runner.

## Proofs

### Autonomy envelope is declarative

- `BusinessAutonomyEnvelope` always reports `authority="none"`,
  `execution_effect="none"`, `approval_effect="none"` and `policy_effect="none"`.
- `evaluate_envelope_for_action` returns `requires_authoritative_recheck=True`
  even for a declared low-risk action.
- `EXECUTE` mode without an explicit non-empty action allowlist is rejected.

### Action and risk boundaries

- An undeclared action is ineligible with `action_not_declared`.
- A high-risk action is ineligible with `risk_exceeds_envelope` and
  `approval_required_by_envelope`.
- No boundary check grants authority.

### Kill switch

- An active envelope permits a declared low-risk action.
- Replacing its state with `SUSPENDED` or `REVOKED` makes the same action
  ineligible with `envelope_not_active`.
- The envelope fingerprint changes with state, preserving a canonical audit
  trail.

### Budgets

- A budget records actions and cost.
- Reaching the action limit marks the budget `EXHAUSTED`.
- Further checks are blocked with `budget_exhausted` and
  `authority_granted=False`.
- A budget registry rejects a cross-workspace identity registry.

### Human override and escalation

- A high-risk takeover case is created, claimed by a human, and resolved with
  `ESCALATE`.
- The resolved case records the disposition, human note and a stable
  fingerprint.
- `handoff_context` is `advisory_only=True` and `authority_granted=False`.
- Pending cases are empty after resolution.
- An unclaimed human cannot resolve the case.

## Test commands and results

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
  ./scripts/run_wp12_controlled_autonomy.sh
```

Result: **37 passed** (11 WP12 + 26 existing autonomy/budget/takeover tests).

WP12 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp12_controlled_autonomy.py
```

Result: **11 passed**.

### WP4–WP11 regression baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp8_resilience.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp9_adaptive_intelligence.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp10_mission_control.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp11_ooda_learning.sh
```

Actual results: **156**, **199**, **76**, **69**, **47**, **53**, **96** and
**29** passed.

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **391 passed, 12 skipped, 6 subtests passed**.

### Broad suite comparison

WP12 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,093 passed, 40 skipped, 6 subtests passed**.

WP11 base `bdf3c85`, same command:

Result: **102 failed, 5,082 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP12: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+11**, matching the 11 WP12 tests.

## Residual defects and limitations

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP12 limitations:

- The proof uses in-memory registries. Durable persistence is covered by the
  existing registry tests, not by a live service.
- Envelope suspension/revocation is the bounded kill switch at the objective
  envelope. A process-wide kill switch is not introduced or activated here.
- The proof does not run a full `BoundedAutonomousOperationsRegistry` workflow;
  existing WP7/WP8/WP9 proofs cover governed execution handoff.
- No production tenant, provider, worker or database is used.

## Verdict

WP12 local deterministic acceptance: **PASS** for the controlled-autonomy
boundary scope.

Production/live acceptance is not claimed. Independent review remains pending.
