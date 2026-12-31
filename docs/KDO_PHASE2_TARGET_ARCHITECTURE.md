# Phase 2 — Target architecture and rationalization plan

Input: `docs/KDO_PHASE1_ARCHITECTURE_AUDIT.md` (measured inventory).
Status: **plan only.** No behaviour changes in this phase. Freeze applies: no new
feature work lands while simplification is in flight.

## 1. Minimum necessary architecture

One deployment, two processes, one governed execution path, one verifier topology.

```
                 ┌──────────────────────────────────────────────┐
Render service   │ container (honcho)                           │
 (free, 512 MiB) │  web        : HTTP surface, Director, KB,    │
                 │               in-process verifier, web loops │
                 │  automation : action-outbox drainer +        │
                 │               due business automations       │
                 └──────────────────────────────────────────────┘
                                   │
        Scheduler ──► Director ──► bounded Swarm ──► content
                                   │
                        governed Action Outbox ──► Action Kernel ──► providers
                                   │
                          evidence ──► in-process verifier (independent keys)
```

Four invariants that the target architecture must keep, because they are the
reason the system is safe today:

1. Admission is not publish authority; publishing goes through the governed outbox
   and its approval policy.
2. A model completion is never verification; verification needs canonical evidence
   plus an independent signed verifier.
3. `outcome_unknown` is never relabelled success and never auto-retried.
4. Scheduled and manual publishing take the same governed path.

## 2. One authoritative implementation per responsibility

| Responsibility | Authoritative implementation | Duplicate / drift found | Action |
| --- | --- | --- | --- |
| HTTP surface | `main.py` mount table → `routes/*`, `api/routers/*` | 477 routes, 77 modules, no duplicate path+method | SIMPLIFY: retire routes per Phase 5, not in bulk |
| Mission admission | `services/director/scheduled_mission_admission.py` + scheduler delegation | none found | KEEP |
| Orchestration | `services/director/orchestration/*` (runtime, colony, dispatch gate, skill plan) | `services/director/multi_organisation.py`, `controlled_autonomy.py`, `adaptive_learning.py` unreachable | CONSOLIDATE in Phase 4 |
| Content generation | orchestration adapters (`content_drafting_adapter`, engine registry) | `services/rendering/*` + `card_renderer` (unreachable) | RETIRE candidate in Phase 5 |
| Governed execution | `services/action_outbox_worker.py` + `services/action_kernel.py` | `services/publish_worker.py` (legacy, unreachable) | CONSOLIDATE in Phase 6 |
| Publishing reconciliation | `core/publish_outbox.py`, `services/job_service.py` | none found | KEEP |
| Verification | `services/verification/*` in-process | `proxy.py`, `process_launcher.py` (unreachable, rollback path) | KEEP as rollback |
| Knowledge base | `services/knowledge_base.py`, `services/knowledge_providers/*` | `knowledge_providers/notion.py` + `contracts.py` unreachable | DECIDE in Phase 5 |
| Health / readiness | `services/operational_readiness.py`, `services/unified_health.py`, `api/health_unified.py` | three health entry points (`/health`, `/health/live`, `/health/ready`, `/health/detailed`) | SIMPLIFY in Phase 3 |
| Background loops | `workers/automation_worker.py` (automation), `lifecycle.py` (web) | `services/scheduler_registry.py` documents loops but enforces nothing | SIMPLIFY in Phase 3 |
| Identity / authorization | `core/security/deps.py`, `core/species_auth.py` | — | KEEP |
| Email triage | `routes/email_routes.py`, `routes/email_triage_routes.py` | `services/email_cleanup_scheduler.py` (unreachable) | RETIRE candidate in Phase 5 |
| Engineering vertical | `services/kdo_engineering_*` + OpenHands adapter | old Engineering Worker startup already removed | KEEP |
| Advisory layers | `council`, `organism`, `species` | 162 / 165 / 208 non-test referencing files | DEFER: prove runtime role first |

## 3. Prioritized removal and consolidation order

Dependency order matters: later items assume earlier ones landed, because they
remove the code that keeps the duplicate alive.

| # | Change | Depends on | Rollback |
| --- | --- | --- | --- |
| 1 | Make `scheduler_registry` honest: either enforce it at startup or mark it documentation-only | — | revert single file |
| 2 | Reduce eager import and boot cost (2.1 s import, 14.5 s boot) | 1 | revert lazy-import edits |
| 3 | Collapse redundant health endpoints to one live/ready pair plus a detailed diagnostic | 2 | revert route registration |
| 4 | Resolve the Card Renderer's single live edge (`core/service_definitions.py`) then retire the cluster | — | revert commit |
| 5 | Retire `email_cleanup_scheduler` (capability stays in email routes) | scope confirmation | revert file deletion |
| 6 | Retire `services/reliability/*` or wire it deliberately | 5 | revert |
| 7 | Consolidate `publish_worker` into the governed outbox | 4–6 | revert |
| 8 | Director/orchestration consolidation (Phase 4 refactor) | 1–3 | per-commit revert |
| 9 | Batch-retire `v6x/v7x/phase9` certification modules | 7 | revert |
| 10 | Decide `council`/`organism`/`species` by runtime role | audit follow-up | n/a |

## 4. What "freeze" means concretely

- No new endpoints, engines, flags or subsystems until Phases 3–6 exit.
- Bug fixes and governance fixes are exempt.
- Every removal commit must move its tests in the same commit, so CI never goes
  green on a stale test that tests deleted code.

## 5. Exit criteria for this phase

- The responsibility table above is accepted as the target.
- Each later phase has a scope statement, a dependency position and a rollback path.
- Nothing is deleted on the basis of the audit alone: each retirement requires its
  own dependency check at the time of removal.

## 6. Council retirement (executed)

The `council` package was retired rather than deferred. Its responsibilities were
already duplicated by `services/director/deliberation/`, and the duplication was
the reason the governance path had two authorities.

What replaced what:

| Retired | Replacement |
| --- | --- |
| `council.engine`, `council.consensus`, `council.orchestration` | `services/director/deliberation/authority.py::DirectorGovernance.decide` |
| `council.personas` (12 personas) | `services/director/deliberation/lenses.py` lens registry |
| `council.policies.governance_safety` | `DirectorGovernance._apply_safety_boundary` (`safety_boundary_human_review`) |
| `council.integration.condition_engine_integration` | `services/director/deliberation/condition_engine.py::bind_condition_engine_with_director_governance` |
| `council.memory.OutcomeMemory` | `core/outcome_feedback.py` + business outcome verification |
| `council.decided` event | `governance.decided` (consumed by `core/synapses.py`) |
| `council` chat engine | `governance` chat engine (legacy name aliased) |

Deliberate compatibility choices, not leftovers:

- `DecisionSource.COUNCIL = "council"` and `DecisionSource.GOVERNANCE` alias share
  the same persisted value, so stored DecisionGate rows keep resolving.
- `intelligence_brain_read_model.DECISION_SOURCES` still lists
  `council_decisions`: that is the persisted table name.
- `ApprovalLevel.GOVERNANCE = "council"` in `services/v69_integration_policy.py`
  keeps previously persisted approvals resolvable.
- `bypass_council` stays beside `bypass_governance` in the certification deny
  lists so a legacy payload cannot slip through a renamed check.

Safety behaviour preserved and tightened:

- High and critical proposals can never be autonomously approved
  (`NON_AUTONOMOUS_RISK` + `safety_boundary_human_review`).
- A caller-declared risk tier may raise the tier but never lower it below the
  action-derived floor, so declaring `trivial` for `delete_workspace` no longer
  buys approval. This closed a gap the old Council router covered by forcing
  destructive actions to critical.
- Governance remains advisory evidence in `core/synapses.py`: it never mints or
  approves execution authority.

Test coverage moved with the code: `test_director_governance_quality.py`,
`test_v68_6_governance_safety_boundary.py`,
`test_condition_engine_governance_approval_fence.py`,
`test_governance_runtime_authority_convergence.py` (asserts no runtime module
imports `council`), and the migrated hardening/cognitive decision suites.

### The publish-path gate is now covered directly

`tests/test_director_governance_publish_gate.py` exercises the real
`DirectorGovernance` (no mocks) across the four outcomes the retired
deliberation step produced, and pins two properties that were previously only
asserted indirectly:

- `skipped` when governance is not required, `unavailable` when the lens
  registry is empty, `veto` when a lens blocks at the veto tier, and
  `needs_revision` for every publish, because `publish` is a HIGH action and the
  safety boundary escalates an approved high-risk result to human review.
- No result carries a `decision_id`, so deliberation cannot mint authority.

One honest caveat, unchanged from the Council era: the canonical pipeline is
called with `risk_level="low"` by default, so the governance plane is consulted
only when a caller declares `medium`/`high`/`critical` risk or passes
`require_governance=True`. The DecisionGate / Action Kernel remains the actual
publish authority for every path. If the intent is for lens governance to run on
every scheduled publish, that is a caller-side change with its own review, not a
retirement edit.
