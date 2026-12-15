# UDO/KDO Unified Roadmap Execution Register

**Status:** canonical programme coordination register (documentation only)
**Audit snapshot:** `staging` at `7d7369e9bca6759fa4a2ab2d238d30c6c24dbdcd` (2026-12-15)
**Phase authority:** `docs/architecture/KDO_SWARM_MISSION_ROADMAP.md` §3 and §4
**Architecture authority:** `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_TARGET_ARCHITECTURE.md`
**Readiness baseline:** `docs/architecture/udo_readiness_baseline.json`
**Rule:** this register records status. It does not authorize runtime, schema, policy, flag, secret, deployment, merge or production changes. Each work package remains its own bounded change with its own review.

---

## 0. Purpose and precedence

Two programme taxonomies exist in this repository and describe overlapping work:

1. **UDO work packages** — `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_ROADMAP.md` defines `WP-01` … `WP-10`.
2. **KDO engineering programme** — `docs/KDO_WP6_WP15_ENGINEERING_PROGRAMME.md` and `docs/kdo_programme_manifest.json` define `WP1` … `WP15`.

They are not separate programmes. This register consolidates both into the canonical nine-phase roadmap (`Phase 1` … `Phase 9`) and gives every retained work package one ID.

Precedence, so that no competing tracker exists:

- This file is the **single source of truth for phase status, work-package status and gate verdicts**.
- `docs/architecture/KDO_ACTIVE_WORK_REGISTER.md` remains the ledger for **live task ownership and assignment**. Where it records a phase status, this register wins.
- `docs/architecture/udo_readiness_baseline.json` remains the **machine-readable capability/evidence baseline**. It is input evidence, not a second phase tracker.
- `docs/architecture/KDO_PHASE1_READINESS_20261204.md` and `docs/architecture/KDO_ENGINEERING_STATE.md` remain **dated evidence checkpoints**.
- The UDO and KDO WP documents remain the **design rationale and historical implementation record**. They must not be used to open parallel work.

`COMPLETE` in this register means the implementation and focused repository tests exist. It never means a phase gate passed. Only `P*-GATE` verdicts can pass a phase, and only with runtime evidence plus owner sign-off.

---

## 1. Canonical phase definitions

These are the roadmap's own definitions, not labels invented for this register.

| Phase | Canonical name | Gate requirement (summary) | Admission state at snapshot |
|---|---|---|---|
| 0 | Stabilise the intelligence foundation | Persisted results, failure/completion distinction, idempotent reconciliation, evidence classification, provenance | **OWNER-DECLARED PASSED** 2026-12-03 (owner attestation, not independently re-verified) |
| 1 | Swarm Runtime foundation | Task identity/status/owner/evidence, enforced dependencies, restart persistence, controlled duplicate execution, outcome-derived mission state | **ADMITTED — NOT PASSED** |
| 2 | Adaptive swarm sizing | Simple tasks stay simple, justified expansion, distinct roles, duplication detection, visible bounds/rationale | **DEFERRED — not admitted** |
| 3 | Engine and agent collaboration | Traceable exchanges/follow-ups, evidence-gap questions, controlled duplication, surfaced contradictions, workspace isolation | **BLOCKED by Phase 1** (see exception E-01) |
| 4 | Failure recovery and evidence-aware degradation | Bounded retries, explicit exhaustion, successful evidence survives, disclosed gaps, critical gaps block readiness | **DEFERRED — not admitted** |
| 5 | Resource and cost intelligence | Enforceable/measurable budgets, bounded agent count, controlled fallback, safe exhaustion, observable cost strategy | **DEFERRED — not admitted** |
| 6 | Governance and mission admission | No bypass, scoped/auditable approvals, sensitive-action authorization, effective revocation, enforced execution boundaries | **CROSS-CUTTING — enforce now; full acceptance after Phase 3** |
| 7 | Mission Control observability | UI reflects persisted authoritative state, failures/retries inspectable, truthful health, traceable evidence, admission distinct | **DEFERRED — not admitted** |
| 8 | OODA adaptation and learning | Outcome evaluation, learning only from verified outcomes, traceable adaptations, governance cannot silently change | **DEFERRED — not admitted** |
| 9 | Ecosystem scale | Isolation, explicit cross-org authorization, auditability, distributed coordination, policy boundaries, observable ecosystem health | **DEFERRED — final vision** |

Owner execution directive (`KDO_SWARM_MISSION_ROADMAP.md` §0) fixes the admitted order: **Phase 1 → Phase 3 → Phase 6 → controlled Level 4 pilot → Level 5**. Phases 2, 4, 5, 7, 8 and 9 are defined and queued, not admitted as parallel feature work.

### Recorded owner-directed exception

**E-01 — Phase 3 advancement before Phase 1 evidence.** On 2026-12-06 the owner directed the roadmap queue to proceed before live Phase 1 evidence was captured (`KDO_ENGINEERING_STATE.md` §21; PR #538 merged 2026-12-06). This register records the exception as history. It does **not** make Phase 3 passed, and it does not authorize new Phase 3 work.

---

## 2. Status vocabulary and evidence classes

| Status | Meaning |
|---|---|
| **COMPLETE** | Implementation exists in the inspected source and focused repository tests pass. Runtime/production proof is still tracked by the phase gate. |
| **PARTIAL** | Some implementation or tests exist, but at least one roadmap acceptance element is missing, unwired, or only contract-tested. |
| **MISSING** | No implementation found in the inspected paths. |
| **BLOCKED** | Cannot proceed until a named dependency, environment, runtime evidence or owner decision exists. |
| **ALREADY IN FLIGHT** | A named open PR or branch owns this scope. Do not duplicate, cherry-pick or parallel-implement it. |

Evidence classes are distinct and must not be substituted for one another:

- **repository code + local tests** — proves behaviour in this checkout only.
- **CI** — proves the named commit passed the named workflow.
- **deployed runtime** — proves the deployed SHA and effective configuration behaved as claimed.
- **owner sign-off** — proves the owner accepted the gate; it is not independent verification.

---

## 3. Duplicate consolidation and alias map

26 legacy entries were consolidated. No legacy scope was dropped; each maps to exactly one canonical package.

| Legacy alias | Source | Canonical package | Decision |
|---|---|---|---|
| UDO WP-01 | UDO roadmap | `PF-01` | Already implemented as the readiness baseline, validator, tests and CI. No new work. |
| UDO WP-02 | UDO roadmap | `P2-03` | `services/director/specialist_manifest.py` already exists. Do not build a second manifest/registry. |
| UDO WP-03 | UDO roadmap | `P6-01` | `workspace_authorization.py` already gates runtime spawn/execute. Extend coverage, do not add a second gate. |
| UDO WP-04 | UDO roadmap | `P4-06` | `evidence_verification.py` already provides evidence/verification records. Independent mission verifier remains missing. |
| UDO WP-05 | UDO roadmap | `P9-02` | `domain_onboarding.py` already exists. Discovery remains advisory and unwired. |
| UDO WP-06 | UDO roadmap | `P2-05` | `plan_contract.py` / `plan_verifier.py` already exist. Do not add a second planner. |
| UDO WP-07 | UDO roadmap | `P5-01`, `P5-02` | `resource_controller.py` / `resource_governor.py` own leases; PR #771 owns durable reservation. No second budget store. |
| UDO WP-08 | UDO roadmap | `P8-02`, `P8-03` | `adaptive_learning.py` / `ooda_learning.py` own learning. No second learning loop. |
| UDO WP-09 | UDO roadmap | `P7-01` | `command_center_truth.py` and the read models already exist. UI lives in the sibling repo. |
| UDO WP-10 | UDO roadmap | `P9-GATE` | `cross_domain_certification.py` already encodes the certification contract. Runtime staging proof is the gate. |
| KDO WP1 | KDO programme | `P6-01` | Authorization baseline, historical. |
| KDO WP2 | KDO programme | `P6-05` | Durable Action Outbox baseline, historical. |
| KDO WP3 | KDO programme | `P1-01`, `P6-01` | Unified mission execution authority baseline, historical. |
| KDO WP4 | KDO programme | `PF-01` | Regression/reconciliation baseline. |
| KDO WP5 | KDO programme | `P1-GATE` | Local end-to-end mission proof; not runtime acceptance. |
| KDO WP6 | KDO programme | `P7-01` | Truthful operational readiness/observability. |
| KDO WP7 | KDO programme | `P1-01` … `P1-07` | End-to-end integration evidence for the Phase 1 stack. |
| KDO WP8 | KDO programme | `P4-02`, `P4-03` | Operational resilience. |
| KDO WP9 | KDO programme | `P2-01`, `P2-02`, `P2-05` | Adaptive intelligence/swarm sizing. |
| KDO WP10 | KDO programme | `P7-02` | Mission Control projection. |
| KDO WP11 | KDO programme | `P8-02`, `P8-03` | OODA learning. |
| KDO WP12 | KDO programme | `P6-04`, `P6-05` | Controlled autonomy/governance. |
| KDO WP13 | KDO programme | `P8-01`, `P8-03` | Organisational intelligence/learning context. |
| KDO WP14 | KDO programme | `P9-01` | Multi-organisation platform. |
| KDO WP15 | KDO programme | `P9-05` | Ecosystem/extension contracts. |
| KDO WP-ARCH-REM | KDO programme | `P6-05`, `P6-GATE` | Architect remediation tranche; local fake proof only. |

### Duplicate decisions that must be enforced

| ID | Decision |
|---|---|
| D-01 | One canonical register (this file). Do not create another roadmap or tracker. |
| D-02 | PR #773 owns Phase 1 `P1-05` and `P1-07` plus Phase 1 evidence docs. Do not duplicate, cherry-pick or conflict with it. |
| D-03 | PR #771 owns Phase 5 `P5-02` only. It is not Phase 1 work and must not be cherry-picked into a Phase 1 branch. |
| D-04 | PR #538 (merged) owns Phase 3 `P3-02`. Do not reimplement operator-mediated handoff. |
| D-05 | `resource_controller.py` / `resource_governor.py` is the only lease/accounting implementation. PR #771 adds a durable reservation facade around it, not a second ledger. |
| D-06 | `specialist_manifest.py` is the only specialist manifest. Registration must never imply workspace authorization. |
| D-07 | `workspace_authorization.py` is the only spawn/execute authorization gate. |
| D-08 | `evidence_verification.py` is the only evidence/verification record contract. Do not add another evidence store. |
| D-09 | `adaptive_learning.py` / `ooda_learning.py` are the only learning paths. Learning stays advisory. |
| D-10 | The command center UI is in the sibling `KDO-Control-plane` repository. Do not create a second read model or a backend UI. |
| D-11 | Migration numeric IDs are global. PR #771 adds `migrations/230_director_durable_mission_budget_reservations.sql`, but `migrations/230_kdo_system_testing_schedules.sql` already exists on `staging`. The PR must renumber to the next free ID before merge. |
| D-12 | Four duplicate test artifacts remain in the tree: `tests/test_v72_5_business_intelligence_decision_surface(0).py`, `tests/test_v72_6_recommendation_lifecycle(0).py`, `tests/test_v72_7_decision_intelligence_attribution(0).py`, `tests/test_v72_8_business_outcome_closed_loop_learning(0).py`. Do not add more; deletion/merge is a separate bounded cleanup. |

---

## 4. Dependency graph

Canonical phase dependencies. A phase may be fully specified while queued, but its implementation must not start until every predecessor gate passes.

```mermaid
flowchart LR
    P0[Phase 0<br/>owner-declared passed]
    P1[Phase 1<br/>Swarm Runtime foundation]
    P2[Phase 2<br/>Adaptive swarm sizing]
    P3[Phase 3<br/>Engine/agent collaboration]
    P4[Phase 4<br/>Failure recovery]
    P5[Phase 5<br/>Resource/cost intelligence]
    P6[Phase 6<br/>Governance/admission]
    P7[Phase 7<br/>Mission Control]
    P8[Phase 8<br/>OODA/learning]
    P9[Phase 9<br/>Ecosystem scale]
    L4[Controlled Level 4 pilot]
    L5[Level 5]

    P0 --> P1
    P1 --> P2
    P1 --> P4
    P1 --> P3
    P3 --> P6
    P4 --> P5
    P6 --> P5
    P3 --> P7
    P4 --> P7
    P6 --> P7
    P4 --> P8
    P7 --> P8
    P6 --> P9
    P7 --> P9
    P8 --> P9
    P6 --> L4
    L4 --> L5
```

Implementation sequencing inside a phase follows the work-package order in §5. The UDO WP ordering (`WP-01 → WP-02 → WP-03 → WP-04 → …`) is preserved as an alias ordering, but it does not override phase admission.

**Hard queue rule:** Phase 2 implementation must not start until `P1-GATE` is PASSED. No Phase 2–9 work package may be opened by this register.

---

## 5. Canonical work-package register

### PF — Programme foundation

| ID | Work package | Status | Existing coverage (exact paths) | Remaining gap |
|---|---|---|---|---|
| PF-01 | Truth baseline, status rubric and regression register | **COMPLETE** | `docs/architecture/udo_readiness_baseline.json`; `scripts/validate_udo_readiness_baseline.py`; `tests/architecture/test_udo_readiness_baseline.py`; `.github/workflows/udo-readiness-validation.yml`. Validator output: 10 areas, 15 sub-capabilities (8 MISSING, 3 PARTIAL, 4 UNVERIFIED), 5 regressions. Baseline tests: 4 passed. | Baseline still records `REG-001`/`REG-002` as FAILING although both tests now pass on `staging`; reconciliation belongs to a bounded baseline update, not a new tracker. |

### Phase 1 — Swarm Runtime foundation

| ID | Work package | Status | Existing coverage (exact paths / symbols) | Remaining gap |
|---|---|---|---|---|
| P1-01 | Canonical mission/task model and lifecycle state machine | **COMPLETE** | `services/director/orchestration/state_machine.py` (`MISSION_STATUSES`, `MISSION_PHASES`, `MissionStateMachine`, `MissionRuntimeSnapshot`); `services/director/orchestration/runtime.py`; `migrations/176_director_mission_runtime_and_event_journal.sql`; `migrations/181_director_atomic_task_event_sync.sql`; `tests/test_director_mission_state_machine.py`, `tests/test_director_mission_runtime.py`, `tests/test_director_mission_lifecycle_api.py` | No live mission has executed the lifecycle. |
| P1-02 | Dependency DAG and atomic prerequisite enforcement | **COMPLETE** | `migrations/204_director_task_dependency_atomic.sql`; `services/director/stores.py::add_task_dependency_atomic`; `services/director/core.py::add_task_dependency`; `runtime.py::ensure_task_dependencies_ready`; `tests/test_director_mission_graph.py`, `tests/test_director_task_dependency_atomic_postgres.py` | Cross-process edge race is proven only in disposable-PostgreSQL CI. |
| P1-03 | Assignment, ownership and bounded concurrency | **COMPLETE** | `runtime.py::assign_task`, `runtime.py::spawn_swarm`; `services/director/orchestration/contracts.py::AdapterRegistry`; `migrations/203_director_engine_capacity_leases.sql`; `services/director/orchestration/worker_loop.py`; `tests/test_director_engine_capacity.py`, `tests/test_director_engine_capacity_postgres.py`, `tests/test_director_governed_worker_loop.py` | No cross-instance live concurrency proof. |
| P1-04 | Native engine adapter contracts | **COMPLETE** | `services/director/orchestration/contracts.py`; `registry_factory.py`; `native_adapters.py`; `condition_engine_adapter.py`, `content_drafting_adapter.py`, `meta_engine_adapter.py`, `automation_job_diagnostics_adapter.py`; `tests/test_director_native_engine_adapters.py` | None at repository level. |
| P1-05 | Restart persistence and workspace graph hydration | **PARTIAL — ALREADY IN FLIGHT (PR #773)** | `services/director/core.py::hydrate_task`, `canonical_mission_graph`, `_restore_tasks`; `GET /missions/graph`; `tests/test_director_mission_graph.py`; `tests/director/test_mission_task_restart_hydration_contract.py`. On `staging`, `tests/director/test_workspace_scoped_hydration_contract.py` **fails** (asserts a superseded AST shape); PR #773 rewrites it and adds it to CI. | Live post-restart hydration against a deployed backend is unproven. |
| P1-06 | Idempotency, duplicate execution and lease/wave reconciliation | **COMPLETE** | `state_machine.py::commit_with_replay`; `runtime.py::execute_approved_task`, `execute_agent`, `reconcile_worker_wave`, `reconcile_stale_worker_waves`; `migrations/191_director_durable_worker_wave_admission.sql`, `migrations/192_director_worker_wave_reconciliation.sql`, `migrations/193_director_worker_wave_finish_state_guard.sql`, `migrations/194_director_worker_wave_audited_reconciliation.sql`; `tests/test_director_mission_state_machine.py`, `tests/test_director_mission_runtime.py`, `tests/test_director_worker_wave_*` | SQL uniqueness/CAS is exercised only in CI, not on the live database. |
| P1-07 | Outcome-derived mission state and health truth | **PARTIAL — ALREADY IN FLIGHT (PR #773)** | `services/director/orchestration/mission_health.py::assess_mission_health`; `GET /missions/{mission_id}/health`; `POST /missions/{mission_id}/orchestration/complete`; `tests/test_director_mission_health.py`, `tests/test_director_mission_health_api.py`, `tests/test_director_phase1_exit_proof.py`. PR #773 fixes `outcome_unknown` being misreported as a corrupt snapshot. | No live health response, correlated timeline, or live completion evidence. |
| **P1-GATE** | **Phase 1 acceptance** | **BLOCKED — NOT PASSED** | Local Phase 1 focused run: **298 passed, 1 failed, 6 subtests**; the failure is the hydration contract test fixed by PR #773. | See §7. Requires runtime evidence and owner sign-off. |

### Phase 2 — Adaptive swarm sizing

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P2-01 | Complexity assessment, decomposition and specialist selection | **COMPLETE** | `services/director/orchestration/swarm_planning.py::plan_swarm`; `services/director/orchestration/director_swarm.py`; `tests/test_director_swarm_assessment.py`, `tests/test_director_swarm_planning.py` | No live mission proof. |
| P2-02 | Conditional spawning, bounds and marginal-value stop | **COMPLETE** | `swarm_planning.py::SwarmLimits`, `SwarmCandidate`, `SwarmPlan`; `runtime.py::spawn_swarm` (`max_agents`, `max_parallel_agents`, `max_agents_per_task`, token ceiling); `tests/test_director_swarm_planning.py`, `tests/test_director_governed_worker_loop.py` | No live mission proof. |
| P2-03 | Versioned specialist manifest and registry lifecycle | **PARTIAL** | `services/director/specialist_manifest.py` (`SpecialistManifest`, `validate_specialist_manifest`, `transition_manifest`, states DRAFT/VALIDATED/REGISTERED/DEPRECATED/RETIRED); `tests/architecture/test_specialist_manifest.py` | Module has no runtime importer; manifest registration is not wired into `registry_factory`. Must not become an authorization grant. |
| P2-04 | Duplicate/overlap detection, deterministic ordering and rationale | **COMPLETE** | `swarm_planning.py` rejects `duplicate_swarm_agent_id` / `duplicate_swarm_specialist_assignment`, `partition_existing_candidates`, rationale strings; `tests/test_director_swarm_planning.py::test_plan_records_binding_caps_in_rationale`, `::test_swarm_plan_selects_one_candidate_per_task_before_second_candidate` (both pass on `staging`) | Semantic overlap across independent tasks is not proven; only declaration/selection duplication is covered. |
| P2-05 | Plan contract, forecast, uncertainty and bounded replanning | **PARTIAL** | `services/director/plan_contract.py` (`PlanContract`, `PlanForecast`, `PlanStep`, `bounded_replan`, `decision_memory_influence`); `services/director/plan_verifier.py` (wired in `core.py`); `tests/architecture/test_wp06_plan_contract.py`, `tests/test_director_plan_verifier.py`, `tests/test_director_plan_revision_contract.py` | `plan_contract.py` has no runtime importer; evidence-driven replanning loop is not demonstrated (`C-02`). |
| **P2-GATE** | **Phase 2 acceptance** | **BLOCKED — queued** | Phase 2 group: **38 passed**. | Requires Phase 1 PASSED, live adaptive-sizing evidence, owner admission. |

### Phase 3 — Engine and agent collaboration

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P3-01 | Structured agent/engine messages and provenance | **PARTIAL** | `services/director/orchestration/collaboration_summary.py::summarize_collaboration`; `services/director/collaboration_attempt_receipts.py`; `migrations` for collaboration attempt receipts; `tests/director/test_collaboration_attempt_receipts.py`, `tests/director/test_collaboration_attempt_receipt_migration_contract.py` | Legacy collaboration path in `api/routers/ai_chat.py` is prompt-mediated; no canonical message journal over native adapters. |
| P3-02 | Director-managed coordination and durable handoff | **COMPLETE** | `runtime.py::request_handoff` / `accept_handoff`; mission-scoped handoff routes; PR #538 (merged 2026-12-06); `tests/director/test_legacy_collaboration_reconciliation.py`; `tests/test_director_collaboration_api.py` | Operator-mediated only; no independently authenticated autonomous engine-to-engine handoff. |
| P3-03 | Workspace-scoped evidence/context exchange | **PARTIAL** | `api/routers/ai_chat.py::_load_engine_context` (workspace filter, bounded rows, `available`/`empty`/`unavailable`); `tests/test_ai_engine_collaboration.py`, `tests/test_director_collaboration_ledger.py` | Platform aggregates have weaker record-level provenance; no live collaboration run. |
| P3-04 | Evidence-gap follow-ups, contradiction surfacing and loop control | **PARTIAL** | `collaboration_summary.py` (`_challenge_view`, `_disagreement_view`, `_resolution_view`); `tests/test_director_collaboration_summary.py`, `tests/test_director_collaboration_runs.py` | No demonstrated bounded clarification loop or live duplication/loop control. |
| **P3-GATE** | **Phase 3 acceptance** | **BLOCKED — queued behind Phase 1** | Phase 3 group: **91 passed**. | Requires Phase 1 PASSED plus live collaboration evidence; owner exception E-01 does not pass the gate. |

### Phase 4 — Failure recovery and evidence-aware degradation

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P4-01 | Failure classification taxonomy | **COMPLETE** | `services/director/orchestration/failure_policy.py` (`FailureClassification`, `classify_failure`, categories transient/permanent/policy/timeout/provider/dependency/uncertain); `tests/test_director_failure_policy.py`, `tests/test_phase9_failure_policy.py` | None at repository level. |
| P4-02 | Bounded retries, backoff and explicit exhaustion | **PARTIAL** | `failure_policy.py::RetryPolicy`, `assess_retry`, `automatic_retry_permitted=False`; `tests/test_director_failure_policy.py` | Policy is advisory and never retries automatically; bounded-retry execution is not implemented. |
| P4-03 | Timeout, cancellation, lease expiry and idempotent recovery | **PARTIAL** | `services/director/orchestration/recovery.py::assess_execution_recovery`; `runtime.py::reconcile_worker_wave`; `tests/test_director_recovery_api.py`, `tests/test_director_recovery_assessment.py`, `tests/test_phase24_evidence_driven_recovery.py`, `tests/test_phase9_disaster_recovery.py` | Recovery is assessment/operator-driven; no live failure-injection proof. |
| P4-04 | Partial-result retention and safe synthesis | **COMPLETE** | `services/director/orchestration/partial_result.py` (`PartialResultPolicy`, `RetainedTaskResult`, `assess_partial_result`); `tests/test_director_partial_result.py`, `tests/test_director_partial_result_api.py` | No live partial-failure run. |
| P4-05 | Mission health, degradation states and readiness blocking | **COMPLETE** | `mission_health.py::assess_mission_health` (`HEALTHY`, `DEGRADED`, `FAILED`, `UNESTABLISHED`; critical-evidence blocking); `tests/test_director_mission_health.py` (30 tests); PR #482 (merged) bound health to lifecycle evidence | Live health proof is Phase 1/4 gate evidence. |
| P4-06 | Evidence contract and independent verification | **PARTIAL** | `services/director/evidence_verification.py` (`EvidenceRecord`, `VerificationRecord`, `VerificationAuthority`, `EvidenceRegistry`, `verification_allows_completion`); wired in `services/director/api.py`; `tests/test_director_advisory_verification.py`, `tests/test_director_outcome_verification.py`, `tests/architecture/test_wp04_evidence_verification.py` | Independent mission-level verifier is missing (`E-01`); operator attestation remains the practical path. |
| **P4-GATE** | **Phase 4 acceptance** | **BLOCKED — queued** | Phase 4 group: **97 passed**. | Requires live failure injection, timeout/uncertain reconciliation, rollback evidence and owner acceptance. |

### Phase 5 — Resource and cost intelligence

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P5-01 | Unified resource lease and controller | **PARTIAL** | `services/director/resource_controller.py` (`ResourceController`); `services/director/resource_governor.py` (`ResourceGovernor`, `ResourceLimits`, `ResourceReservation`, `SqliteResourceLedger`); wired in `services/director/api.py` only when `KDO_DIRECTOR_RESOURCE_LEDGER_PATH` is set; `tests/architecture/test_wp07_resource_controller.py`, `test_wp07_resource_governor.py`, `test_wp07_resource_ledger.py` | Opt-in, SQLite-backed, no cross-process/PostgreSQL proof; no live quota enforcement. |
| P5-02 | Durable mission budget reservation before dispatch | **ALREADY IN FLIGHT (PR #771, draft)** | PR #771: `migrations/230_director_durable_mission_budget_reservations.sql`, `services/director/workspace_mission_budget.py`, `services/director/scheduled_mission_processor.py`, `tests/test_director_workspace_mission_budget.py`, `tests/test_director_mission_budget_postgres.py` | Draft/unmerged. **Migration ID collision with `230_kdo_system_testing_schedules.sql` (D-11).** Do not duplicate or cherry-pick. |
| P5-03 | Workspace/mission/task quota enforcement and exhaustion | **PARTIAL** | `services/director/resource_governor.py`; `services/v71_6_agent_budgets.py`; `services/director/orchestration/cost.py`; `tests/test_v71_6_agent_budgets.py`, `tests/test_director_cost_api.py`, `tests/test_director_cost_projection.py`, `tests/test_phase7_27_resource_cost_coordination.py` | Separate budget components; no single enforced path across workspace/mission/task under concurrency. |
| P5-04 | Provider routing record, bounded fallback and cost rationale | **PARTIAL** | `services/ai_policy.py`; `ai/gateway.py`; `services/director/orchestration/cost.py`; `tests/test_director_cost_projection.py`, `tests/test_phase7_27_resource_cost_coordination.py` | No deterministic per-mission routing record with provider/model/reason/latency/tokens/cost. |
| **P5-GATE** | **Phase 5 acceptance** | **BLOCKED — queued** | Phase 5 group: **38 passed**. | Requires enforced budgets, concurrency/quota exhaustion proof, cost observability and finance/operator review. |

### Phase 6 — Governance and mission admission

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P6-01 | Workspace authorization gate on every spawn/execute path | **PARTIAL** | `services/director/orchestration/workspace_authorization.py` (`WorkspaceAuthorizationGate.require`, `WorkspacePolicyProvider`, `StoreWorkspacePolicyProvider`); wired in `runtime.py` and `worker_loop.py`; `services/director/workspace_admission_policy_store.py`; `tests/architecture/test_wp03_workspace_authorization.py`, `tests/test_workspace_admission_policy_store.py` | Scheduled/advisory paths and all operator-initiated paths are not uniformly proven; no no-bypass grep/import test or live cross-tenant test. |
| P6-02 | Tenant/workspace isolation and RLS | **PARTIAL** | `services/director/tenant_boundary.py`; `services/director/orchestration/tenant_boundary.py`; `migrations/214_director_workspace_admission_policy.sql`, `migrations/215_director_workspace_mission_admission_contract.sql`, `migrations/216_director_atomic_workspace_mission_admission.sql`, `migrations/225_director_swarm_authority_audit_event.sql`; `tests/test_director_tenant_scope_audit.py`, `tests/architecture/test_wp14_tenant_boundary.py`, `tests/test_v82_tenant_workspace_isolation.py` | Shared registry DSN is not proof of independent tenant isolation (`J-01`). |
| P6-03 | Recommendation vs strategic-plan approval vs mission admission | **PARTIAL** | `services/director/admission.py`; `services/director/scheduled_mission_admission.py`; `services/director/workspace_mission_admission_store.py`; `migrations/215_director_workspace_mission_admission_contract.sql`, `migrations/216_director_atomic_workspace_mission_admission.sql`, `migrations/227_director_manual_mission_intake.sql`; `tests/test_director_admission_api.py`, `tests/test_workspace_mission_admission_contract_postgres.py`, `tests/test_workspace_mission_atomic_admission_postgres.py` | Recommendation/admission separation is implemented in scheduled paths; not proven on every operator path. |
| P6-04 | Sensitive-action approvals, expiry and revocation | **PARTIAL** | `services/director/controlled_autonomy.py`; `services/director/governance_policy.py`; `core/decision_gate.py`; `tests/architecture/test_wp12_controlled_autonomy.py`, `test_wp12_governance.py`, `tests/test_director_mission_approval_auth.py`, `tests/test_v68_3_governance_safety_boundary.py` | `controlled_autonomy.py` and `governance_policy.py` are not wired into a runtime path; revocation freshness remains a deferred defect. |
| P6-05 | Action Kernel no-bypass and audit | **PARTIAL** | `services/action_kernel.py`; `services/director/governance.py`; `services/director/execution_authority.py`; `services/director/collaboration_attempt_receipts.py`; `tests/test_director_execution_governance.py`, `tests/test_director_auth_boundary.py`, `tests/architecture/test_intelligence_action_intent_admission.py`, `tests/architecture/test_intelligence_governance_replay.py` | Architect-remediation findings are `fixed_local_fake_proof` only; no independent security review or production-path proof. |
| **P6-GATE** | **Phase 6 acceptance** | **BLOCKED — cross-cutting, full acceptance after Phase 3** | Phase 6 group: **152 passed**. | Requires no-bypass proof, scoped/auditable approvals, effective revocation, security review and runtime evidence. |

### Phase 7 — Mission Control observability

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P7-01 | Truthful, read-only command-center read model | **PARTIAL** | `services/director/command_center_truth.py` (`CommandCenterReadModel`, `SectionTruth`, `CommandCenterSnapshot`); `services/v72_2_command_center_read_model.py`; `services/vnext_platform_control_plane_read_model.py`; `routes/command_center_routes.py`; `tests/architecture/test_wp09_command_center_truth.py`, `tests/test_v72_2_command_center_read_model.py` | `command_center_truth.py` is imported only by `capability_registry.py`; no proof every section has state/source/freshness/evidence. |
| P7-02 | Mission Control projection: roster, graph, timeline, consultation progress | **PARTIAL** | `services/director/orchestration/mission_control_projection.py` (`summarize_objective`, `summarize_task_graph`, `summarize_consultations`, `summarize_recommendation`, `summarize_execution_lifecycle`); `tests/test_director_mission_control_api.py`, `tests/test_director_mission_control_projection.py` | Projection is backend-only; UI consumes it from the sibling `KDO-Control-plane` repo. |
| P7-03 | Collaboration/consultation visibility and evidence comparison | **PARTIAL** | `collaboration_summary.py`; `mission_control_projection.py::summarize_consultations`; `tests/test_director_collaboration_summary.py` | Agreement/disagreement is summarized from legacy state; no live evidence comparison. |
| P7-04 | Recovery/resource/failure explanations and governed transition | **PARTIAL** | `mission_control_projection.py::summarize_recovery_history`; `services/director/orchestration/recovery_summary.py`; `tests/test_director_recovery_summary.py` | No live failure history; admission transition remains a separate governed API, correctly not a UI action. |
| **P7-GATE** | **Phase 7 acceptance** | **BLOCKED — queued** | Phase 7 group: **43 passed, 2 failed**. The two failures are `tests/test_phase94_command_center_truth.py::test_command_center_critical_source_uses_canonical_system_health_key` and `::test_event_api_wrapper_source_contains_summary_field`, both `FileNotFoundError` on absent sibling repositories `gateway/` and `kdo19/`. | Requires truthful UI evidence, relocated/fixed sibling-repo tests, metrics export and operator acceptance. |

### Phase 8 — OODA adaptation and learning

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P8-01 | Outcome evaluation against objectives | **PARTIAL** | `services/director/ooda_learning.py` (`OODACycle`, `LearningSignal`, `PolicyProposal`, `OODALearner`); `services/outcome_verification.py`; `services/v72_8_business_outcome_closed_loop_learning.py`; `tests/architecture/test_wp11_ooda_learning.py`, `tests/test_business_outcome_learning.py`, `tests/test_organism_event_to_ooda.py` | `ooda_learning.py` has no runtime importer; evaluation is not wired to a live mission. |
| P8-02 | Verified-only durable learning records | **PARTIAL** | `services/director/adaptive_learning.py` (`AdaptiveLearningGate`, `LearningObservation`, `LearningUpdate`); `tests/architecture/test_wp08_learning.py`, `tests/test_director_learning_persistence_contract.py` (restart/replay test passes) | `adaptive_learning.py` has no runtime importer; restart test uses a fake store, not a live durable database. |
| P8-03 | Learning retrieval and influence trace | **PARTIAL** | `services/director/plan_contract.py::decision_memory_influence`; `services/director/cognition/causality.py`; `services/director/planning.py`; `tests/test_director_learning_evidence.py`, `tests/test_business_learning_decision_context.py` | No demonstrated retrieval by planning in a live mission; `F-01` remains UNVERIFIED. |
| P8-04 | Human feedback and reviewed policy proposal | **PARTIAL** | `services/director/ooda_learning.py::PolicyProposal`; `services/director/governance_policy.py`; `tests/architecture/test_wp11_ooda_learning.py`, `tests/test_business_learning_governance.py` | Proposal/approval path is not wired to a runtime activation path; no review record. |
| **P8-GATE** | **Phase 8 acceptance** | **BLOCKED — queued** | Phase 8 group: **67 passed**. | Requires durable restart/replay evidence, demonstrated planning influence, reviewed proposal and no-silent-authority proof. |

### Phase 9 — Ecosystem scale

| ID | Work package | Status | Existing coverage | Remaining gap |
|---|---|---|---|---|
| P9-01 | Multi-organisation tenancy and isolation | **PARTIAL** | `services/director/multi_organisation.py` (`MultiOrganisationPlatform`, `SQLiteMultiOrganisationStore`, `CrossTenantGrant`, `CrossTenantAccessDenied`); `services/director/tenant_boundary.py`; `tests/architecture/test_wp14_multi_organisation.py`, `test_wp14_tenant_boundary.py`, `tests/test_v68_16_multi_tenant_adversarial_certification.py`, `tests/test_c9_tenant_security_certification.py` | `multi_organisation.py` has no runtime importer; SQLite store is not a distributed tenant control plane. |
| P9-02 | Domain onboarding and sector-pack certification | **PARTIAL** | `services/director/domain_onboarding.py`; `services/business_discovery.py`; `plugins/industries/base.py`; `services/sector_action_contract_registry.py`; `tests/architecture/test_wp05_domain_onboarding.py`, `test_synthetic_sector_pack_certification.py` | `domain_onboarding.py` has no runtime importer; general multi-source discovery is MISSING (`A-01`). |
| P9-03 | Organisation-specific policy/resource boundaries and explicit cross-org authorization | **PARTIAL** | `multi_organisation.py::CrossTenantGrant`; `services/director/workspace_admission_policy_store.py`; `services/director/governance_policy.py`; `tests/architecture/test_wp14_multi_organisation.py`, `test_wp12_governance.py` | Per-tenant budgets/policies and cross-org authorization are contract-tested only. |
| P9-04 | Distributed coordination and audit | **MISSING** | No distributed coordination implementation found in the inspected paths. Existing worker-wave reconciliation is single-database, operator-driven. | Requires a bounded design and implementation; do not infer from local leases. |
| P9-05 | Ecosystem capability/health monitoring and extension contracts | **PARTIAL** | `services/director/extension_contract.py` (`ExtensionManifest`, `ExtensionRegistry`, `validate_extension`, `sign_extension`); `services/vnext_connector_fabric_read_model.py`; `tests/architecture/test_wp15_extension_contract.py`, `test_wp15_connector_governance.py`, `test_vnext_connector_fabric_read_model.py` | `extension_contract.py` has no runtime importer; live provider certification is UNVERIFIED (`H-01`). |
| **P9-GATE** | **Phase 9 acceptance** | **BLOCKED — final vision** | Phase 9 group: **91 passed**. | Requires cross-domain staging certification, rollback proof, ecosystem health evidence and owner acceptance. |

### Register totals

| Status | Count |
|---|---|
| COMPLETE (repository code + focused tests) | 13 |
| PARTIAL | 30 |
| MISSING | 1 |
| ALREADY IN FLIGHT | 1 |
| BLOCKED phase gates | 9 |
| **Canonical entries** | **54** (1 foundation + 44 implementation + 9 gates) |
| Legacy aliases consolidated | 26 |

---

## 6. Phase gate matrix

| Phase | Gate criteria | Evidence required before PASS | Current verdict | Rollback strategy |
|---|---|---|---|---|
| 1 | Task identity/status/owner/evidence; dependencies enforced; restart persistence; duplicate execution controlled; mission state from outcomes | Effective flag values read (not changed); authorised staging workspace/session; one bounded live mission with correlated timeline and `/missions/{id}/health`; post-restart graph/task hydration on the live backend; expired reserved-wave reconciliation with no adapter call; rollback review; owner sign-off | **NOT PASSED** | Revert to preceding Render deployment only after artifact/config compatibility review; preserve mission/evidence records; disable enforcement flags for new missions only. No rollback performed in this audit. |
| 2 | Simple tasks simple; justified expansion; distinct roles; duplication detected; bounds/rationale visible | Live mission showing conditional spawn, cap rationale, duplicate rejection and marginal-value stop; owner admission | **BLOCKED** | Disable adaptive sizing for new missions; keep persisted plans/rationale. |
| 3 | Traceable exchanges/follow-ups; evidence-gap questions; controlled duplication; contradictions surfaced; workspace isolation | Live collaboration run with message provenance, follow-up, contradiction and isolation evidence; owner acceptance | **BLOCKED** | Disable new collaboration runs; retain journals and evidence. |
| 4 | Bounded retries; explicit exhaustion; successful evidence survives; gaps disclosed; critical gaps block readiness | Live failure injection (timeout, uncertain, provider, worker crash) with bounded retry/exhaustion and health blocking; operator acceptance | **BLOCKED** | Revert retry enforcement; keep `outcome_unknown` holds; never auto-retry an uncertain outcome. |
| 5 | Enforceable/measurable budgets; bounded agents; controlled fallback; safe exhaustion; observable cost | Concurrency/quota-exhaustion proof on disposable PostgreSQL and a live budgeted mission; routing/cost record; finance/operator review | **BLOCKED** | Disable enforcement for new missions; preserve accounting records; no ledger deletion. |
| 6 | No bypass; scoped/auditable approvals; sensitive-action authorization; effective revocation; enforced boundaries | No-bypass import/grep proof; cross-tenant DB-backed denial; revocation expiry test; independent security review; runtime audit evidence | **BLOCKED** | Re-enable prior policy version; keep audit records; never delete deny records. |
| 7 | UI reflects persisted state; failures/retries inspectable; truthful health; traceable evidence; admission distinct | Truth-contract tests for every section; UI read-only proof; relocated sibling-repo tests; metrics export; operator acceptance | **BLOCKED** | Hide the UI; keep the read-only API. |
| 8 | Outcome evaluation; verified-only learning; traceable adaptation; governance cannot silently change | Durable restart/replay proof; planning-influence record; reviewed policy proposal; no-silent-authority test; owner acceptance | **BLOCKED** | Disable retrieval; keep learning records; reject proposal. |
| 9 | Isolation; explicit cross-org authorization; auditability; distributed coordination; policy boundaries; observable ecosystem health | Two confirmed domain profiles; three specialist capabilities incl. one Action Kernel external action; failure injection; staging bundle; rollback proof; operator acceptance; security review | **BLOCKED** | Revert policy version and disable new specialist grants; do not promote to production. |

---

## 7. Phase 1: exactly what remains after PR #773

PR #773 (`fix/udo-phase1-runtime-acceptance`, draft, head `97361e20c6068fae8b44435a743b61867bf409db`, base `staging` `7d7369e`) is rebased and green (**13/13 check runs success**, verified 2026-12-15 12:14 UTC). It is owned by a separate task. This register does not modify it.

The PR's recorded local counts (1499 passed / 20 skipped / 6 subtests for `tests/director` + `tests/test_director_*.py`; 451 passed / 6 subtests for the CI-shaped swarm set) were measured against the pre-rebase base `a63fdbb` plus the two fixes. The branch-head CI result above is for the rebased head `97361e2`. The rebase kept the same eight-file scope.

### 7.1 Code and test evidence that PR #773 supplies

- Fixes `services/director/orchestration/mission_health.py` so the durable `outcome_unknown` mission-agent state yields `UNESTABLISHED` with reason `mission_agent_execution_outcome_unknown`, not `canonical_mission_agent_identity_or_status_invalid`.
- Rewrites `tests/director/test_workspace_scoped_hydration_contract.py` to assert the current fail-closed contract and adds it to `.github/workflows/director-swarm-focused-tests.yml`.
- Records Phase 1 branch evidence in `docs/architecture/KDO_ENGINEERING_STATE.md`, `docs/architecture/KDO_PHASE1_READINESS_20261204.md` and `docs/architecture/udo_readiness_baseline.json`.
- Branch-head evidence reported by the PR: `tests/director` + `tests/test_director_*.py` = 1499 passed, 20 skipped, 6 subtests; CI-shaped swarm set = 451 passed.

### 7.2 Phase 1 checklist status after PR #773 (repository level)

All seven roadmap bullets have source and focused-test coverage. The two previously failing items are repaired by PR #773. This is still **not** a gate pass.

### 7.3 What remains — runtime and sign-off (not code)

1. **Effective production flag values.** `KDO_DIRECTOR_MISSION_RUNTIME_ENABLED`, `KDO_DIRECTOR_MISSION_RUNTIME_V2` and `KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED` are owner-reported `true`; `KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED` is owner-reported `false`. `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED` is still **UNKNOWN**. No value may be changed during evidence collection.
2. **Authorised staging workspace and authenticated session.** None has been established for this audit.
3. **One bounded live mission** through admission → assignment → approval → execution → verification → completion, with a mission ID and correlated timeline (correlation ID, sequence, actor/recipient).
4. **Live `GET /missions/{mission_id}/health`** response matching the persisted journal.
5. **Post-restart graph/task hydration** on the deployed backend, using a real workspace-scoped task.
6. **Expired reserved-wave reconciliation** with proof that no adapter is invoked and no provider work is retried.
7. **Rollback review** against the preceding deployment, including artifact retention and configuration compatibility.
8. **Owner sign-off** accepting operator-initiated completion semantics and the gate evidence.

### 7.4 Verdict

**Phase 1 remains NOT PASSED.** Code/test evidence is not runtime evidence, and owner sign-off is PENDING.

---

## 8. In-flight and historical PR inventory

| PR / branch | Scope | Canonical package | State at snapshot | Handling rule |
|---|---|---|---|---|
| #773 `fix/udo-phase1-runtime-acceptance` | Phase 1 health truth + workspace hydration contract + evidence docs | `P1-05`, `P1-07`, `P1-GATE` | Draft, open, rebased on `7d7369e`, head `97361e2`, 13/13 checks success (settled 12:14 UTC) | **Do not duplicate, modify, cherry-pick or conflict.** Rebased/updated by a separate task; inventory reflects its settled head. |
| #771 `fix/director-durable-mission-budget-dispatch` | Durable workspace token reservation before specialist dispatch | `P5-02` | Draft, open, base `a63fdbb`, head `4a56a49`, 16/16 checks success, 28 commits, 7 files | Separate Phase 5 work. **Do not merge or duplicate.** Renumber migration 230 before any merge (D-11). |
| #538 `automation/roadmap-20261205-0506` | Operator-mediated durable task handoff | `P3-02` | Merged 2026-12-06 | Historical. Do not reimplement. |
| #482 `agent-c/phase4-mission-health-followup` | Lifecycle-bound mission health | `P4-05` | Merged | Historical. Do not reimplement. |
| #517, #528, #530, #554, #558, #559, #560, #569 | Phase 1 source stack | `P1-01` … `P1-07` | Merged/deployed per register | Historical. No parallel implementation. |
| #634, #635, #637, #639 | WS-5/WS-6 workspace scoping | `P6-02`, `P9-01` | Merged | Historical. Do not re-scope. |
| #603 / `fix/architect-remediation-20261207` | Architect remediation tranche | `P6-05`, `P6-GATE` | Draft, unmerged | Local fake proof only. Do not treat as Phase 6 acceptance. |

### Migration-ID audit

`staging` already contains `migrations/230_kdo_system_testing_schedules.sql`. PR #771 adds a second `230_` file. Numeric migration prefixes must be unique. PR #771 must be renumbered to the next free prefix (currently `232_`) before merge. CI green does not prove uniqueness.

### Duplicate artifact audit

Four `(0)`-suffixed duplicate test files exist (D-12). They are not a phase gate, but they violate the one-canonical-path rule and should be removed in a bounded cleanup.

---

## 9. Baseline test evidence (exact commands and results)

Executed in this checkout on `staging` `7d7369e` with Python 3.13.15, pytest 9.2.0. No source was modified for these runs.

| Scope | Command summary | Result |
|---|---|---|
| UDO/KDO WP architecture tests | `pytest tests/architecture/test_specialist_manifest.py tests/architecture/test_wp03…wp15…` | **334 passed** |
| Full architecture suite | `pytest tests/architecture` | **949 passed, 25 failed** |
| Phase 1 focused | `pytest tests/test_director_mission_*.py tests/test_director_governed_worker_loop.py tests/test_director_worker_wave_*.py tests/director/test_*hydration* tests/director/test_worker_wave_task_binding_contract.py tests/test_director_phase1_exit_proof.py` | **298 passed, 1 failed, 6 subtests** |
| Phase 1 single failure | `tests/director/test_workspace_scoped_hydration_contract.py::…test_hydration_uses_only_scoped_reader_and_checks_both_row_and_payload` | **FAILED** — asserts `get_workspace_task` AST attribute; current `hydrate_task` uses `getattr`. Fixed only in PR #773. |
| Phase 2 | swarm planning/assessment/summary/coordinated assignment | **38 passed** |
| Phase 3 | collaboration/attempt receipts/legacy reconciliation | **91 passed** |
| Phase 4 | failure policy/recovery/partial result/phase23-24/phase9 failure | **97 passed** |
| Phase 5 | cost/budget/resource coordination | **38 passed** (PR #771 tests are not on `staging`) |
| Phase 6 | governance/admission/auth boundary/workspace policy | **152 passed** |
| Phase 7 | mission control/command center read model/observability | **43 passed, 2 failed** |
| Phase 8 | learning/OODA/adaptive authority | **67 passed** |
| Phase 9 | tenant/ecosystem/extension/sector pack | **91 passed** |
| Readiness baseline validator | `python scripts/validate_udo_readiness_baseline.py` | exit 0; 10 areas, 15 sub-capabilities (8 MISSING, 3 PARTIAL, 4 UNVERIFIED), 5 regressions |
| Readiness baseline tests | `pytest tests/architecture/test_udo_readiness_baseline.py` | **4 passed** |

### Full architecture-suite failures (25)

These are **not** asserted harmless. They are recorded with exact IDs because CI status must not be assumed:

- `tests/architecture/test_commerce_order_notification_execution.py` (2)
- `tests/architecture/test_crm_message_execution.py` (1)
- `tests/architecture/test_education_parent_message_execution.py` (2)
- `tests/architecture/test_energy_crew_dispatch_canonical_gate.py` (3)
- `tests/architecture/test_finance_payment_execution.py` (1)
- `tests/architecture/test_finance_statement_canonical_gate.py` (1)
- `tests/architecture/test_government_applicant_notification.py` (1)
- `tests/architecture/test_government_field_service_canonical_gate.py` (3)
- `tests/architecture/test_healthcare_patient_message_execution.py` (1)
- `tests/architecture/test_it_deployment_execution_bridge.py` (2)
- `tests/architecture/test_it_service_remediation.py` (3)
- `tests/architecture/test_manufacturing_maintenance_canonical_gate.py` (1)
- `tests/architecture/test_marketing_schedule_canonical_gate.py` (1)
- `tests/architecture/test_phase5_business_onboarding_boundary.py` (1)
- `tests/architecture/test_sector_action_contract_registry.py` (1)
- `tests/architecture/test_vnext_connector_fabric_read_model.py` (1)

Representative failure: `test_finance_payment_execution_is_uncertain_until_reconciled` returns `approval_required` instead of `uncertain` after `DecisionGateError`. This is a governance/sector-pack interaction, not a documentation defect. Owning packages: `P4-06`, `P6-04`, `P6-05`, `P9-02`. They must be triaged by their owners; this register does not claim they are pre-existing or harmless.

Phase 7 failures are different and exact: both raise `FileNotFoundError` for absent sibling repositories (`/workspace/project/gateway/src/routes/commandCenter.js` and `/workspace/project/kdo19/core/event_api.py`). This is the known "tests depend on missing sibling repositories" gap in UDO WP-09 / Phase 7.

---

## 10. Queued sequencing for Phases 2–9 (no implementation authorized)

| Queue position | Phase | Entry condition | First work packages when admitted |
|---|---|---|---|
| 1 | Phase 1 | Owner opens runtime acceptance | `P1-05`, `P1-07` after PR #773 lands; then `P1-GATE` |
| 2 | Phase 3 | `P1-GATE` PASSED | `P3-01`, `P3-03`, `P3-04` (do not redo `P3-02`) |
| 3 | Phase 6 | Phase 3 gate PASSED (controls enforced continuously) | `P6-01` coverage/no-bypass, `P6-04` revocation, `P6-05` security review |
| 4 | Phase 2 | `P1-GATE` PASSED and owner admission | `P2-03` manifest wiring, `P2-05` replanning |
| 5 | Phase 4 | `P1-GATE` PASSED and owner admission | `P4-02`, `P4-03`, `P4-06` |
| 6 | Phase 5 | Phase 4 + Phase 6 gates PASSED | `P5-01` enforcement, `P5-02` after PR #771 renumber, `P5-03`, `P5-04` |
| 7 | Phase 7 | Phases 3, 4, 6 gates PASSED | `P7-01` truth contract, `P7-02` projection, sibling-repo test repair |
| 8 | Phase 8 | Phases 4 and 7 gates PASSED | `P8-01`–`P8-04` |
| 9 | Phase 9 | Phases 6, 7, 8 gates PASSED | `P9-01`–`P9-05`, then `P9-GATE` |

This sequencing is a queue, not an authorization. No Phase 2–9 implementation may begin from this document.

---

## 11. Operating constraints and change control

- No production changes: no Render/Supabase settings, secrets, flags, identities/grants, allowlists, live missions, dispatch, budgets or deployments.
- Engineering Worker identity/session/config is untouched.
- No PR merge, deploy, or branch-protection change.
- No scheduled planner prompt or specialist-selection change.
- No broad refactor or unrelated cleanup.
- A phase passes only with an owner, an acceptance checklist, automated tests, staging/runtime evidence, a rollback path and reviewed sign-off. Code presence, a local test run or a green build is not a pass.
- Owner attestation is recorded separately from independent verification.
- Update this register only through a reviewed documentation change. Do not fork it into a second tracker.

**Current programme verdict:** Phase 0 owner-declared passed; **Phase 1 NOT PASSED**; Phases 2–9 defined, mapped and queued behind gates and owner acceptance.
