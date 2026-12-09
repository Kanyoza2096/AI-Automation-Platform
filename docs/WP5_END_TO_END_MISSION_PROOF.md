# WP5 — First End-to-End Mission Proof

Status: local WP5 test/harness/documentation work only. No push, PR, merge,
deploy, migration, secret/config/feature-flag change, worker activation, or
production data access was performed.

This is a deterministic, local-fake proof of the canonical mission lifecycle.
It is **not** a production or live acceptance claim.

## Branch and base

- Branch: `feat/wp5-end-to-end-mission-proof`
- Base commit (verified): `8063577f3162dbff51f2efd5d86b29b2a899b89e`
  (`feat/wp4-regression-reconciliation` HEAD)
- Ancestry verified before work: `git merge-base --is-ancestor <base> HEAD`.
- Working tree was clean at the base before changes.
- WP1-WP4 were not amended. No production source, API, schema, migration,
  Procfile, Render service, or feature flag was modified.

## Scope

WP5 proves the following canonical lifecycle with real governance components on
local fakes:

```text
organisational request
  -> planning / decomposition            (build_strategic_plan, advisory only)
  -> mission admission                   (MissionExecutionAuthority + admission store)
  -> DecisionGate approval               (valid action/workspace-bound decision)
  -> Director orchestration              (Director._execute_async)
  -> mission runtime / agent task        (MissionOrchestrationRuntime.execute_approved_task)
  -> governed Action Kernel execution    (ActionKernel inline governed path)
  -> durable evidence / receipt          (outbox intent row + execution ledger receipt)
  -> OODA outcome / feedback             (record_action_outcome + verified-outcome gate)
```

Two complementary proofs are included because the canonical architecture has two
execution owners (see `docs/architecture/KDO_MISSION_EXECUTION_AUTHORITY.md`):

1. **Legacy Director mission task path** — a linear chain from organisational
   request through Director orchestration to the governed Action Kernel and
   OODA. This is the `Director._execute_async` mission runtime for a legacy
   admission, and it is the primary end-to-end trace.
2. **Mission Runtime v2 path** — `MissionOrchestrationRuntime.execute_approved_task`
   runs a registered advisory engine adapter and persists bounded evidence. It
   proves v2 admission, agent-task execution, evidence provenance, replay, and a
   truthful partial outcome.

The two owners are never mixed for the same mission; a v2-owned mission is not
executed by the legacy path (WP3 invariant, re-exercised here).

## Added files

- `tests/reliability/wp5_mission_proof_harness.py`
  - deterministic durable outbox substrate (Supabase-shaped, in-process);
  - governed Action Kernel wiring bound to a Director `ACTION_KERNEL` capability;
  - in-process Mission Runtime v2 store + recording advisory adapter;
  - mission receipt/evidence assembly;
  - verified-outcome derivation and OODA delivery gate.
- `tests/reliability/test_wp5_end_to_end_mission_proof.py`
  - 16 focused end-to-end tests.
- `scripts/run_wp5_mission_proof.sh`
  - repeatable focused WP5 + Director/reliability command.
- `docs/WP5_END_TO_END_MISSION_PROOF.md` (this report).

No existing test, fixture, or production module was edited.

## What the proof demonstrates

### Canonical authority

- `MissionExecutionAuthority.require_task` resolves the owner before dispatch.
- A legacy admission yields `owner=legacy_director` and
  `admission_source=director_mission_admissions`.
- A task outside the admission `task_ids` is denied
  (`task_not_in_mission_admission`).
- A v2 mission inactive or absent is denied before adapter lookup
  (`mission_not_active`, `mission_runtime_admission_required`).

### Handoffs

- Organisational objective → validated advisory plan (no tasks, no execution).
- Director capability → governed Action Kernel handler.
- Mission Runtime → registered advisory adapter.
- DecisionGate → Action Kernel authorization at the execution boundary.
- Action Kernel → execution ledger receipt → OODA feedback.

### Workspace binding

- The DecisionGate decision is bound to the task workspace; a decision issued
  for another workspace never authorizes execution.
- The Director task, outbox intent row, execution ledger record, mission event,
  and adapter context all carry the same workspace id.

### Evidence provenance

The assembled receipt links every identity:

```text
mission_id, task_id, workspace_id, decision_id,
intent_id (kernel == outbox), execution_id (kernel == outbox == ledger),
provider, provider_object_id, outbox status, ledger status/action/key
```

Mission Runtime v2 events carry `mission_id`, `task_id`, `workspace_id`,
`correlation_id`, and bounded evidence refs (`engine.evidence.submitted`).

### Truthful statuses

- Valid decision + concrete provider object ID → `succeeded` / Director
  `COMPLETED`.
- Provider "success" without an object ID → Action Kernel `uncertain`,
  intent projection `reconciliation_required`, Director `FAILED`.
- Mission Runtime contribution `partial` → `task.blocked`, contribution
  `partial` (never `completed`/success).
- Runtime adapter `unavailable` is not treated as an outcome.

### No duplicate side effects on replay

- Inline Action Kernel replay with the same idempotency key returns
  `replayed=True` and does not invoke the handler again.
- Forcing the Director task back to `APPROVED` and re-orchestrating still
  returns `replayed=True`; the handler call count stays 1.
- Mission Runtime replay returns the persisted contribution with
  `source_metadata.replayed=True`; the adapter call count stays 1 and no second
  event is appended.

### Valid vs denied authorization

- A valid DecisionGate decision reaches the handler exactly once.
- Forged, revoked, expired, wrong-action, and wrong-workspace decisions never
  reach the handler and never persist an executable intent.
- Mission admission alone is not authorization; the decision is independently
  revalidated by the Action Kernel.

### OODA receives a verified outcome, not an unverified claim

- `verified_outcome_from_kernel_result` requires both a `succeeded` status and
  the canonical receipt (`execution_id` + `intent_id`).
- `verified_outcome_from_contribution` accepts `completed`/`partial`/`failed`
  and withholds `unavailable`.
- `AutonomousLoop._handle_workforce_execution_result` withholds
  `verified_outcome=False` and withholds verified claims without
  `outcome_evidence`; only a verified claim with evidence increments
  `verified_outcomes_learned`.
- An uncertain Action Kernel result is never recorded as a successful decision
  outcome and never learned as success.

### Failure / partial outcome

- Uncertain provider result (failure path) is exercised end to end.
- Mission Runtime `partial` contribution is exercised; OODA learns it as
  `partial`, not `success`.

## Commands and results

Base verification (before work):

```text
git rev-parse HEAD                          -> 8063577f3162dbff51f2efd5d86b29b2a899b89e
git ls-remote origin feat/wp4-...           -> 8063577f3162dbff51f2efd5d86b29b2a899b89e
git status --porcelain                       -> clean
scripts/run_wp4_regression.sh                -> 156 passed
```

WP5 verification:

```bash
scripts/run_wp5_mission_proof.sh
# 199 passed

python -m pytest -q tests/reliability/test_wp5_end_to_end_mission_proof.py
# 16 passed

scripts/run_wp4_regression.sh
# 156 passed (unchanged)
```

Focused Director/reliability suites also remained green
(`test_director_mission_runtime.py`, `test_director_execution_governance.py`,
`test_wp3_mission_execution_authority.py`,
`test_wp3_durable_outbox_decision_authorization.py`,
`test_wp1_wp3_cross_phase_certification.py`).

## Broad-suite comparison (inherited vs new)

Same broad command and the same two intentionally excluded collection-broken
files as WP4:

```bash
python -m pytest -q tests \
  --ignore=tests/test_legacy_devotional_source.py \
  --ignore=tests/test_trend_smart_sensor.py
```

| Phase | Failed | Passed | Skipped |
|---|---:|---:|---:|
| WP4 base (`8063577`) | 103 | 5000 | 40 |
| WP5 HEAD | 102 | 5017 | 40 |

Accounting:

- **+16** new WP5 tests, all passing.
- **0** new failures introduced.
- **+1** inherited baseline failure now passes in this environment:
  `tests/architecture/test_vnext_connector_fabric_read_model.py::test_route_is_read_only_and_workspace_scoped_from_backend_context`.
  It passes in isolation at WP5 HEAD and is independent of WP5 (no route or
  read-model code was touched). It is classified as inherited,
  environment-sensitive baseline variance, not a WP5 change.
- The remaining **102** failures are the pre-WP1 inherited baseline failures
  documented in `docs/WP4_REGRESSION_RECONCILIATION.md`.

## Residual defects (deferred, non-blocking)

WP5 does not fix these and does not derail into them:

1. DecisionGate cache-first revocation/consumption freshness.
2. Post-side-effect receipt replay trade-off.
3. Gmail raw provider HTTP boundary-audit failure.
4. Approval-metadata documentation mismatch (approval metadata is not cleared
   on decision-denial holds, contrary to the current authority/defect-register
   documentation).
5. Decision consumption / single-use semantics are not enforced by the Action
   Kernel.
6. Staging/production deployment, migration, two-worker, and receipt
   reconciliation evidence remains unavailable in this workspace.
7. Other non-blocking reliability hardening (drainer deployment topology,
   real provider reconciliation after a live drain).

No authorization bypass, tenant isolation flaw, data corruption, duplicate
irreversible/financial side effect, or governance inversion was discovered.

## Explicit non-claims

- No production or live acceptance is claimed.
- No migration was applied.
- No Engineering Worker or Action Outbox drainer was activated.
- No production Supabase/Postgres, real tenant/customer data, real provider API,
  or external side effect was used.
- The proof uses local fakes that model durable shape, not a live database.

## WP5 acceptance verdict

**PASS for the WP5 end-to-end mission-proof scope.**

Evidence:

- The full canonical lifecycle is exercised deterministically on local fakes.
- Canonical authority, handoffs, workspace binding, evidence provenance,
  truthful statuses, valid DecisionGate authorization, denied-admission
  blocking, exactly-once side effects on replay, receipt identity linkage, and
  the verified-outcome OODA gate are all asserted.
- Failure (uncertain) and partial outcomes are exercised.
- WP4 regression is unchanged (156 passed).
- Broad-suite failure set has **zero new failures**; the delta is 16 new passing
  WP5 tests plus one environment-sensitive inherited baseline item now passing.
- No production code, API, schema, or worker lifecycle was changed.
