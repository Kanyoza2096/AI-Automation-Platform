# WP7 — Governed End-to-End Integration

Status: local deterministic proof. Not a production, deployment or live-provider
acceptance claim. Independent ChatGPT review remains pending.

## Branch and base

- Branch: `feat/wp7-end-to-end-integration`
- Base: `9a0a1887ad33627a00f6820fb000cd8efa5e7c78` (programme checkpoint on
  top of WP6 acceptance commit `29701b4`)
- WP6 ancestor: `29701b4385ceb66c8ad4abc0f84feb5a49a30ab2`
- No push, PR, merge, deploy, migration, worker activation, secret/config/flag
  change, production data access or provider side effect.

## Scope

WP7 composes existing components rather than inventing a new execution plane:

```text
organisational request / AI Brain interpretation
  -> decision + recommendation                 (IntelligenceEvidenceGraph,
                                                IntelligenceDecisionEngine)
  -> intelligence policy governance            (IntelligencePolicyGovernor)
  -> admitted ActionIntent                     (IntelligenceActionIntentAdmissionGate)
  -> Director mission admission                (MissionExecutionAuthority)
  -> bounded swarm runtime                     (run_spawned_wave)
  -> engineering-worker task handoff           (WorkerTaskHandoffRegistry)
  -> canonical authorization                   (run_action_pipeline + DecisionGate)
  -> Action Kernel durable outbox admission    (ActionKernel.enqueue)
  -> bounded outbox execution                  (ActionKernel.process_outbox_row)
  -> receipt                                   (mission/task/intent/workspace/decision)
  -> verified OODA outcome                     (record_action_outcome +
                                                verified-outcome gate)
```

The Action Outbox worker process is **not** started. The test calls
`ActionKernel.process_outbox_row` directly with an in-process durable-shape
row and lease token, which is the same kernel boundary the worker uses.

The Engineering Worker process is **not** started. The test exercises the real
worker task handoff contract and proves it is coordination-only, with
`authorization_granted=False`, `execution_requested=False` and
`provider_called=False`.

## Added files

- `tests/reliability/wp7_integration_harness.py`
  - AI Brain evidence graph, decision, recommendation and governance setup.
  - Supabase-shaped `action_outbox` / `decisions` fake with insert-conflict
    semantics and `finalize_action_outbox` handling.
  - Governed Action Kernel wiring with a recording handler.
  - Director mission-admission and capability wiring.
  - Real bounded swarm runner with a local runtime/store and an
    engineering-worker advisory specialist.
  - Real engineering-worker task handoff setup using disposable SQLite files.
  - Receipt assembly reusing the WP5 evidence shape.
- `tests/reliability/test_wp7_end_to_end_integration.py`
  - Seven focused tests.
- `scripts/run_wp7_integration.sh`
  - Repeatable WP7 + related integration runner.

## Proofs

### Governed request to outcome

The primary test proves:

- AI Brain recommendation is `APPROVED` by policy and admitted as an
  ActionIntent.
- Director mission admission is required before the capability runs.
- The real bounded swarm runner executes only the persisted specialist and
  returns `authority=advisory_only`.
- Engineering-worker handoff is coordination-only.
- Canonical `run_action_pipeline` issues a valid DecisionGate decision bound to
  the workspace and action.
- `ActionKernel.enqueue` persists one durable-shape outbox row.
- `ActionKernel.process_outbox_row` executes the handler exactly once.
- The receipt links mission, task, intent, workspace, decision, execution and
  provider object.
- Replay returns the terminal receipt and does not repeat the handler side
  effect.
- OODA learns the verified success only.

### Denial and failure

- A recommendation below the policy threshold is `REJECTED`; no ActionIntent,
  outbox row or handler call is created.
- A cross-workspace handoff is denied before the handler and before any outbox
  row is written.
- A mission without admission is `FLAGGED` with
  `mission_authority_denied:mission_admission_required`; the handler and outbox
  are untouched.
- A terminal provider failure is reported as `failed` and learned as a verified
  failure, never as success.
- An uncertain result is not verified and is not learned.
- A tampered engineering-worker handoff fails integrity validation.

## Test commands and results

### WP7 focused proof

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
```

Result: **69 passed**.

The runner covers the 7 WP7 tests plus 62 related Director, swarm,
worker-handoff, intelligence-convergence and KCPG tests.

WP7 test file alone:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -q tests/reliability/test_wp7_end_to_end_integration.py
```

Result: **7 passed**.

### WP4, WP5 and WP6 baselines

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh
```

Results:

- WP4: **156 passed**
- WP5: **199 passed**
- WP6: **76 passed**

### Director and reliability

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  tests/director tests/reliability
```

Result: **359 passed, 12 skipped, 6 subtests passed**.

This is the 352-test baseline plus the 7 WP7 tests.

### Broad suite comparison

WP7 branch:

```bash
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 python -m pytest -q \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

Result: **102 failed, 5,059 passed, 40 skipped, 6 subtests passed**.

WP7 base `9a0a188`, same command:

Result: **102 failed, 5,052 passed, 40 skipped, 6 subtests passed**.

Failure-set comparison:

- Only in WP7: **0**
- Only in base: **0**
- Inherited failures: **102**
- New failures: **0**
- Pass increase: **+7**, matching the 7 WP7 tests.

One related suite, `tests/test_phase59_single_execution_plane.py`, has an
inherited failure on the base:
`test_canonical_pipeline_has_a_kernel_managed_provider_path`. It is present on
the base and on WP7 and is not caused by this work. It is therefore excluded
from the green WP7 runner but remains in the broad comparison.

## Residual defects

The WP6 consolidated register remains open:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter.
6. `HealthMonitorService._snapshot_age_seconds()` event-loop assumption.

WP7 adds no new deferred defect.

## Limitations

- The outbox is an in-process Supabase-shaped fake, not a real Postgres/Supabase
  table. It models insert conflicts, terminal status and finalization, but does
  not prove database-level lease fencing or RPC behaviour.
- The Action Outbox worker process is not started. `process_outbox_row` is
  called directly with a lease token.
- The Engineering Worker process is not started. The real handoff contract is
  exercised, not a build or Docker run.
- The swarm specialist is a local advisory adapter, not a live LLM or worker.
- No provider HTTP, Docker build, migration or production tenant data is used.

## Verdict

WP7 local deterministic acceptance: **PASS** for the governed integration
scope.

Production/live acceptance is not claimed. Independent review remains pending.
