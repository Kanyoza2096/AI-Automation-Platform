# Director Dynamic Skill Ecosystem

Status: implemented on `feat/director-dynamic-skill-ecosystem` (additive; no
production migration applied).

## 1. Gap assessment (against `staging` @ `ebd577c`)

| Area | What exists today | Gap this change closes |
| --- | --- | --- |
| Capability declaration | `CapabilityCatalogue` derives capabilities from the explicit `AdapterRegistry`; `CapabilityRequirement` describes what a mission needs | No versioned, human-readable skill contract. A capability was a bare string with no typed I/O, lifecycle, provenance or dependency graph. |
| Role composition | `RoleManifest`, `RoleSynthesizer`, `RolePlan` compose bounded advisory roles | A role is a mission-local persona. There was no reusable, versioned procedure that a future mission can resolve by capability. |
| Planning | `swarm_planning` validates a Director-proposed roster; `runtime_bridge` binds design to the runtime | No dependency-aware DAG over capabilities with ordering, parallelism, fallbacks and an explicit no-skill gap/proposal. |
| Execution | `AdapterRegistry.invoke` is the only native engine invocation boundary | No typed input/output validation per capability, no per-step idempotency journal, no skill-level trust boundary. |
| Outcomes | `ooda_learning` ingests only independently verified cycles; `output_eval` scores artifacts | No bounded, workspace-scoped skill outcome ledger and no advisory (never verified) signal for future selection. |
| Operability | Workforce design/preview/spawn endpoints | No catalog/skill-detail/plan/status/evidence/gap surface for the skill layer. |
| Initial library | Real adapters: `knowledge_base`, `content_drafting`, `content_intelligence`, `condition_engine`, `meta_engine`, `kdo_system_testing`; real deterministic `output_eval` | Skills were not encoded anywhere. This change encodes only capabilities backed by real code. |

Invariants preserved:

- A skill describes a reusable capability. It never grants mission admission,
  execution authority or publishing authority.
- `SkillPlan.publish_permitted` and `SkillExecutionRecord.publish_permitted` are
  always `False`.
- Skills whose side effect class is `internal_write` or `external_action` are
  `governed_handoff` skills. The skill executor refuses to run them; the existing
  Action Kernel / governed handoff path remains the only route.
- The planner never fabricates a capability. No fit produces a structured
  `SkillGap` with a proposal and safe next steps.
- KB-only content work resolves `knowledge.retrieve_brand_material`. External
  research (`research.analyze`) is excluded unless the caller explicitly sets
  `allow_external_research=True`. News entry points are untouched.
- Outcome signals are advisory and unverified. They never rewrite skills,
  permissions, governance or authority.

## 2. Architecture

```
mission requirement (existing workforce / task capability)
        |
        v
SkillRegistry  ---> discover compatible ACTIVE, trusted, version-compatible skills
        |                     (workspace built-ins + workspace-scoped tenant skills)
        v
SkillPlanner   ---> dependency-aware DAG (artifact + task + declared dependencies)
        |            ordering, parallel groups, critical-path deadline, fallbacks
        |            no fit -> SkillGap(proposal, safe_next_steps)
        v
SkillExecutor  ---> typed input/output validation, idempotency journal,
        |            cancellation, bounded deadlines, no arbitrary code
        |            native adapter -> existing AdapterRegistry.invoke
        |            in-process      -> explicitly registered pure callable
        |            governed_handoff-> refused (Action Kernel owns it)
        v
SkillOutcomeLedger -> workspace-scoped outcomes, evidence lineage, bounded
                      advisory signals (verified=False, grants_publish_authority=False)
```

### Skill manifest

`services/director/skills/contracts.py` defines `SkillManifest`:

- stable `skill_id`, `name`, `description`, semantic `version`
- primary `capability` plus taxonomy tags and task applicability
- typed `inputs` / `outputs` (`SkillIOSchema`)
- declared `requires_skills` dependencies with version constraints
- `SkillBinding` to a native adapter, an in-process function or a governed handoff
- expected evidence, timeout, concurrency, token bounds
- runtime compatibility, provenance/owner, trust level, lifecycle
- side effect class and risk class

Versions are immutable: re-registering the same `(skill_id, version)` with a
different content fingerprint is rejected.

### Lifecycle

```
DRAFT -> VALIDATED -> ACTIVE -> DEPRECATED -> DISABLED
           ^            |          |
           |            +----------+--> ACTIVE (reactivate deprecated)
           +--------------------------- DISABLED (operator re-enable)
```

Only `ACTIVE` skills resolve for planning. `VALIDATED` skills are visible in the
catalog but not selectable. `DEPRECATED`/`DISABLED` are never selectable. Every
transition is audited with actor and reason.

### Trust boundary

- `builtin`: shipped with the repository, global, bound to a reviewed adapter.
- `tenant_verified`: workspace-scoped, validated by an operator in that workspace.
- `unverified`: visible only to its workspace, never selectable.
- `third_party`: registration/validation boundary only. Execution is disabled by
  default (`allow_third_party_execution=False`). No code is imported or executed.

## 3. Initial library

| Skill | Capability | Binding | Side effect | State |
| --- | --- | --- | --- | --- |
| `kdo.skill.knowledge.brand_retrieval` | `knowledge.retrieve_brand_material` | native `knowledge_base` | advisory_only | ACTIVE |
| `kdo.skill.content.text_draft` | `content.draft_text` | native `content_drafting` | advisory_only | ACTIVE |
| `kdo.skill.research.web_analysis` | `research.analyze` | native `content_intelligence` | external_read_only | ACTIVE (excluded when `allow_external_research=False`) |
| `kdo.skill.quality.output_eval` | `quality.evaluate_output` | in-process `output_eval` | read_only | ACTIVE |
| `kdo.skill.publish.handoff` | `publish.handoff` | governed handoff `action_kernel` | external_action | ACTIVE, never executed by the skill runtime |
| `kdo.skill.diagnostics.mission_health` | `diagnostics.mission_health` | none yet | read_only | DISABLED (needs a runtime-bound adapter) |
| `kdo.skill.recovery.analyze` | `recovery.analyze` | none yet | advisory_only | DISABLED (needs a runtime-bound adapter) |
| `kdo.skill.verification.independent_review` | `verification.independent` | none | advisory_only | DISABLED (WP-04: only an independent signed verifier can mark PASS) |

Disabled entries are visible with an explicit reason. They are never selectable.

## 4. API

All routes are authenticated and workspace-scoped, mounted on the Director app:

- `GET  /missions/{mission_id}/orchestration/skills/catalog`
- `GET  /missions/{mission_id}/orchestration/skills/catalog/{skill_id}`
- `POST /missions/{mission_id}/orchestration/skills/plan`
- `GET  /missions/{mission_id}/orchestration/skills/plans/{plan_id}`
- `POST /missions/{mission_id}/orchestration/skills/execute` (human operator,
  advisory-safe skills only)
- `GET  /missions/{mission_id}/orchestration/skills/status`
- `GET  /missions/{mission_id}/orchestration/skills/evidence`
- `GET  /missions/{mission_id}/orchestration/skills/gaps`
- `GET  /missions/{mission_id}/orchestration/skills/outcomes`
- `GET  /missions/{mission_id}/orchestration/skills/signals` (always
  `verified: false`, `advisory_only: true`)

Errors are structured reason codes. The response always reports
`authority: "advisory_only"`, `execution_authority_granted: false` and
`publish_permitted: false`.

## 5. Persistence and migration

`migrations/242_director_skill_ecosystem.sql` adds, additively:

- `director_skill_versions` (immutable content per `(skill_id, version, workspace)`)
- `director_skill_audit_events`
- `director_skill_plans`
- `director_skill_executions` (idempotent per `(workspace, plan, idempotency_key)`)
- `director_skill_outcomes`

All writes go through `SECURITY DEFINER` RPCs with workspace/mission scope checks.
No existing object is altered. Rollback statements are in the migration header.

The in-memory registry is the default. When a durable store is attached, the
same operations persist. The API reports `durable: true/false` so an in-memory
state is never presented as durable.

Durable attachment is opt-in and requires both the canonical durable Director
store and `KDO_DIRECTOR_SKILL_DURABLE_ENABLED` (`1`, `true`, `yes` or `on`).
The default is off, so an environment without migration 242 cannot fail at boot.
No feature flag, credential, Render setting, schedule or brand was changed.

### Migration instructions

Do **not** apply to production as part of this change. In a controlled
environment:

```bash
psql "$DIRECTOR_SKILL_TEST_DSN" -f migrations/242_director_skill_ecosystem.sql
```

Then run the opt-in migration test with `DIRECTOR_SKILL_TEST_DSN` set. Without a
real PostgreSQL DSN the test is skipped and is reported as skipped, never as
passed.

## 6. How to add a skill

1. Add a real adapter (native or an explicitly registered in-process callable).
2. Add a `SkillManifest` to `services/director/skills/library.py` with typed
   inputs/outputs, binding, evidence, timeout and compatibility.
3. Register it with lifecycle `VALIDATED`, then transition to `ACTIVE` through
   the audited operator path.
4. Add a contract test for the manifest and an execution test against the real
   adapter (or the real in-process callable).
5. Deprecate by transitioning to `DEPRECATED`; disable by transitioning to
   `DISABLED`. Never edit a published version in place.

## 7. Recovery / runbook

- **Plan blocked, `no_active_skill`**: inspect
  `GET .../skills/gaps`. The proposal lists the required capability and candidate
  engines. Do not invent a tool; register a real adapter + manifest or hold.
- **Skill disabled/untrusted**: a skill is visible but not selectable. Transition
  it through `VALIDATED -> ACTIVE` only after its adapter contract test passes.
- **Execution `outcome_unknown`**: the native adapter timed out. Do not retry
  automatically. Reconcile through the existing worker-wave reconciliation path.
- **Execution `handoff_required`**: the skill is a governed handoff. Use the
  existing publish handoff route; the skill runtime will never publish.
- **Durable store unavailable**: the API reports `durable: false`. Do not treat
  in-memory plans as durable after a restart.

## 8. Authority boundaries (explicit)

| Decision | Owner |
| --- | --- |
| Mission admission | existing workspace mission admission |
| Plan selection | Director + skill planner (advisory) |
| Execution authority | existing mission execution guard / Action Kernel |
| Publishing authority | existing governed handoff + approval policy |
| Verification (PASS) | independent signed verifier only (WP-04) |
| Skill outcome learning | advisory signals only; never rewrites authority |


## 9. Test evidence

Commands run on the feature branch (Python 3.13 locally; CI targets 3.11):

```bash
python -m pytest -q \
  tests/test_director_skill_contracts.py \
  tests/test_director_skill_registry.py \
  tests/test_director_skill_composition.py \
  tests/test_director_skill_execution.py \
  tests/test_director_skill_outcomes_ooda.py \
  tests/test_director_skill_persistence.py \
  tests/test_director_skill_api.py

DIRECTOR_SKILL_TEST_DSN="postgresql:///skill_test" \
  python -m pytest -q tests/test_director_skill_migration_postgres.py
```

Result: **64 passed** with the PostgreSQL DSN set. Without a DSN the migration
test is reported as **1 skipped**, never as passed. The PostgreSQL test applies
the real migration to a real database and checks version immutability, lifecycle
transition, plan scope, execution idempotency and listing, outcome listing,
cross-workspace denial and `service_role`/`anon` function privileges.

Related Director regressions were also run:

```bash
python -m pytest -q \
  tests/test_director_adaptive_workforce_api.py \
  tests/test_director_collaboration_api.py \
  tests/test_director_capability_catalog.py \
  tests/test_director_mission_health_api.py \
  tests/test_director_mission_runtime.py
```

Result: **119 passed**.

The CI workflow `.github/workflows/director-skill-ecosystem-tests.yml` runs the
same suites, with a PostgreSQL 16 service for the migration job.

## 10. Limitations and deliberate non-goals

- **The live worker-wave hot path is not rewired in this PR.** The skill service,
  planner, executor and API are integrated into the Director app, and
  `SkillService.plan_from_workforce_design` consumes the existing workforce
  design. The next step is to replace the static `run_spawned_wave` inputs with a
  skill plan. That touches `worker_loop.py` / `dispatch_gate.py`, which have
  active PRs, so it is deliberately left as a separate, independently tested
  change rather than a conflicting edit here.
- **Durable plans are inspection-only after a restart.** A plan must be
  re-planned in the current process before execution. This is deliberate: a
  persisted plan is not proof that the current catalogue, adapter registry or
  mission scope still matches it.
- **Third-party execution is disabled.** Registration, validation, trust and
  lifecycle boundaries exist and are tested, but no third-party code is imported
  or executed.
- **Disabled capabilities stay disabled.** Mission-health diagnostics, recovery
  analysis and independent review have no bound adapter. They are visible with a
  reason and cannot be selected or fabricated.
- **No new publishing path.** `kdo.skill.publish.handoff` is a declaration only.
  The skill executor returns `handoff_required`; the Action Kernel and approval
  policy remain the only publication route.
- **No per-post approval was added.** Already-authorised publishing remains
  autonomous through the existing path.
- **No external topic research by default.** KB-only work uses the brand
  Knowledge Base. `research.analyze` requires an explicit
  `allow_external_research=True`.
- **News was not restarted or expanded.** No news entry point was touched.
- **No brand, schedule, job, credential, Render or KCPG Gateway change.** The
  migration was not applied to production.
