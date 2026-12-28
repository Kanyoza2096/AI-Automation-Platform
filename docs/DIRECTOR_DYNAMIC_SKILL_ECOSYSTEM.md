# Director Dynamic Skill Ecosystem

Status: implemented on `feat/director-dynamic-skill-ecosystem` (additive; no
production migration applied, rollout flag still off). The live bounded worker
wave now consumes a `SkillPlan` and executes the selected ACTIVE/trusted manifest
through the existing claimed-agent runtime path, with typed input/output
validation and execution lineage; see section 4.1. Migration 242 is hardened so
outcomes must bind to a real workspace-scoped plan and execution (section 5).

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
| `kdo.skill.condition.brand_health` | `calculate_brand_health` | native `condition_engine` | read_only | ACTIVE (workspace observations only; never invokes the action executor) |
| `kdo.skill.quality.output_eval` | `quality.evaluate_output` | in-process `output_eval` | read_only | ACTIVE |
| `kdo.skill.publish.handoff` | `publish.handoff` | governed handoff `action_kernel` | external_action | ACTIVE, never executed by the skill runtime |
| `kdo.skill.diagnostics.mission_health` | `diagnostics.mission_health` | none yet | read_only | DISABLED (needs a runtime-bound adapter) |
| `kdo.skill.recovery.analyze` | `recovery.analyze` | none yet | advisory_only | DISABLED (needs a runtime-bound adapter) |
| `kdo.skill.verification.independent_review` | `verification.independent` | none | advisory_only | DISABLED (WP-04: only an independent signed verifier can mark PASS) |
| `kdo.skill.platform.health_snapshot` | `platform.health.snapshot` | native `meta_engine` | read_only | DISABLED (platform scope; not executable in a workspace wave) |
| `kdo.skill.testing.system_verify` | `system.verify.read_only` | native `kdo_system_testing` | read_only | DISABLED (optional `internal_write` engine; not default-registered) |

Disabled entries are visible with an explicit reason. They are never selectable.

`NATIVE_ENGINE_TRACE` in `services/director/skills/library.py` records all five
default-registry engines plus the optional System Testing engine, with the real
adapter class, capability, scope and whether the engine is wave-executable. The
KB-only retrieve -> draft workflow needs exactly two native engines
(`knowledge_base`, `content_drafting`); `condition_engine` adds a real read-only
brand-health gate, `content_intelligence` is bound but excluded by KB-only
constraints, and `meta_engine` / `kdo_system_testing` stay DISABLED rather than
being fabricated into workspace capabilities.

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

Workspace skill lifecycle management (register draft, inspect, validate,
transition) lives on separate workspace-scoped routes — see section 4.4.

Errors are structured reason codes. The response always reports
`authority: "advisory_only"`, `execution_authority_granted: false` and
`publish_permitted: false`.

## 4.1 Live bounded worker-wave integration

`services/director/skills/wave_integration.py` joins the planner to the real
execution path. For the exact agents a wave is about to run, it:

1. reads each persisted agent's `task_id`, `engine_id` and `capability`;
2. resolves each capability through the workspace-scoped registry against the
   live `AdapterRegistry` (ACTIVE, trusted, version-compatible, native only);
3. rejects any step that would need a new agent, an in-process function, a
   governed handoff or an engine that is not registered;
4. maps the plan's dependency groups onto the selected agent ids; and
5. returns an explicit `SkillWaveHold` with `SkillGap` records when no real
   skill fits.

`run_coordinated_wave` calls this before any colony claim. `run_spawned_wave`
then executes the groups in order inside the existing wave budget. It does not
stop at grouping: every selected step is turned into a
`WaveSkillExecutionGuard` and passed to
`MissionOrchestrationRuntime.execute_agent(..., skill_guard=...)`, the same
claimed-agent path the Director already uses. The real runtime then:

1. re-checks the step against the persisted agent (`task_id`, `engine_id`,
   `capability`) and rejects a plan/agent mismatch before any adapter call;
2. validates the bounded inputs against the selected manifest's typed input
   schema, before capacity reservation or adapter invocation;
3. invokes the adapter exactly once through the existing `AdapterRegistry`
   (which still enforces `ExecutionAuthority`, workspace authorization,
   capacity leases and adapter identity);
4. validates the `EngineContribution` against the manifest's typed output
   schema and records an `output_valid` flag plus reason codes;
5. writes the execution journal and appends skill-step and manifest-fingerprint
   evidence refs to the contribution; and
6. records `skill_step_id` / `skill_id` / `skill_version` on the agent result and
   the durable wave summary.

A dependent group is skipped with `skill_dependency_not_completed:<step>` when
its prerequisite did not complete; an exhausted wave budget is recorded as
`wave_deadline_exhausted`, never as a truncated adapter timeout. An invalid typed
output marks the step `failed` (with `skill_output_schema_invalid:<codes>`) and
is never retried automatically. A replay returns the recorded contribution and
does not invoke the adapter again.

### Bounded wave budget

The legacy worker wave is capped at `MAX_RUN_SECONDS` (120s). The KB-only
retrieve -> draft chain declares 45s + 120s = 165s of per-step timeouts, so a
120s cap cannot run it without truncating the draft step. A skill-bound wave
instead runs under `MAX_SKILL_WAVE_SECONDS` (300s), and the effective budget is
derived from the plan:

- `budget_source: "requested"` when the declared critical path already fits the
  requested budget;
- `budget_source: "plan_critical_path"` when the chain needs more than requested
  but fits the ceiling: the effective budget is the critical path plus a 5s
  scheduling margin, bounded by the ceiling;
- an explicit `SkillWaveHold` (`skill_wave_budget_exceeds_max`, or the planner's
  `skill_deadline_exceeded`) when the chain cannot fit the ceiling.

No step timeout is ever lowered below its declaration. A step is started only
when the remaining wave budget covers its declared floor (the larger of its
adapter route requirement and its manifest timeout); otherwise it is skipped
with `wave_deadline_exhausted`. The receipt records `wave_budget_seconds` and
`wave_budget_ceiling_seconds`, and the plan view records
`requested_budget_seconds` / `effective_budget_seconds` / `budget_source`. The
colony claim lease is sized to the effective budget so a claim cannot expire
mid-step. The legacy (no-plan) path keeps the 120s cap.

The plan is advisory composition only. It cannot add an agent, grant execution
authority, verify a task or publish. A `publish.handoff` step is refused before
dispatch, so publication stays on the existing Action Kernel / outbox path.

## 4.2 Advisory runtime additions (evidence passing + OODA)

`services/director/skills/wave_advisory.py` adds the two caller-side
responsibilities that `wave_integration` leaves out. Both run only when a
`SkillWavePlan` is actually bound, so the pre-integration path is byte-for-byte
unchanged.

- **Upstream evidence passing.** For each agent, the runtime reads the task's
  `depends_on` and appends any completed/partial upstream contribution (summary
  plus evidence refs) to `source_material` as a bounded, labelled block
  (`KDO_SKILL_EVIDENCE_JSON`, "evidence only"). It is delivered to the adapter
  through `dispatch_inputs`, which the durable request fingerprint excludes, so a
  replay after the board changes still matches the original admission.
- **Advisory outcomes + OODA.** After the wave, the plan's step lineage is
  recorded as a `SkillExecutionRecord` (`service.record_runtime_execution`).
  When the real runtime already executed the step, that record is used verbatim
  (same step ids, output, `output_valid` and reason codes); it never re-invokes an
  adapter and is idempotent on `execution_id`. The resulting signals are offered
  to OODA as explicitly **inadmissible** candidates: `advisory_only=true`,
  `verified=false`, `grants_publish_authority=false`,
  `admissible_for_ooda=false`. Replayed waves are not recorded. The durable
  write order is plan → execution → outcome, because migration 242 requires an
  outcome to reference a real workspace-scoped execution that references a real
  plan.

The wave result carries `skill_evidence` (which upstream task fed which agent)
and `skill_advisory` (execution id, step statuses, candidates). Both always report
`publish_permitted=false`, `execution_authority_granted=false` and
`task_approval_or_verification_performed=false`. A skill outcome is never task
verification (WP-04); it is a learning/advisory signal only.

Tests: `tests/test_director_skill_wave_advisory.py` (unit + live
`run_coordinated_wave` proving the downstream adapter receives the evidence and
the advisory block is recorded and inadmissible).

### Dependency input bridge (planning-time `topic`)

`services/director/skills/dependency_inputs.py` closes a gap that evidence
passing cannot: `wave_advisory` appends to `source_material` **after** planning,
so a second wave could not satisfy a manifest-required input that the completed
first wave had already produced.

Production trace (2026-12-28): a two-task plan (Knowledge Base retrieval →
`content.draft_text`) executed as two waves. The retrieval wave completed. The
drafting wave then planned alone, `topic` was absent from the admitted
`inputs_preview` (migration 246 persists brand identity and editorial context),
and both `director_skill_plans` rows were BLOCKED with
`required_input_unavailable:topic` under `max_steps=1`,
`knowledge_base_only=true`, `allow_external_research=false`.

Ordering alone does not explain the missing input, and reordering alone would not
fix it:

| Stage | Carries `topic`? |
| --- | --- |
| `scheduled_mission_processor` proposal | yes - `inputs_preview.topic = objective[:300]`, `brief = objective[:3000]` |
| `scheduled_mission_admission` normalisation | yes - validated and forwarded |
| admission RPC `persist_director_workspace_mission_admission` (migration 246) | **no** - `v_preview` is rebuilt from the tenant-scoped brand row and copies only `brand_id`/`brand_slug`/`brand_name`/`audience`/`voice` |
| `_get_workspace_mission_task` hydration | faithful - returns the stored payload unchanged |
| worker-wave route `safe_preview` | copies `topic` only if the payload has one |

So the canonical payload never contains a `topic` for a scheduled mission, and
the objective survives only as `description` free text. That is correct: an
objective is an instruction, not a subject. Promoting it to `topic` at admission
or in this bridge would fabricate the value the planner is supposed to withhold -
and it would let a model-authored objective displace the Knowledge Base selection
the drafting adapter is actually fed at execution time
(`_merge_advisory_dependency_context`). The bridge therefore reads the genuine
completed contribution instead. These contracts are pinned by
`test_admission_rpc_persists_brand_identity_only_in_inputs_preview`,
`test_admission_rpc_keeps_the_objective_only_as_free_text` and
`test_proposal_path_maps_the_objective_to_a_proposal_only_topic`.

The bridge runs inside `run_coordinated_wave`, before `build_wave_skill_plan`, and
derives only inputs that genuinely exist:

| Source | Read from | Notes |
| --- | --- | --- |
| `upstream_knowledge_base_contribution` | the `KB_TOPIC:` line of a completed, advisory-only contribution from the exact `knowledge_base` / `knowledge.retrieve_brand_material` specialist on a declared `depends_on` task | mirrors `MissionOrchestrationRuntime` exactly (table below) |
| `admitted_task_topic` | an explicit structured `topic` on the admitted task payload | used only when the dispatch inputs lost it; no grant needed, it is the task's own admitted field |

Dependency authorization is the runtime's, not an approximation of it:

| Dependency task status (scoped `director_tasks` row) | Usable source |
| --- | --- |
| row unreadable, or outside this workspace/mission | none - `dependency_task_payload_unavailable` |
| `completed` / `verified` | canonical `task_results` summary only (`dependency_result_missing` when absent) |
| `planned` / `approval_required` / `approved` | only a contribution whose entry, persisted agent row and that row's own grant are all exactly `completed` and advisory-only, **and** whose specialist pair the dependency payload's `allowed_specialists` contains (`dependency_specialist_not_allowed_by_task` otherwise) |
| anything else (`outcome_unknown`, `needs_reconciliation`, `running`, ...) | none - `dependency_task_not_completed`, never retried |

`partial` is not a usable conclusion: only `completed` is, exactly as in
`_completed_advisory_dependency_contribution`. A `task_results` summary with no
verified grant is never a source for a non-canonical task. The consuming task
must additionally allow its own specialist pair in its own
`allowed_specialists`, mirroring `ensure_task_dependencies_ready`.

It never derives a topic from free text: the task `title`, `description`,
composed objective and the mission's scheduled-post caption are instructions, not
subjects. A topic longer than the skill's 300-char input limit is refused rather
than truncated. Two different Knowledge Base selections across two dependencies
are reported as `topic_sources_disagree` instead of silently picking one. An
`outcome_unknown` / `needs_reconciliation` upstream is never a source and is
never retried.

Bridged values are delivered to the planner and to the adapter as derived
context; the admitted inputs stay the durable request identity. Provenance is
recorded in `skill_input_bridge` on the wave result, in the durable wave summary,
and on a `skill_gap_hold` response (including refusal reason codes). No new
authority: `publish_permitted=false`, `execution_authority_granted=false`,
`authority=advisory_only`.

Tests: `tests/test_director_skill_dependency_inputs.py` (29) - provenance,
admitted-topic precedence and divergence reporting, no free-text promotion,
refusal of an uncertain or `partial` upstream, disagreement, over-limit refusal,
missing dependency row, dependency allowlist, downstream allowlist,
summary-without-grant refusal, admission-RPC reconciliation contracts, plus live
`run_coordinated_wave` cases for completed retrieval → drafting plan, missing
topic → fail-closed hold, unreadable dependency row → hold, dependency allowlist
denial → hold, uncertain retrieval → hold, and workspace isolation.

## 4.3 Exact activation conditions

Both flags are environment variables read at call time, default **off**. Neither
is enabled by this change, and no Render/production setting was touched.

| Flag | Default | What it turns on | What it does **not** do |
| --- | --- | --- | --- |
| `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` | off | Planning the live worker wave through the skill catalogue, in-plan dependency ordering, upstream evidence passing, advisory outcome recording | Does not create agents, engines or skills; does not publish; does not change the Action Kernel |
| `KDO_DIRECTOR_SKILL_DURABLE_ENABLED` | off | Mirroring registry/plan/execution/outcome records into migration 242 via service-role RPCs | Does not make the durable row authoritative; in-memory state stays authoritative |

Accepted truthy values are `1`, `true`, `yes`, `on` (case-insensitive).

**Wave integration** turns on for a wave only when **all** of these hold:

1. `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` is truthy;
2. a `SkillService` is constructible (it is cached on `app.state`);
3. `runtime.adapters` is present and `AdapterRegistry.describe()` succeeds;
4. every selected agent has a `task_id`, a `capability` and an `engine_id`;
5. every capability resolves to an ACTIVE, trusted, version-compatible,
   **native** skill bound to exactly that agent's engine;
6. the plan status is `READY` or `PARTIAL` and its critical path fits the wave
   budget;
7. `run_spawned_wave` receives the plan's `execution_guard`, and every claimed
   agent's persisted identity matches its step (a missing guard is rejected with
   `worker_wave_skill_guard_required`).

If 1–3 fail, the route silently keeps the existing worker path (logged as
`director_skill_wave_service_unavailable` / `director_skill_wave_planning_failed`).
If 4–7 fail, the route returns `status: "skill_gap_hold"`, `accepted: false`,
`requires_operator_attention: true` and performs **no** claim and **no** adapter
call. A hold is never retried automatically.

**Durable persistence** turns on only when
`KDO_DIRECTOR_SKILL_DURABLE_ENABLED` is truthy **and** the Director store is the
canonical durable store (it exposes `durable is True` and a Supabase client). If
either is missing, the service reports `durable: false`. Migration 242 is not
required to boot; it is required only for `durable: true`.

**API surface** (catalog, describe, plan, status, evidence, gaps, outcomes,
signals) is mounted regardless of both flags, because it is read-only and
workspace-scoped. `POST .../skills/execute` requires authenticated write access
**and** a human operator, and can only run advisory/read-only skills; it is not
part of the autonomous publish path.

### Rollout order

1. Apply migration 242 in a controlled environment (not production here) and run
   `tests/test_director_skill_migration_postgres.py` with
   `DIRECTOR_SKILL_TEST_DSN`.
2. Enable `KDO_DIRECTOR_SKILL_DURABLE_ENABLED` in a staging environment and
   confirm `durable: true` on the catalog route.
3. Confirm every capability a workspace's waves need resolves to an ACTIVE
   native skill; a missing one is a hold, not a fallback.
4. Enable `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` last, per environment.
   Watch for `skill_gap_hold` and `director_skill_wave_planning_failed`.

## 4.4 Workspace skill lifecycle management API

Four workspace-scoped, authenticated routes let an operator register a tenant
skill as a draft, inspect it, validate it and move it through the existing
lifecycle graph. They are deliberately **workspace**-scoped (no mission segment)
because a skill catalogue belongs to a workspace, not a mission. None of them
admits a mission, executes a skill, or publishes:

- `POST /workspace/skills/register` (human operator) — register a tenant skill
  that must start in `DRAFT`.
- `GET  /workspace/skills/{skill_id}[?version=…]` — inspect one visible version.
- `POST /workspace/skills/{skill_id}/validate[?version=…]` — run deterministic
  validation and report the result; it never changes lifecycle.
- `POST /workspace/skills/{skill_id}/transition` (human operator) — transition
  `{version, target, reason}` through the registry.

### Draft registration, validation, activation and execution are four steps

| Step | What it means | What it does **not** mean |
| --- | --- | --- |
| Draft registration | An immutable tenant version is recorded in `DRAFT`, bound to the authenticated workspace, by an identified human operator. Fingerprint covers every field. | Not activation, not execution, not a trust claim, not proof a binding exists. |
| Validation | A deterministic, read-only check that the manifest contract holds and every declared binding resolves to a real native adapter / in-process callable that the skill runtime could execute. | Does not transition, does not grant execution or publish authority, does not verify output. |
| Activation (`VALIDATED -> ACTIVE`) | The version becomes selectable for planning inside its workspace. | Not permission to publish or to act externally; execution still passes the worker-wave guard and the Action Kernel. |
| Execution | A bounded adapter/in-process call inside the existing mission execution boundary. | Never a publish; governed-handoff steps are refused by the skill runtime. |

Registration rules (enforced in `_manifest_from_body` + the registry):

- the workspace is taken from the authenticated request context, never from the
  body; an injected `workspace_id` is ignored;
- `trust_level == builtin` is rejected (`403 tenant_cannot_register_global_builtin`);
  provenance `source` is derived (`tenant` / `third_party`), never caller-chosen;
- the lifecycle must be `DRAFT`; a tenant cannot register as `VALIDATED`/`ACTIVE`;
- the version fingerprint must be stable, so `provenance.created_at` is required
  (part of the fingerprint) — an identical retry is idempotent, a changed body
  under the same version is `409 skill_version_immutable_conflict`;
- invalid manifests (`SkillContractError`) are `422`; missing human operator is
  `403`; cross-workspace versions are `404`.

Validation rules (`services/director/skills/validation.py`): six deterministic
checks — `manifest_contract`, `runtime_compatibility`, `trust_activatable`,
`binding_kind`, `binding_available`, `execution_contract`. Native bindings must
appear in the live `AdapterRegistry` with the declared capability; in-process
bindings must exist in the registered callable map; governed-handoff bindings are
reported as not skill-executable. Validation is **non-destructive**: it returns
`blocked_reasons` and `automatically_validated: false`, and the lifecycle is
unchanged. If no live binding can be proven (no adapter registry, engine absent,
capability absent, callable missing) the version stays in `DRAFT`.

Transition rules: the route only accepts targets the registry graph already
allows (`LIFECYCLE_TRANSITIONS`). `DRAFT -> ACTIVE` is rejected. The one added
gate is that `… -> VALIDATED` runs validation first and fails closed with
`409 skill_validation_blocked` plus the validation view when any check fails. An
empty reason is `422 skill_transition_reason_required`. Actor and reason are
written to the audit trail; `actor_id` is the authenticated principal.

Every response carries `authority: "advisory_only"`,
`execution_authority_granted: false` and `publish_permitted: false`, including
after a version reaches `ACTIVE`.

### Safety / rollback of this layer

- No migration was added: the routes reuse the migration 242 RPCs
  (`record_director_skill_version`, `transition_director_skill_version`,
  `append_director_skill_audit_event`) and the in-memory registry.
- No Render env var, scheduler, admission, Action Kernel, publishing or
  worker-wave behaviour changed; `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED`
  stays off.
- To roll back: remove the four routes and the `transition_tenant_skill` /
  `register_draft_skill` service methods. In-memory registrations are
  process-local; durable rows can be left in place (they are already
  workspace-scoped and audit-logged) or purged with the migration 242 rollback
  in a controlled environment. Do not edit a published version in place.

## 5. Persistence and migration

`migrations/242_director_skill_ecosystem.sql` adds, additively:

- `director_skill_versions` (immutable content per `(skill_id, version, workspace)`)
- `director_skill_audit_events`
- `director_skill_plans`
- `director_skill_executions` (idempotent per `(workspace, plan, idempotency_key)`)
- `director_skill_outcomes`

All writes go through `SECURITY DEFINER` RPCs with workspace/mission scope checks.
No existing object is altered. Rollback statements are in the migration header.

Table isolation matches migrations 234/240: RLS is enabled on all five tables and
`ALL` is revoked from `PUBLIC`, `anon`, `authenticated` **and** `service_role`, so
the only path to the data is the audited RPC surface. `service_role` keeps
`EXECUTE` on the RPCs and no table privilege; a direct insert could otherwise
write a version or plan with no audit event and flip `lifecycle` outside the
transition RPC. `record_director_skill_version` also rejects a payload without a
`workspace_id` key and rejects a non-`builtin` version with an empty workspace, so
a tenant-trust skill can never become a global row visible to every workspace.
SECURITY DEFINER functions pin `search_path = public` and the mission-scope
helper resolves `public.director_missions` explicitly (and fails closed when it is
absent).

Lineage integrity is enforced in the schema and in the RPCs:

- `director_skill_executions.plan_id` references `director_skill_plans(plan_id)`
  and `director_skill_outcomes.execution_id` references
  `director_skill_executions(execution_id)`. The constraints are added `NOT VALID`
  so an existing deployment with pre-hardening rows can still migrate, while every
  new insert is checked.
- `record_director_skill_execution` rejects a plan that does not exist in the
  same workspace (`skill_execution_plan_not_found`) and a plan/mission mismatch
  (`skill_execution_mission_mismatch`).
- `record_director_skill_outcomes` rejects an invented plan
  (`skill_outcome_plan_not_found`), an invented execution
  (`skill_outcome_execution_not_found`), and a plan/execution pair that belongs to
  different plans or missions (`skill_outcome_execution_binding_mismatch`).
- Advisory outcomes may not claim `verified`, `grants_publish_authority` or
  `admissible_for_ooda`, and may not set `advisory_only=false`; the RPC raises
  `skill_outcome_authority_contract_invalid`. Accepted rows are normalised to
  `advisory_only=true`, `verified=false`, `grants_publish_authority=false`,
  `admissible_for_ooda=false`.
- Reusing an `outcome_id` for a different plan/execution/status is rejected with
  `skill_outcome_immutable_conflict`, so an idempotent replay cannot silently
  mask a changed lineage.

The service persists plan → execution → outcome in that order, and
`SkillService.execute` persists an explicitly supplied plan before running it, so
an execution can never reference a plan that was never stored.

The in-memory registry is the default. When a durable store is attached, the
same operations persist. The API reports `durable: true/false` so an in-memory
state is never presented as durable.

Attachment is not durability. A store can be attached while its write RPCs
fail, so the API reports `durable_verified` (true only after a durable write was
acknowledged most recently) and a `persistence` block with `status`
(`unattached` / `unknown` / `verified` / `degraded`), write counters, the last
sanitized failure reason, and reason codes. `?probe_persistence=true` on the
catalog route performs a bounded read that proves reachability without ever
marking the store verified. The underlying exception message is never exposed;
only a bounded, sanitized reason code is.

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
  tests/test_director_skill_api.py \
  tests/test_director_skill_wave_integration.py \
  tests/test_director_skill_wave_api.py \
  tests/test_director_skill_wave_publish_regression.py \
  tests/test_director_skill_wave_advisory.py \
  tests/test_director_skill_wave_execution.py

DIRECTOR_SKILL_TEST_DSN="postgresql:///skill_test" \
  python -m pytest -q tests/test_director_skill_migration_postgres.py
```

Result: **106 passed, 2 skipped** for the skill suite on Python 3.13 (the two
PostgreSQL tests skip without a DSN, and are reported as skipped, never as
passed). The new `tests/test_director_skill_wave_execution.py` (9 tests) drives
the real `MissionOrchestrationRuntime` and the real `run_spawned_wave` with the
real `WaveSkillExecutionGuard`, proving: selected skill id/version/engine is
enforced; typed inputs are rejected before the adapter; typed outputs are
validated and invalid output fails the step without retry; the adapter is
invoked exactly once; replay returns the recorded contribution without a second
invocation; and every result stays `advisory_only` with publish/approval denied.

The PostgreSQL test now contains two tests and was run against **PostgreSQL
17.12**. It applies the real migration to a real database and checks version
immutability, lifecycle transition, plan scope, execution idempotency and
listing, outcome listing, cross-workspace denial, `service_role`/`anon` function
privileges, and the new lineage integrity: invented plan/execution ids, a plan
used with the wrong mission, a plan/execution binding mismatch, and authority
claims on an advisory outcome are all rejected.

Result on PostgreSQL 17.12: **2 passed**.

Related Director regressions were also run:

```bash
python -m pytest -q \
  tests/test_director_skill_*.py \
  tests/test_director_mission_runtime.py \
  tests/test_director_colony.py \
  tests/test_director_colony_api.py \
  tests/test_director_colony_dispatch_integration.py \
  tests/test_director_governed_worker_loop.py \
  tests/test_blackboard_coordination.py
```

Result: **280 passed, 2 skipped**.

The CI workflow `.github/workflows/director-skill-ecosystem-tests.yml` runs the
same suites, with a PostgreSQL 16 service for the migration job.

## 10. Limitations and deliberate non-goals

- **Live integration is opt-in.** The worker-wave route consumes a `SkillPlan`
  only when `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` is on and a real
  adapter registry is present. With the flag off, the existing static worker
  path is unchanged. Enabling it on a workspace with external-research tasks
  will hold those tasks rather than let them run outside the KB-only constraint;
  enable it after the workspace catalogue has the skills it needs.
- **A plan is per-wave, not a persisted execution authority.** The durable plan
  row is evidence. A replay returns the persisted wave receipt without
  re-planning; it does not replay a plan against a changed catalogue.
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

### 10.1 Residual risks (post-merge security audit)

Accepted, documented, not fixed here:

- **The new foreign keys are `NOT VALID`.** `director_skill_executions.plan_id`
  and `director_skill_outcomes.execution_id` are enforced for new inserts, but
  pre-existing rows (if any) are not scanned at migration time. This keeps the
  migration safe on a database that already holds skill rows; run
  `ALTER TABLE ... VALIDATE CONSTRAINT ...` after a manual review if strict
  historical validation is required.
- **Audit events are not scope-checked by the RPC.**
  `append_director_skill_audit_event` trusts the `workspace_id`/`skill_id` in its
  payload. Only `service_role` can call it and the app always writes its own
  event, but a compromised backend could forge an audit row for another
  workspace. Closing it needs an event-to-object lookup the current schema does
  not support.
- **The DB does not enforce the lifecycle graph.** `transition_director_skill_version`
  is a compare-and-set on `lifecycle` plus the immutability trigger; the
  `DRAFT→VALIDATED→ACTIVE` map lives in Python (`LIFECYCLE_TRANSITIONS`). A
  direct `service_role` call could jump states (now blocked by the table revoke
  above, which is why that revoke matters).
- **Object ids are globally unique, not workspace-unique.** `plan_id`,
  `execution_id` and `outcome_id` are primary keys, so two workspaces cannot hold
  the same id. Ids are content hashes, so a collision is not a leak: the second
  insert fails closed with a unique violation.
- **Durable mirroring is best-effort.** A persistence failure is logged, never
  raised into the wave, and the in-memory journal stays authoritative. A restart
  can therefore lose advisory lineage that never reached the store.
- **A skill disabled between planning and execution** is now rejected at
  execution time (`skill_not_active:*`, `skill_trust_level_not_allowed:*`,
  `skill_not_executable`) instead of being invoked.
- **A wave whose planning infrastructure fails** (not a capability gap) falls
  back to the existing worker path with only a warning log; there is no metric or
  alert for `director_skill_wave_planning_failed` yet.
- **No Director-side alerting** on `skill_gap_hold`; it is visible on the wave
  receipt and in logs only.
