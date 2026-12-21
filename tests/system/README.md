# KDO organism system-proof suite (Phase 5)

This suite is the executable proof that KDO behaves as **one organism** on a
complete mission, and that its resilience boundaries stay truthful under
failure. It runs entirely in-process with deterministic doubles. It never
contacts a provider, database, queue or production system.

The suite does **not** certify production readiness. It certifies that the
local composition preserves the KDO authority boundaries.

## Stage contract

`tests/system/test_organism_end_to_end.py` runs one mission through every
spine stage and records the stages in order. A passing test proves every stage
actually ran, not only that the final value looked right.

| # | Stage | Real code exercised | Invariant asserted |
| - | --- | --- | --- |
| 1 | request | `Director.plan_objective` (via the WP9 harness) | advisory only, no tasks created, no execution started |
| 2 | admission | `MissionExecutionAuthority.require_task` | admission is required and attributed |
| 3 | decomposition | `assess_swarm_roster` + `plan_swarm` | bounded roster, one specialist per plan step |
| 4 | claims | `run_spawned_wave` + durable claim contract | each agent claimed exactly once, advisory only |
| 5 | action | canonical `DecisionGate` + governed `ActionKernel` | handler runs exactly once, replay does not repeat the side effect |
| 6 | evidence | `assemble_mission_receipt` | mission, task, decision, intent, outbox and ledger are bound |
| 7 | verification | WP-04 `EvidenceRegistry` + signed `VerificationAuthority` | only an independent signed PASS permits completion; producer self-attestation is structurally impossible |
| 8 | terminal | `Director._execute_async` | truthful `COMPLETED`; replay is idempotent |
| 9 | ooda | `record_action_outcome` + `AutonomousLoop` | execution receipts update the decision but are never promoted to verified business outcomes |

## Resilience matrix

`tests/system/test_organism_resilience.py` pins one failure mode per test.

| Failure mode | Test | Truthful outcome |
| --- | --- | --- |
| expired lease | `test_expired_lease_is_recovered_and_stale_owner_is_fenced` | a new owner recovers after expiry; the stale owner's finalize is refused |
| worker crash after side effect | `test_worker_crash_after_side_effect_recovers_without_duplicate_side_effect` | recovery replays from the ledger; the side effect happens once |
| duplicate concurrent delivery | `test_duplicate_concurrent_delivery_executes_exactly_once` | one claim, one execution; a later delivery claims nothing |
| outbox receipt missing | `test_missing_outbox_receipt_is_not_publication_proof` | `receipt_recorded_outbox_missing`, not published, not verified |
| outbox lookup unavailable | `test_unavailable_outbox_lookup_never_reports_publication` | never promoted to published or verified |
| conflicting terminal receipts | `test_conflicting_terminal_receipts_never_report_success` | `inconsistent`, not executed, not verified |
| budget exhaustion | `test_budget_exhaustion_bounds_colony_and_governed_action_still_runs` | roster capped, no over-spawn, governed action still runs |
| concurrency exhaustion | `test_oversized_or_duplicate_roster_is_rejected_before_dispatch` | oversized and duplicate rosters rejected before dispatch |
| overlapping wave | `test_overlapping_wave_for_same_mission_is_rejected` | a second wave for the same mission is rejected |
| tenant isolation | `test_task_outside_admitted_workspace_is_denied_before_side_effect` | cross-workspace task is `FLAGGED`, handler never runs |
| denied permissions | `test_denied_workspace_authorization_fails_before_adapter` | adapter never runs, wave reports `failed` with the policy reason |
| partial success | `test_partial_colony_success_is_truthful` | one completed, one failed, wave `partial` |
| uncertainty | `test_adapter_crash_is_preserved_as_outcome_unknown` | `outcome_unknown`, wave `needs_reconciliation`, never relabelled |

## What is real and what is a double

Real: Director planning, swarm assessment, deterministic planner, bounded wave
runner, mission execution authority, canonical DecisionGate, governed Action
Kernel, WP-04 evidence registry and signed verification authority, the action
outbox drainer lease protocol, and publication receipt reconciliation.

Doubles: in-process mission authority store, Supabase-shaped outbox substrate,
wave store, fake clock, and lease rows. The doubles model durable *shape*
(rows, leases, tokens, events) only. They never replace governance logic.

## Run it

```bash
python -m pytest tests/system -q -rs --import-mode=importlib
```

`--import-mode=importlib` is used because `tests/` and `tests/architecture/`
share module basenames. PR #853 adds the same flag to `pytest.ini`; this suite
also collects under the default prepend mode because it has unique basenames
and its own package `__init__.py`.

CI: `.github/workflows/kdo-organism-system-tests.yml`.

## Relationship to the broader suite

On unpatched `staging` the broad suite reports pre-existing collection errors
and failures that are unrelated to this suite:

- 5 collection errors: `tests/test_legacy_devotional_source.py` (syntax),
  `tests/test_trend_smart_sensor.py` (retired plugin), and the three
  `tests/reliability/test_wp1{1,2,3}_*.py` modules (package basename collision).
  PR #853 fixes all five.
- ~142 local failures on Python 3.13, mostly missing optional dependencies
  (`uvicorn`, `daytona`), retired modules (`services.trend_publish_bridge`) and
  stale assertions. They reproduce on `staging` and are not caused by this
  suite.

This suite has no skips and no `xfail`. A failure is a real failure.
