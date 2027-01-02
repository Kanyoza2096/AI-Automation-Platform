# Repository memory

Persistent notes for future agent sessions. Keep this file current; it is the
only durable context that survives a conversation.

## What this repo is

KDO / AI-Automation-Platform: a multi-tenant automation platform whose central
subsystem is the **Director** (`services/director/`), which admits missions,
spawns agent "engines" in bounded worker waves, records mission events, and
hands off to a governed publish pipeline. Base branch is `staging`.

Key paths:

- `services/director/api.py` (~7.7k lines) - HTTP surface, 113 bare `except Exception`
- `services/director/core.py` (~7k lines) - Director object, `_main_loop`, `_event_drain_loop`
- `services/director/orchestration/runtime.py` (~3.8k) - mission runtime, `execute_agent`, engine Q&A
- `services/director/orchestration/state_machine.py` - event -> state transitions
- `services/director/orchestration/worker_loop.py` - bounded wave runner
- `services/director/workforce/` - capability inference, selection, validation
- `services/director/cognition/` - advisory cognition, calibration, memory
- `services/director/evidence_verification.py` - WP-04 trust boundary
- `services/action_outbox_worker.py` - publish outbox (the most robust component here)

## Hard invariants (never weaken these)

- Director admission/dispatch is **not** publish authorization. Publishing goes
  through the Action Kernel / governed handoff + approval policy.
- No producer self-attestation: a model/provider completion is never task
  verification. `docs/WP04_VERIFICATION_AUTHORITY_CONTRACT.md` requires a
  canonical workspace/mission/task-scoped evidence source plus an independent
  signed verifier with operator-configured **public** keys.
- Never generate, mint, or configure verifier keys; never accept a private key
  in the Director.
- `outcome_unknown` must never be relabeled success, and uncertain waves must
  never auto-retry.

## Verified weaknesses (from three analysis passes)

1. Wave deadline < provider fallback chain: `MAX_RUN_SECONDS=120`,
   `native_adapters.timeout_seconds=75`, NIM 90s + Cloudflare 30s. Route-aware
   deadlines are missing; this caused the 2026-12-17 `outcome_unknown` incident.
2. `outcome_unknown` has no transition out of it (`state_machine.py:1019-1027`);
   only the flag-gated audited operator route can close it.
3. No Director leadership election: every instance runs `_main_loop` +
   `_event_drain_loop` (`core.py:1354-1362`); no `distributed_lock`.
4. Verification is structurally blocked: only trusted evidence producer is
   `kdo-tenant-health-facebook` (`api.py:1274-1285`).
5. Cognition calibration ingests only VERIFIED/INEFFECTIVE outcomes, which can
   never occur -> confidence is permanently uncalibrated.
6. No Director metrics/SLOs; no alerting on blocked missions.
7. 120 tests fail on `staging` (identical on baseline); CI runs only 17 curated jobs.
8. Council/organism/meta_engine are read-only or decorative (council: 3 refs).
9. Capacity/resource leases released on `except`, not `finally`; `CancelledError`
   bypasses -> up to 900s slot leak.

## Director intelligence intent (USER DESIGN GOAL - not implemented yet)

Discussed 2026-12-17. The operator wants the Director to actually *think*, not
just comply. Stated requirements, in their words:

- Read the task, **infer the domain**, then spawn agents *relevant to that task*.
  Example: a "gospel Facebook page" posting task should spawn a **writer** and a
  **reviewer** who is a **theologian**; a database investigation should spawn a
  **database specialist**.
- Spawned agents should **talk to each other while working**, like human
  coworkers discussing a job - not run as four parallel monologues.
- Agents should be able to disagree, review each other, and revise.

### Gap between that vision and the code

Exists already:

- Engine-to-engine Q&A plumbing: `runtime.ask_engine` (`runtime.py:3013`),
  `answer_engine_question` (`:3084`), `reconcile_engine_question` (`:3304`);
  routes `POST /missions/{id}/orchestration/messages` (+ `/answer`, `/reconcile`);
  events `engine.answer.dispatching` / `engine.answer.received`; thread ids
  `task:{task_id}`; `pending_questions` + `reconciled_questions` in state.
- Disagreement vocabulary: `engine.challenge.raised` (`runtime.py:2721`,
  validated `state_machine.py:1259`) - but only projections read it
  (`mission_control_projection.py:213`, `collaboration_summary.py:93`). It never
  blocks completion or forces a revision.
- Capability inference: `workforce/inference.py::detect_content_publishing`
  (keyword heuristic) + deterministic fallback; model inference is opt-in per
  workspace allowlist.

Missing:

- **Role composition.** The *role* concept is absent from the contract:
  `CapabilityRequirement` (`workforce/contracts.py:140-153`) carries capability,
  necessity, rationale, confidence, evidence_refs, task_ids, requested_tools,
  risk_class - and no role / persona / consumes / may_veto field. Inference can
  say "needs capability X" but not "needs a theologian who reviews the writer and
  may veto". (An earlier version of this file wrongly said the role set is
  closed - see "Resolution reached" below.)
- **Dialogue inside a wave.** `worker_loop.run_spawned_wave` uses
  `asyncio.gather` over static `inputs` built in `api.py:3960-3977` (task_id,
  capability, success_criteria, depends_on + a capped `inputs_preview`). The
  adapter contract (`orchestration/contracts.py`) has no ask/question channel, so
  an agent cannot consult a peer mid-wave. No shared blackboard; agents never see
  each other's output.
- **Reviewer with consequence.** No reviewer role, no revision round. WP-04
  forbids an agent reviewer from producing PASS (that is producer
  self-attestation), so a reviewer can only be a *quality gate*, not a verifier.

### Key distinction to preserve

Collaboration improves output quality and is allowed. Collaboration must never
become verification authority. The theologian can veto a draft (producer-side
quality gate); only canonical evidence + an independent signed verifier can mark
a task PASS.

### Resolution reached (2026-12-17)

An earlier note in this file claimed "the spawnable role set is closed". That was
wrong and is corrected here: **roles are composed, capabilities are declared.**

- Role = `verb x domain knowledge x voice`. The verb set (research, write,
  review, critique, analyze, publish) is small, audited and declared in
  manifests. The role set is combinatorial and unbounded.
- So 100 Facebook pages x 5 roles = 500 specialists costs nothing structurally:
  that is 500 context packs over ~6 declared capabilities, not 500 engines or 500
  manifests.
- The Director may compose arbitrary roles per mission. It may not manufacture
  authority: every composed role binds to a declared capability, validated by
  `validate_workforce`. Model-proposed capabilities that do not exist surface as
  `proposed_gaps` (`CapabilityInferenceResult.proposed_requirements`) and are
  never auto-spawned.

The real constraint at scale is **grounding, not agent count**. Composing a role
does not create expertise; a persona on a generic engine confabulates confidently
on narrow niches. Three context layers per page:

| Layer | Status |
| --- | --- |
| Voice/stance (tone, audience, AI profile, content styles) | exists: `models/brand.py:190-211`, `config/content_styles.yaml` |
| Niche knowledge (sources, doctrine, constraints) | missing |
| Performance memory (what worked on THIS page) | missing from agent context; engagement is read in `proposals.py`, but the wave stub only gets brand_name/audience/voice capped at 500 chars |

Platform breadth is the asset: 100 pages = 100 independent feedback loops. Feeding
each page's outcomes back into its own context pack compounds niche expertise with
no new code per niche. Nothing in the repo exploits this today.

### Decisions taken

- Reviewer veto **blocks completion** by default at scale. A stalled mission is
  recoverable; a nonexistent theologian approving heresy on a client page is not.
- Engagement is a **learning label, not publish authority**. Capturing it is
  compatible with WP-04 and is what unblocks compounding.
- Collaboration improves quality; it never becomes verification authority.

### Build order agreed

1. Role plan object: `role`, `persona_ref`, `binds_to_capability`, `consumes`,
   `may_veto`.
2. Per-page context pack: voice (have) + niche knowledge (build) + performance
   history (capture).
3. Blackboard + `consult(peer, question)` in the adapter contract. The runtime
   already has `ask_engine` / `answer_engine_question` / `engine.challenge.raised`;
   they are simply unwired from the wave.
4. Outcome capture per page (engagement as a learning signal).
5. Model inference on by default. Today
   `KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED` plus a workspace allowlist
   means the reasoning composer is off and only the keyword detector runs.

### Implemented (2026-12-17, branch `feat/director-intelligence-substrate`)

Four additive modules, 45 tests, no migrations, no hot-path change:

- `services/director/workforce/role_plan.py` - plan-level composition over the
  existing `RoleManifest` (persona ref, veto, artifact contracts, fail-closed
  `validate_role_plan`).
- `services/director/workforce/capability_gaps.py` - fleet-level aggregation of
  per-mission `CapabilityGap` into a workspace-scoped report.
- `services/entity_resolution.py` - deterministic workspace-partitioned entity
  resolution; ambiguity reported, never merged.
- `services/director/orchestration/attribution.py` - claim attribution with
  injectable entailment; every branch fails closed; `publish_permitted` is
  always False.

CORRECTION recorded during implementation: `RoleManifest`, `synthesis.py` and
`_validate_role` already existed, so role *composition* was partly built before
this work. What was genuinely missing is the plan layer (persona, veto, artifact
flow), fleet-level gap aggregation, entity resolution, and claim attribution.

### Implemented (increment 2, same branch)

Second increment adds the loop substrate that increment 1 lacked:

- `services/director/cognition/learning_signals.py` - graded learning ladder
  (unusable/weak/usable/strong) from cheap deterministic checks. Never
  verification: `verification_status` is always `not_verified`,
  `grants_publish_authority` always False. Unblocks calibration without
  weakening WP-04.
- `services/director/orchestration/blackboard.py` - append-only, versioned,
  mission-scoped artifact log (draft/critique/finding/revision/verdict/source).
  Contract only; nothing publishes to it yet.
- `services/director/orchestration/deadlines.py` - route-aware deadline plan.
  Reports `route_chain_exceeds_budget` instead of silently truncating; the
  2026-12-17 arithmetic (90s+30s vs 75s) is a regression test.
- `docs/DIRECTOR_INTELLIGENCE_GAP.md` - the six-requirement diagnosis and which
  three are now contracts, which three are still open.

### Implemented (increment 3, same branch)

- `services/director/output_eval.py` - deterministic output-quality eval:
  rubric criteria over cheap checks, suite aggregation, and
  `compare_reports` for run-to-run regression detection. Scores the artifact;
  `cognition/evaluation.py` scores the decision trace. Empty submissions fail
  every criterion (negative checks otherwise pass vacuously); missing
  `citation_count` fails `min_citations`.

### Implemented (increment 4, same branch)

- `services/director/orchestration/precedent.py` - brief-similarity precedent
  retrieval (0.6 brief / 0.25 sector / 0.15 capability), trust-labelled
  (trusted_precedent / cautionary / unverified_precedent) and rendered as a
  bounded prompt block that states it is evidence, not instruction or
  authorisation. Distinct from `cognition/memory.py`, which is keyed on
  capability/sector and skips unverified outcomes.

### Implemented (increment 5, same branch)

- `services/director/orchestration/context_assembly.py` - the join.
  `assemble_mission_context` composes role plan validation, deadline planning,
  precedent retrieval and authority state into a pure decision record with
  separate `dispatch_blockers`, `publish_blockers` and `pending_decisions`.
  `publish_permitted` is always False. The 2026-12-17 mission is a regression
  test (75s adapter budget vs 90s+30s chain -> dispatch blocked).

### Implemented (increment 6, same branch)

- `tests/fixtures/director_eval/` + `tests/test_director_eval_gate.py` - the eval
  harness now has a corpus and a CI gate. Four reference cases (faith devotional,
  inventory reconciliation, incident postmortem, product announcement), reference
  submissions, and a recorded `baseline.json`. Any rubric change that moves a
  score, a pass flag or a failed criterion fails CI. Two tests degrade a
  submission on purpose to prove the gate can fail.
- Rubric lesson recorded: `no_placeholders` must be critical. Non-critical, a
  single stub cost 20% and still passed at threshold.

### Implemented (increment 7, same branch)

Two authority questions are now decided and enforced.

- Advisory participation (decided): a role without a backing capability may
  analyse, review, challenge and recommend, but not execute. `capability_ref`
  governs execution; `advisory_only` additionally forbids issuing a blocking
  veto. Missing capability is recorded in `capability_limitations`, never
  treated as permission.
- Publication veto (decided): an unresolved veto blocks publishing only. It
  never blocks dispatch, never crosses missions (`veto_mission_mismatch`,
  `veto_workspace_mismatch`), and only a resolved veto clears it.
- `services/director/orchestration/dispatch_gate.py` enforces this at the
  dispatch boundary in `worker_loop`, before any durable claim, and records
  advisory agents and capability limitations in the wave summary.

### Implemented (increment 8, same branch)

- `services/director/workforce/diagnostics.py` - a derived `diagnostics` block on
  every `design` and `preview` response: blocked flag, blocking reason codes,
  role/gap counts, inference provider/model/used, and a cause plus next action
  per reason code. It cannot add roles, clear gaps or change `validation.allowed`.
- Root cause it makes visible: a task only gets `capability` on `task.assigned`,
  which happens after design, so a fresh mission designs empty without bounded
  model inference. The flag is the difference between adaptive and empty.

Test counts: 45 + 37 + 18 + 16 + 14 + 5 + 17 + 18 + 10 = 180 for the new
modules; 1485 director tests pass in total.

Still open, in dependency order: scored eval set, memory retrieval into prompts,
single decision path, blackboard wiring into the worker runtime.

### Open items

- Whether role composition may propose a role whose capability does not exist and
  run it advisory-only (draft, clearly marked "no engine backs this"), or must
  fail closed at composition with a gap report. Recommendation in the plan:
  allow advisory-only, never in a wave that can publish.
- **Full plan written:** `docs/DIRECTOR_ROLE_COMPOSITION.md` (diagnosis mapped to
  phases, RoleSpec contract, persona packs, per-page context pack, blackboard +
  in-wave dialogue, per-page learning loop, eval harness, invariants, risks,
  open decisions). Not implemented, not committed.

## Branch / PR state (2026-12-17)

- `fix/director-uncertain-wave-reconciliation-handoff` -> PR #818 against
  `staging`, 4 files, all 17 CI checks green, NOT merged.
- This AGENTS.md is untracked and uncommitted; it is NOT part of PR #818.
- Running pytest in this repo mutates tracked `*.pyc` files; restore with
  `git checkout -- '*.pyc'` before committing.

## Phase 2: bounded adaptive swarm colony (2026-12-20)

Branch `feat/director-bounded-swarm-colony` (from `staging`). Contract:
`docs/DIRECTOR_BOUNDED_SWARM_COLONY.md`.

- `migrations/234_director_bounded_swarm_colony.sql` - additive durable
  blackboard (`director_colony_blackboard`), signals
  (`director_colony_signals`) and atomic expiring claims
  (`director_colony_claims`), with service-role-only RPCs and mission/workspace
  scope checks. No existing object altered. Rollback statements in the file.
- `services/director/orchestration/colony.py` - allocation (dependency blockers,
  capability/engine matching, duplicate work, concurrency cap), claim lifecycle,
  bounded peer context, result publication, cancellation-safe release.
- `MissionRuntimeStore` gained colony read/publish/claim/release/expiry methods.
- The live `POST /missions/{id}/orchestration/worker-wave` route now calls
  `run_coordinated_wave`, which still delegates execution to `run_spawned_wave`.
  Replay returns the persisted receipt; a reused key with a different agent set
  is rejected.
- New read/resolve routes are gated by
  `KDO_DIRECTOR_COLONY_OBSERVABILITY_ENABLED`.
- Deliberately did not touch `worker_loop.py` / `dispatch_gate.py` (PR #856) or
  the `api.py` regions used by #853/#855/#857.
- Verified locally: 28 colony unit tests, 3 colony API tests, 7 real PostgreSQL
  migration/concurrency tests (PostgreSQL 17), 146 focused director tests, and a
  broad director subset (1945 passed) with no new failures versus `staging`.
- Open: revision path per task, full artifact bodies (currently bounded summary
  plus `content_ref`), automatic blocker resolution (operator-only today).

## Bounded swarm colony Phase 2 (2026-12-20, branch `feat/director-bounded-swarm-colony`, PR #862)

- Durable colony substrate: migration 234 (`director_colony_blackboard`,
  `director_colony_signals`, `director_colony_claims` + atomic RPCs),
  `orchestration/colony.py` (`run_coordinated_wave`), and store wrappers.
- The live `POST /missions/{id}/orchestration/worker-wave` route now calls
  `_require_worker_wave_dispatch_context` after task-derived objectives/inputs
  and before any colony claim. It requires Phase 4 PR #859's
  `MissionOrchestrationRuntime.mission_context` and fails closed:
  503 `worker_wave_context_unavailable:*` for missing builder/exception/None,
  409 `worker_wave_context_blocked:<codes>` for blockers.
- Do not merge #862 before #859. Both edit the same `run_mission_worker_wave`
  block; resolve by keeping the guard call and `run_coordinated_wave`, dropping
  #859's inline `wave_context` block.
- Tests: `tests/test_director_colony.py` (31), `tests/test_director_colony_api.py` (3),
  `tests/test_director_colony_dispatch_integration.py` (6),
  `tests/test_director_colony_claims_postgres.py` (8, opt-in),
  `tests/director/test_worker_wave_task_binding_contract.py` (13 incl. 2 guard contracts).
- CI: colony tests added to `director-swarm-focused-tests.yml` (`swarm-focused` and
  `worker-wave-postgres-concurrency`).

## Abandoned pre-side-effect STALE recovery (2026-12-22, branch `fix/abandoned-pre-side-effect-stale-recovery`)

Live symptom: 9 scheduled `content_publish` jobs sat `STALE`/`STALE_JOB` with a
`post_publish` checkpoint `status=in_progress`, `current_step_state=running`,
`next_step=select_topic`, `last_completed_step=NULL`, `attempt_count=0`, and no
publish_outbox / action_outbox / external_execution_ledger row. STALE=9 crossed
`HEALTH_DEGRADED_STALE=5`, so `JobStatsService` (and `job_service`) stayed
degraded.

Why nothing recovered them:
- `sweep_failed_automation_jobs` scans only `FAILED` rows.
- `sweep_expired_unstarted_scheduled_jobs` scans only `CREATED`/`QUEUED` rows
  that never created a checkpoint.
- `sweep_unrestorable_held_publish_jobs` matches only a checkpoint held
  immediately before the publish step (`current_step_state='pending'`).
- `recover_safe_pre_publish_stale_job` requires `attempt_count=1` +
  `last_error_code='WORKFLOW_FAILED'` (these rows are attempt 0 / STALE_JOB).
- Pure STALE backlog never dispatches the Director recovery lane: that path
  needs `oldest_active_minutes>=360`, and STALE is excluded from "active".
- The scheduler cannot resume a `scheduled` `content_publish` slot: its queued
  drain archives `QUEUED` scheduled rows (zero replay), and the Director route
  only accepts fresh slots, not checkpoint resume.

Fix (additive, no schema change, no requeue, no publish):
- `migrations/20261222090000_sweep_abandoned_pre_side_effect_stale_jobs.sql`:
  `sweep_abandoned_pre_side_effect_stale_jobs(p_batch_size, p_after_updated_at,
  p_after_id)`. Eligibility is deliberately narrow: `STALE` + `STALE_JOB` +
  `scheduled` + `content_publish` + `attempt_count=0` + no post id + no publish
  evidence in `result`; exactly one checkpoint matching job_id + PK + workspace +
  brand + idempotency_key; `in_progress`/`running`; empty `external_action_state`
  (proves no external step started, because `before_step` writes `starting` in
  the same CAS); `next_step <> 'publish'`; no publish in `completed_steps` /
  `step_outputs`; cursor is a contiguous restorable prefix; all three evidence
  surfaces queryable AND empty. Disposition: snapshot job+checkpoint into
  `automation_job_recovery_archive` (keeps the idempotency key so the slot can
  never be recreated), bump `workflow_checkpoints.version` and set
  `status='held'` (fences a partitioned-but-alive worker), then delete the live
  STALE row. Missing evidence surface -> fail closed.
- `services/failed_job_sweep.py::drain_abandoned_pre_side_effect_stale_jobs`
  paginates the RPC; `failed_job_sweep_scheduler.run_failed_job_sweep_drain`
  runs it every cycle with its own forward-only cursor.
- Tests: `tests/test_abandoned_pre_side_effect_stale_recovery_migration.py` (9
  static contracts), `tests/test_abandoned_pre_side_effect_stale_postgres.py`
  (30 real-PostgreSQL tests, opt-in via
  `KDO_ABANDONED_STALE_TEST_POSTGRES_DSN`, DB name must contain `test`), plus 3
  unit tests in `tests/test_failed_job_sweep.py`.

DELEGATED reconciliation defect (investigated here, implemented in #899): the
scheduler hands `automation_job_id = automation_jobs.id` (PK) to the Director,
which forwards it to the outbox. `core/publish_outbox.process_item` resolved the
job with `JobService.find_by_id()`, which filters on the `job_id` column, so a PK
never matched; and `mark_published` refused `DELEGATED -> PUBLISHED`. Result: all
18 DELEGATED rows were stranded even when the publish succeeded (8 have
published outbox rows with provider post IDs). Do not "fix" by mutating rows; the
change must resolve by both `id` and `job_id` and add an explicit
`DELEGATED -> PUBLISHED` reconciliation, separately reviewed.

## Recovery sweep not executing despite applied migration (2026-12-22)

Symptom: migration `sweep_abandoned_pre_side_effect_stale_jobs` applied
(recorded `20261222105754`) but the 9 STALE/STALE_JOB `content_publish` rows
were not archived, and Render logs showed no
`autonomous_job_lifecycle_recovery_completed` /
`autonomous_abandoned_pre_side_effect_stale_recovery_failed`.

Root cause is deployment, not code. The only Render web service
(`srv-dc1vqrafngtc738qfh40`, free plan) is **suspended for billing**
(`suspenders: ["billing"]`, `service_suspended` event 2026-12-12T12:20:41Z,
`/health/live` returns 503, zero logs for 7 days). Its newest deploy is
`e76316677...` (2026-12-12, PR #702), NOT merge commit `c4f2b96`. That
deployed artifact has only the legacy FAILED-only sweep
(`run_failed_job_sweep_once` / `sweep_failed_automation_jobs`); the whole
`run_failed_job_sweep_drain` + abandoned-STALE lane postdates it. So the SQL
migration is ahead of the running code and nothing ever calls the RPC. The 3
`WORKFLOW_FAILED` FAILED rows are protected by policy and must stay.

Current `staging` code is correct: `main.lifespan` calls
`start_failed_job_sweep_scheduler()` (main.py ~1443) and the periodic loop
runs `run_failed_job_sweep_drain()` immediately. Regression guard:
`tests/test_failed_job_sweep_startup_wiring.py` (wired into
`dlq-recovery-regression.yml`). Remediation is operational: resume/upgrade the
Render service so it deploys `c4f2b96`, or run the drain on an always-on
process. Do not invoke the RPC or mutate job rows by hand.

## DELEGATED job reconciliation defect (2026-12-22, branch `fix/delegated-job-publish-reconciliation`)

Confirmed defect found while tracing PR #898: a scheduled slot handed to
Director could publish successfully and still never close.

- Identity split: the scheduler's durable handoff records
  `automation_job_id = automation_jobs.id` (the primary key, required by
  `evaluate_source_job_delegation` and `get_source_automation_job`), while
  workflow publishers (`workflows/post_workflow.py`) record
  `automation_jobs.job_id`. `JobService.find_by_id()` filters the `job_id`
  column, so the outbox could never resolve the Director handoff and the job
  stayed DELEGATED after a real publish.
- `mark_published()` had no DELEGATED branch at all, so even a resolved
  DELEGATED job raised instead of reconciling.
- Fix: `JobService.resolve_job_identity()` resolves either identity, scoped to
  one workspace (and optionally brand); two rows answering to one identifier
  report `ambiguous_identity` and nothing is touched.
  `mark_published(..., outbox_receipt=...)` closes DELEGATED -> PUBLISHED only
  after `validate_publish_receipt` binds workspace/brand/idempotency/job
  identity and `_attest_durable_publish_receipt` re-reads the durable
  `publish_outbox` row (published + non-null post id). Nothing in that path
  publishes; it only records an external fact.
- `process_item` now leaves a DELEGATED job in DELEGATED while its publish runs
  (there is no DELEGATED -> PUBLISHING edge) and leaves it DELEGATED on failure
  paths too. Publish rejection for a delegated slot is deliberately an operator
  reconciliation, not an automatic terminal state.
- Also hardened `recover_safe_pre_publish_stale_job`: the outbox evidence guard
  now checks both job identities, not only `job_id`.
- No migration, no prod writes, no backfill. Existing orphaned DELEGATED rows
  are not repaired automatically; the Director projection already reports them
  as `mission_tasks_completed_job_still_delegated`.
- Tests: `tests/test_delegated_job_publish_reconciliation.py` (48) plus a PK
  case in `tests/test_job_service_safe_stale_recovery.py`.
- Ordering guarantee (verified + regression-tested): publish -> receipt ->
  `complete_publish_outbox` (lease-checked RPC) -> `_finalize_scheduled_post` ->
  `_save` -> reconcile. The reconciler re-reads the row, so it can only close
  the job after this worker durably owned `published`. A lost lease returns
  before any job write and without `_save`, so a worker that lost the lease
  cannot upsert its way to `published`.
- Crash window: durable `published` outbox row + job still DELEGATED is
  recoverable by re-running reconciliation from the durable row; nothing
  republishes (the row is no longer claimable). No automatic sweep exists yet.
- Not tightened on purpose: `published_at` is not required on the durable row.
  Legacy stranded rows may predate that column being populated, and this path
  exists to close them.
- Known related gap (not fixed, needs a migration): the SQL sweep/recovery RPCs
  in `20261215170000_autonomous_job_lifecycle_health_recovery.sql` compare
  `publish_outbox.automation_job_id = automation_jobs.job_id`, so they also miss
  PK-bound handoff rows. DELEGATED rows are excluded from those sweeps today.

## Dynamic skill ecosystem phase 2: live worker-wave integration (2026-12-22)

Branch `feat/director-dynamic-skill-ecosystem` (PR #900, base `staging` @
`ebd577c`). Additive; adds migration `242_director_skill_ecosystem.sql`
(**not applied to production**); no Render/credential/schedule changes.

- `services/director/skills/wave_integration.py` joins `SkillPlan` to the live
  wave. It resolves each persisted agent's `task_id`/`engine_id`/`capability`
  to an ACTIVE, trusted, version-compatible, **native** skill in the live
  `AdapterRegistry`; it refuses to invent agents, in-process steps or governed
  handoff steps. Unsupported capabilities raise `SkillWaveHold` with the
  planner's `SkillGap` records.
- `run_coordinated_wave` plans before any colony claim. `run_spawned_wave`
  executes the plan's dependency groups in order inside the existing wave
  budget, records `skill_step_id`/`skill_id`/`skill_version` on results, and
  adds the plan to the durable wave summary. A failed prerequisite skips its
  dependants (`skill_dependency_not_completed:*`); an exhausted budget records
  `wave_deadline_exhausted`, never a truncated adapter timeout.
- Rollout flag `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` (default off).
  Missing service or adapter registry falls back to the existing worker path.
  A gap returns `status: skill_gap_hold`, `accepted: false`,
  `requires_operator_attention: true`, no claim and no adapter call.
- `SkillPlanRequest.expand_skill_dependencies` (default True) lets a live
  per-task wave avoid re-expanding `requires_skills` into unspawned steps.
- Publishing is untouched: scheduled dispatch still calls the governed
  workload handoff with `publish_handoff=True`; no per-post approval added.
  A `publish.handoff` skill is refused before dispatch.
- Tests: `tests/test_director_skill_wave_integration.py` (17),
  `tests/test_director_skill_wave_api.py` (2),
  `tests/test_director_skill_wave_publish_regression.py` (1). CI workflow
  `director-skill-ecosystem-tests.yml` now runs them and watches
  `worker_loop.py` / `colony.py`.
- Remaining gap: the plan is per-wave; there is no durable replay of a plan
  against a changed catalogue, and no automatic retry of a gap hold.

### Merge-conflict resolution + security audit (2026-12-22)

- `origin/staging` merged into the branch (`b9afa916`). The only conflict was
  this file, both sides appending at the end. Resolution keeps the newer staging
  sections (abandoned pre-side-effect STALE recovery, recovery-sweep deployment
  note) verbatim and in place, then the PR section. Nothing from staging was
  removed.
- Migration 242 was hardened to match the 234/240 pattern: RLS enabled on all
  five tables and `ALL` revoked from `PUBLIC`, `anon`, `authenticated` **and**
  `service_role`. Before this, Supabase default privileges left `service_role`
  with full DML, so a backend bug could write a version/plan with no audit event
  and flip `lifecycle` outside the transition RPC. Verified against a real
  PostgreSQL 17 with Supabase-style `ALTER DEFAULT PRIVILEGES` installed.
- `record_director_skill_version` now rejects a payload with no `workspace_id`
  key and a non-`builtin` version with an empty workspace, so a tenant skill can
  never become a global row visible to every workspace.
- `SkillExecutor._execute_step` re-checks `ACTIVE` + trusted + `executable` at
  execution time, so a skill disabled after planning is not invoked.
- `SkillService.available_engines` fails closed on an unreadable
  `AdapterRegistry.describe()` (in-process engines only -> gap) instead of
  returning `None` (no engine constraint).
- Tests: 97 skill tests pass (incl. the real-PostgreSQL migration test on PG 17)
  plus the 5 related Director regression modules.
- Residual risks are listed in `docs/DIRECTOR_DYNAMIC_SKILL_ECOSYSTEM.md`
  section 10.1.

### Execution-time enforcement + migration 242 integrity (2026-12-22)

Follow-up on PR #900 after auditing the Phase 2 claim. The plan previously only
changed dependency grouping; `run_spawned_wave` still called
`runtime.execute_agent` directly, so `SkillExecutor`'s typed validation,
journal and lineage were not on the live path.

- `services/director/skills/runtime_binding.py` adds
  `WaveSkillExecutionGuard`, called from inside `execute_agent` after
  workspace authorization, execution authority, task binding and the durable
  agent claim, and before `AdapterRegistry.invoke`. It re-reads the live
  ACTIVE/trusted manifest, validates typed inputs/outputs, journals the step by
  durable attempt key, and appends `skill-step` + `skill-manifest:<fingerprint>`
  evidence. Replays return the recorded contribution without a second invoke.
- `worker_loop` passes the guard into every claimed-agent execution and fails
  closed with `worker_wave_skill_guard_required` if a plan has none. Invalid
  typed output marks the step failed with `skill_output_schema_invalid` and is
  never retried.
- Migration 242 now adds `NOT VALID` FKs for execution->plan and
  outcome->execution and rejects invented plan/execution ids, plan/mission
  mismatches, cross-plan outcome bindings and authority claims on advisory
  outcomes. Reused outcome ids with a different lineage raise
  `skill_outcome_immutable_conflict`.
- Tests: 9 execution tests (adapter invoked exactly once, same-process and
  fresh-runtime durable replay do not invoke again), 2 PostgreSQL 17.12
  migration tests, 106 skill tests and 280 focused Director tests pass.
- `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` remains off; migration 242 is
  not applied to production.

## Dynamic Skill Ecosystem: three verified blockers closed (2026-12-22)

Branch `fix/director-skill-ecosystem-blockers` (base `staging` @ `bd87f37`,
which already contains PR #900 and migration 242). Additive; no migration, no
Render/env change, `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED` stays OFF.

1. **Truthful persistence observability** (`dc2b85d`).
   `services/director/skills/persistence.py` adds `MonitoredSkillStore`, which
   records each write outcome without changing read/write semantics.
   `SkillService` now separates attachment (`durable`) from verified durability
   (`durable_verified`) and exposes a `persistence` block (status, counters,
   sanitized failure reason, reason codes). The exception message is never
   leaked; `?probe_persistence=true` proves reachability without marking the
   store verified.
2. **Real native engine bindings** (`cdd7a7c`).
   `services/director/skills/library.py` adds `NATIVE_ENGINE_TRACE` mapping all
   five default-registry engines plus the optional System Testing engine to the
   real adapter class, capability, scope and wave-executability. Binds
   `kdo.skill.condition.brand_health` to `condition_engine` /
   `calculate_brand_health` (read-only, workspace observations only). Registers
   `meta_engine` (platform scope) and `kdo_system_testing` (optional
   internal_write) as DISABLED with explicit reasons. No fabricated capability.
3. **Bounded skill-wave budget** (`771fdfd`).
   The KB-only retrieve -> draft chain declares 45s + 120s = 165s, above the
   legacy 120s `MAX_RUN_SECONDS`. `MAX_SKILL_WAVE_SECONDS = 300` is the ceiling
   for skill-bound waves. `build_wave_skill_plan` composes against the ceiling
   and derives `effective_budget_seconds` (`budget_source` = `requested` or
   `plan_critical_path` = critical + 5s margin), or holds explicitly when the
   chain cannot fit. `run_spawned_wave` uses that as a floor; the legacy no-plan
   path stays at 120s. `_run_skill_groups` skips (`wave_deadline_exhausted`)
   rather than truncates a step when the remaining budget is below its declared
   floor. Colony sizes the claim lease to the effective budget. Receipts record
   `wave_budget_seconds` / `wave_budget_ceiling_seconds`.

Tests: `tests/test_director_skill_native_bindings.py` (9),
`tests/test_director_skill_wave_budget.py` (3), updated
`tests/test_director_skill_wave_integration.py`. Both new files added to
`.github/workflows/director-skill-ecosystem-tests.yml`. The skill suite is
129 passed locally (Python 3.13); the PostgreSQL migration test is opt-in via
`DIRECTOR_SKILL_TEST_DSN` and `psycopg`.

Activation note: a PR is not production proof. Before enabling the wave flag,
the effective budget (~170s for KB->draft) must be observed against the real
adapter latency and the Render request/timeout budget; the persistence block
must show `status: verified`; and `test_director_skill_wave_execution.py` plus
the colony dispatch integration must be green in CI.

## Verifier process topology (2026-12-20, branch `feat/verifier-in-process`)

The verifier no longer runs as a second Python/Uvicorn process in the main KDO
Render service. It is composed into `main:app` in the same interpreter.

- `services/verification/service.py::configure_verification_app` registers the
  verifier router + `kdo_verification_*` state on any FastAPI app;
  `create_verification_app` is the standalone wrapper.
- `services/verification/runtime.py::build_verification_components` builds the
  adapters once (no connections) for either deployment; `VerificationRuntimeComponents.close()`
  releases the single DPoP replay client.
- The reviewer does not construct an `LLMGateway`. `CanonicalLLMGateway` lazily
  resolves `ai.gateway.get_llm_gateway()` on first review/probe, so the verifier
  reuses the process gateway and orchestrator. There is no second provider
  client set. The shared gateway also shares its circuit breaker and token
  budget with platform traffic; an open circuit makes review unavailable and
  verification fails closed. Deployments needing independent verifier capacity
  should use the standalone process.
- `services/verification/integration.py::install_in_process_verification` is the
  only wiring point used by `main.py`. Missing/invalid config -> routes return
  503 and readiness says `not_configured`. `in_process_verification_client`
  gives internal callers an ASGI transport that still enforces auth/DPoP/scope.
  `close_in_process_verification` is idempotent.
- `main.py` composes the verifier during `lifespan`, after `boot_infrastructure`
  has booted the canonical gateway/orchestrator and before yielding to serve
  traffic. It no longer uses `services/verification/proxy.py`. Health uses
  `InProcessVerificationReadinessProbe` (sync probes run via `asyncio.to_thread`).
  `services.verification.integration` is import-light: it does not load the
  verifier runtime or `ai.gateway` at module import.
- `services/kdo_process_launcher.py` passes `KDO_VERIFICATION_*` through from
  the service environment to the **web** process only (the worker still gets
  none); it no longer reads `/etc/secrets/kdo-verification.json`. If the
  deployment overrides `LLM_ALLOWED_CALLERS`, the launcher appends
  `verification_reviewer` for the web process while preserving existing entries
  (`*`/`all` untouched), matching the former standalone verifier caller policy.
- `Procfile` no longer has a `verifier:` entry. Standalone verifier code remains
  for rollback / process-isolated deployments.
- Security note: the web process now holds the verifier signing key (inherent to
  same-process). Verification semantics are unchanged; see
  `docs/VERIFIER_IN_PROCESS_TOPOLOGY.md`.

Known baseline failure (pre-existing, unrelated): `tests/test_kdo_in_container_verifier_isolation.py::test_verifier_diagnostics_report_safe_validation_categories[error1-json_invalid]` expects `json_invalid` but `_safe_validation_reason` returns `json_invalid line=... column=... position=...`.

## Gap automation run (2026-12-24): P1-6 act on calibration

Pre-flight: P1-5 dispatch SLOs is already delivered by open PRs #915
(`auto/gap-1-20261224`) and #914 (`auto/gap-1-20261223`), so it was not
reimplemented. #916 records/exposes a graded calibration series but does not
make candidate ranking consult it, so P1-6 was still open.

Branch `auto/gap-2-20261224` (base `staging` @ `1df2198`). Additive; no
migration, no deploy/env/flag change.

- `services/director/cognition/advisory_calibration.py` -
  `AdvisoryCalibrationSeries`, a separate `ScopedConfidenceCalibrator` fed by
  graded `LearningLabel`s from `learning_signals`. Never writes verified
  calibration; `grants_publish_authority` always False, `verification_status`
  always `not_verified`; idempotent per `(mission, task)`; reports
  `applied=True` only after a scope clears 8 graded samples.
- `cognition/engine.py` - the engine owns an advisory series. `_candidate_for_task`
  annotates each `DecisionCandidate` with `advisory_calibrated_confidence`,
  `advisory_calibration_state`, `advisory_calibration_applied`. `_rank_sort_key`
  uses advisory confidence as a tie-break only, so default order is unchanged
  when no graded data exists. New `record_advisory_label`,
  `record_task_advisory_label` (workspace scoped) and `record_graded_signals`
  (joins `grade_learning_signal`). Cycle/summary expose `advisory_calibration`.
- `cognition/trace.py` - new candidate fields round-trip through
  `to_dict`/`from_dict`.
- Tests: `tests/test_director_advisory_calibration.py` (7). Added to
  `.github/workflows/director-swarm-focused-tests.yml`.

Verified: 2020 `tests/test_director_*.py` pass (17 skipped); `tests/director/`
182 pass, 12 skipped, 1 pre-existing unrelated failure
(`test_workspace_scoped_hydration_contract.py`, fails on the stashed baseline
too).

Still open for P1-6: no production producer calls `record_task_advisory_label`
yet - the worker wave does not grade contributions. Ranking now consults the
series once it is fed.

## Local development / simulation stack (2026-12-23, branch feat/local-development-stack)

Opt-in, local-only stack under `deploy/local/`. Nothing in the default app path
uses it. It never touches remote DB/Supabase/social targets by construction.

Booted inside the OpenHands sandbox (real evidence, not claims):
- `postgres:17-alpine` + `postgrest/postgrest:v12.2.3` + nginx `/rest/v1` shim.
  The Supabase python client requests `{SUPABASE_URL}/rest/v1/*`, so the shim
  rewrites that to PostgREST's root and strips `Authorization`/`apikey` so
  PostgREST runs as `service_role` (BYPASSRLS, full grants) on the disposable DB.
- FastAPI `main:app` boots in `development`, `/health/live` = 200, app container
  healthy. `/health/ready` stays 503: readiness needs external gateways and the
  core tables only the full migration chain creates.
- `scripts/local_stack.py rest-smoke` round-trips a row app->shim->PostgREST->db.
- 54 real-PostgreSQL Director tests pass against the local DB:
  adaptive admission->assessment chain, colony claims/concurrency, publish
  handoff migrations, skill migration.
- `scripts/local_mission_simulation.py` runs scheduler admission (scheduled +
  manual, authority false) and the real `_connector_execute` boundary with the
  non-delivering sink (`succeeded`, `local-sink-*`, 0 network calls).

Hard finding: the migration chain is NOT contiguous from zero.
`local_stack.py bootstrap-db --profile full` reproducibly stops at
`migrations/022_condition_engine_persistence_contract.sql` after 25 files with
`column "decision" does not exist` (022 assumes a later/out-of-band
`autonomous_decisions(decision jsonb)`). Do not "fix" by rewriting migration
history. The stack applies the compatibility bootstrap only; schema-backed
Director behaviour is validated by the repo's targeted postgres tests, which
each apply their own migration subset to a fresh DB.

Key files:
- `deploy/local/docker-compose.local.yml`, `deploy/local/nginx/rest-v1.shim.conf`,
  `deploy/local/bootstrap_supabase_compat.sql`, `deploy/local/README.md`.
- `services/local_environment_guard.py` (fails closed; loopback/compose hosts and
  disposable DB names only; rejects real Supabase URLs and live social/model
  creds) and `services/local_publish_sink.py` (in-memory only, synthetic ids).
- `scripts/local_stack.py`, `scripts/local_mission_simulation.py`.
- Tests: `tests/test_local_stack_isolation.py`,
  `tests/test_local_publish_sink.py`, `tests/test_local_stack_simulation.py`.

Ops notes: PostgREST's image is distroless (no shell) so it cannot run a Docker
healthcheck; reachability is proven via `rest-shim`. Add
`NOTIFY pgrst, 'reload schema'` after DDL or PostgREST won't see new tables.
`deploy/local/.env.local` is gitignored; `.env.local.example` is the template.

## Dispatch SLOs and alerting (2026-12-24, gap P1-5)

Branch `auto/gap-1-20261224` (rebased onto `staging` @ `4866b92`). Additive;
no migration, no env/flag change in any environment, no dispatch/retry change.

Problem: health reporting is capability/sector shaped, so a stalled or blocked
mission raised no alarm. Added a bounded, read-only dispatch SLO read path.

- `services/director/orchestration/dispatch_slo.py`: pure
  `build_dispatch_slo_report` over already-read mission and wave rows. Reports
  mission age (oldest active, stalled/stuck counts), blocked mission count +
  ids, wave duration (slow/stuck counts, max), and `outcome_unknown` count +
  wave ids. Emits one `status` (`healthy`/`degraded`/`blocked`) plus `degraded`
  and `blocked` booleans, `reason_codes`, and the exact `thresholds` used, so
  an operator can alert on it. It never reads stores and always reports
  `read_only=True`, `automatic_retry_permitted=False`,
  `execution_authority_granted=False`, `publish_authority_granted=False`.
- `needs_reconciliation` missions are counted as blocked; `needs_reconciliation`
  waves (and waves with an `outcome_unknown` result/agent) count as
  `outcome_unknown`. These are never relabelled success.
- `MissionRuntimeStore.list_workspace_worker_waves`: bounded (1..200) workspace
  wave metadata read (no payloads/agent bodies) with an honest `has_more`.
- `GET /dispatch/slo` (`services/director/api.py`): workspace-scoped, gated by
  `KDO_DIRECTOR_DISPATCH_SLO_ENABLED` (default off), bounded `mission_limit`
  (1..100) and `wave_limit` (1..200); never dispatches or retries.

Tests: `tests/test_director_dispatch_slo.py` (17) and
`tests/test_director_dispatch_slo_api.py` (7); both added to the `swarm-focused`
job of `director-swarm-focused-tests.yml`. 157 focused Director tests pass
locally with no new failures.

- 2026-12-24 (gap-1 re-run): P1-5 was already delivered by this branch / PR #915 (open, 29 CI checks green). The re-run verified `tests/test_director_dispatch_slo*.py` (24 passed) plus 101 related Director tests and added no code change, only this status note. Open review question for the next run: the route is gated by `KDO_DIRECTOR_DISPATCH_SLO_ENABLED` (default off), so no alert fires until an operator enables it.

- 2026-12-26 (gap run): no gap open, no code change. P1-5 is merged (#915) and P1-6 is merged (#917), both green on `staging` @ `3d2d781` (31 passed: `test_director_dispatch_slo.py`, `test_director_dispatch_slo_api.py`, `test_director_advisory_calibration.py`); P1-7 is DELIVERED-AWAITING-REVIEW via open PR #933 (`auto/gap-3-20261225`, adds `orchestration/stall_alarm.py` + runtime wiring + 2 test files); P1-3 stays BLOCKED (needs a staging PostgreSQL instance and live dispatch/requeue changes).

## OpenHands Cloud provider adapter (2026-12-25, branch `feat/engineering-openhands-cloud-provider`)

First production-safe integration milestone for the engineering vertical.
Additive only: no migration, no route, no `main.py` wiring, no deploy/env change,
no change to Director authority, Action Kernel, DecisionGate, publishing, or
mission admission.

- `services/kdo_engineering_openhands_cloud.py` - async control-plane adapter:
  `OpenHandsCloudClient` (bounded timeouts, no redirects, bounded response size,
  redacted errors), `OpenHandsCloudTaskProvider` (`plan_dispatch`,
  `create_task_conversation`, `get_task_conversation`, `readiness`),
  `trusted_scope_from_task` (tenant/workspace + approved plan digest + verified
  GitHub binding + immutable base revision), `OpenHandsConversationLinkStore`
  seam, `NullConversationLinkStore` (fail closed), and
  `build_openhands_cloud_provider_from_environment` (None unless the flag is on).
- Flag `KDO_OPENHANDS_CLOUD_ENABLED` default **off**. Key read only from
  `OPENHANDS_CLOUD_API_KEY`; never logged, persisted, or returned.
- Verified contract: Cloud API guide + OpenAPI at docs.openhands.dev.
  `POST/GET /api/v1/app-conversations`, `GET .../search`, `GET .../start-tasks`.
  Open discrepancy recorded in `docs/engineering_vertical/KDO_OPENHANDS_CLOUD_PROVIDER.md`
  section 3: the guide uses `Authorization: Bearer`, while the published OpenAPI
  `securitySchemes` names an `X-Access-Token` header. The adapter implements the
  Bearer flow only; a wrong choice surfaces as a 401 on the readiness probe.
- No provider idempotency key exists, so `POST` is never retried; KDO enforces
  idempotency through the link store (existing link for the same plan digest and
  base revision is returned without a second POST; a different digest raises
  `openhands_conversation_link_stale`).
- Persistence gap (deliberate): no durable conversation-association surface
  exists. `metadata` is only writable via `bind_repository`, and `evidence`
  carries authority-relevant facts, so the module defines the store protocol and
  fails closed instead of shipping an in-memory pseudo-store.
- Readiness is a non-mutating `GET .../search?limit=1` and is NOT wired into
  `/health/ready` (would add an external dependency for a disabled integration).
- Tests: `tests/engineering_vertical/test_openhands_cloud_provider.py` (70,
  mocked HTTP), added to `engineering-vertical-tests.yml`. Full
  `tests/engineering_vertical/` run: 644 passed, 23 skipped, 9 failures that are
  identical on a clean `origin/staging` worktree (agent_team, daytona_provider_host,
  trusted_worker_host).

## Gap run status (2026-12-27)

- 2026-12-27 (gap run): no gap open, no code change. P1-5 (merged, #915) and
  P1-6 (merged, #917) re-verified green on `staging` @ `ee5c808` - 31 passed
  across `test_director_dispatch_slo.py`, `test_director_dispatch_slo_api.py`
  and `test_director_advisory_calibration.py` (needs `pytest pydantic fastapi
  httpx pytest-asyncio pyyaml cryptography`; that is sufficient for these three
  files). P1-7 is DELIVERED-AWAITING-REVIEW via open PR #933
  (`auto/gap-3-20261225`: `orchestration/stall_alarm.py`, `core.py` sweep under
  `KDO_DIRECTOR_STALL_ALARM_ENABLED`, `alarms[]`/`alarm_summary` on
  `GET /dispatch/slo`); it reports `CONFLICTING`/`DIRTY` against `staging` and
  needs its own author to rebase - it was not duplicated, updated or
  force-pushed. P1-3 stays BLOCKED (needs a staging PostgreSQL instance plus
  live dispatch/requeue changes). Queue exhausted: the only actionable item is
  rebasing #933.
- This section is appended at the end of the file on purpose: docs-only status PR
  #946 (`auto/gap-0-20261226`) is still open and unmerged and inserts its note
  mid-file, so keeping this note at EOF lets both merge without a conflict.

## Stigmergic coordination core (2027-01-01, branch `staging`, uncommitted)

Direction taken from the operator: agents should self-organize on traces their
peers leave, instead of the Director allocating work. Implemented as a pure
coordination core, NOT wired into the live wave path.

- `services/director/orchestration/stigmergy.py` - trace grammar
  (`source -> draft -> critique -> revision -> verdict`, terminal), exponential
  decay, consumption, per-`(task, verb)` reinforcement, self-selection, and a
  governor. 32 tests in `tests/test_director_stigmergy.py`. No migration.
- `docs/DIRECTOR_STIGMERGIC_COORDINATION.md` - the contract, including the
  scoping decision below.

Decisions worth not re-litigating:

- **"Not dependent on the Director" is scoped to coordination, never authority.**
  The Director stops *allocating* and becomes the *environment* (budget,
  deadline, agent cap, capability registry, audit). Verification and publishing
  are untouched; a self-organizing layer that also owned authority would be
  producer self-attestation at colony scale, i.e. exactly what WP-04 forbids.
- **Termination is structural, not a counter.** `verdict` is terminal and no kind
  recruits an earlier kind, so a thread cannot loop; `max_chain_length` is only
  defence in depth for a future cyclic grammar. Do not "fix" a perceived missing
  round limit - the acyclic grammar is the guarantee.
- **Recruited verbs are artifact kinds.** An earlier draft recruited `analyze`,
  which no artifact kind can record. Never let the grammar ask for work whose
  result cannot be written back.
- **`outcome_unknown` work is quarantined out of the frontier**, never re-offered.
  Stigmergic decay naturally re-offers abandoned work; that must not apply to
  uncertain waves. `automatic_retry_permitted` is always False.
- **Distinct-author rule** for `critique`/`verdict`: the writer cannot be the
  theologian who reviews the writer.
- Unbound verbs surface as `RecruitmentRequest` (a gap report), never a spawn.

Still missing before it can replace `plan_colony_allocation`: in-wave dialogue
(`ask_engine` exists, unwired), a durable frontier read/route, a claim per
selected item, and persisting the chosen item's stimulus components so a
non-deterministic run stays reconstructible.

### Increment: stigmergic ordering wired into the live wave (2027-01-01)

`run_coordinated_wave(..., allocation_mode="planned" | "stigmergic")` now orders
agents by what the board is recruiting. Default `planned`, so nothing changes
unless a mission asks. Route: `MissionWorkerWaveBody.allocation_mode` (Literal,
422 on a bad value) - per mission, deliberately NOT an env flag.

**The allocator was NOT retired.** Auditing it first (the correct order) showed
`plan_colony_allocation` does four things: legality (status, task, capability,
registry, dependency, duplicate, claim), selection (first N eligible in
`agent_id` order), classification (skipped vs deferred + reason codes) and
blocker reporting. Only selection is a *choice*. So the change adds
`preferred_agent_ids` and replaces the ordering only. Tests pin that a
preference can rank an agent and can never admit one.

Semantics that differ and must not be "fixed" by assumption:

- `plan_colony_allocation` defers on an **upstream dependency** blocker; the
  frontier stops recruiting on a blocker **on the task itself**. The frontier is
  stricter; because it only orders, the allocator still wins on legality.
- Two agents on the same `task:capability` share one work key, so only one is
  ever selected regardless of preference.
- **No capability binds `critique` or `verdict`** (`CAPABILITY_VERBS` covers
  source/draft only), so a draft recruits a reviewer that does not exist and the
  frontier reports `stigmergy_verb_unbound`. That is the measured gap, and it is
  reported rather than invented. `content_publish` is deliberately absent.
- A fresh mission has no traces, so `applied_mode` falls back to `planned` with
  `stigmergy_no_recruited_work`. Bootstrap needs a `source` trace per admitted
  task, which is a board write and needs its own review.

The earlier "~80% of the dialogue value" claim in this work was **invented**; it
is now framed as a measurement plan in
`docs/DIRECTOR_STIGMERGIC_COORDINATION.md` section 10. Do not reintroduce a
number there without data.

Tests: `tests/test_director_stigmergic_allocation.py` (18, includes 4 live-wave
cases through `tests/system/colony_integration_harness.py`, which gained an
`allocation_mode` pass-through). 198 passed across colony/skill-wave/prompt
builder/stigmergy with no regressions.

## Elite-tier polish tranche 1 (2027-01-01, branch feat/director-stigmergic-colony)

Answering "can KDO be simple but world-class at modern software engineering":
not by cleaning 2,338 files, but by making it **impossible to get dirtier** and
then paying debt down where work happens. Foundation shipped; full sequenced plan
in `docs/ELITE_TIER_ROADMAP.md`.

### The ratchet (foundation)

- `scripts/quality_gate.py` - ruff + mypy on **changed files only** (branch diff
  + uncommitted + **untracked**), compared per-file against a checked-in
  baseline. A file at its baseline passes; the next finding fails; a file with no
  baseline entry must be clean. A missing tool is a skip, never a failure.
  `--all` is report-only; `--write-baseline` re-seeds after paying debt down.
- `.quality-gate-baseline.json` - the debt ledger. **9,479 findings** (ruff 5,043,
  mypy 4,436) across **1,594** file/tool pairs at adoption. Commit it.
- `pyproject.toml` - deliberately narrow: `F`, `E9`, `B006`, `B008`, `B017`,
  `B904`, `BLE001`. Enabling a wide ruleset would be turned off within a week.
- `.pre-commit-config.yaml` - local `quality-gate-ratchet` hook on staged files.
- `.github/workflows/quality-gate.yml` - `ratchet` (fails on new debt),
  `contracts` (the three new test files), `debt-report` (report-only inventory
  artifact on push).
- `requirements-dev.txt` - ruff + mypy.

### Real defects the gate found (all fixed)

1. `services/director/api.py:499` called `logger.debug` in an optional-governance
   `except ImportError` branch, but the module logger is `log`. **The Director API
   would `NameError` at import time** on any deployment where
   `services.director.deliberation` is not importable.
2. `orchestration/stigmergy.py` reused `key` for a `(task_id, verb)` tuple and then
   a `work_key(...)` string in the same scope; renamed the tuple to `pull_key`.
3. `scripts/bootstrap_migrations.py` sorted migrations by **filename** while
   `scripts/verify_migrations.py` sorted by **numeric prefix**. This repo mixes
   `NNN_` and `YYYYMMDDHHMMSS_` names, so the two orders disagree: verification
   could bless an order the bootstrapper never used. Both now delegate to
   `scripts/migration_order.py` (filename order is authoritative).
4. The migration structure gate **hung**: gaps were computed as
   `range(min, max+1)` with list membership, and `max` is a timestamp prefix
   (~2.0e12). Now bounded to the legacy `NNN_` range (`CONTIGUOUS_PREFIX_CEILING`)
   and set-based; completes in milliseconds. `bootstrap --structure-only` still
   FAILS on gaps (correct: a from-zero bootstrap cannot skip one);
   `verify --structure-only` passes.
5. The ratchet itself had a hole: `git diff` never reports untracked files, so a
   brand-new module could carry any number of violations and pass. Fixed with
   `git ls-files --others --exclude-standard`. Found by deliberately trying to
   defeat the gate - every gate here is tested in both directions.

### New tests (82 passing)

- `tests/test_quality_gate.py` (18) - ratchet arithmetic, baseline loading,
  scope, checked-in baseline wellformedness. Corrupt/missing baseline degrades to
  "no budget", never "unlimited budget".
- `tests/test_migration_hygiene.py` (12) - prefix presence, no empty files,
  duplicate-prefix ratchet at 50, filename-order rule, gap severity is the
  caller's choice, timestamp prefixes never trigger a contiguity scan, and a
  drift guard asserting both scripts import `migration_order`.
- `tests/test_health_surface_contract.py` (8) - static AST contract: liveness must
  not touch a dependency, readiness is cached-evidence based and fails closed with
  `Retry-After`, `/health/ready` answers HEAD as well as GET.

### Deliberately NOT done (reasons in the roadmap)

Repo-wide `ruff format`, bulk rewrite of ~2,800 `except Exception`, squashing 311
migrations, deleting `business_*` modules, enabling Director flags in production,
mypy strict on 66%-annotated code. Each is either unsafe blind or converts real
failures into silent ones.

Next (Phase 2): make the ratchet a required check and add a weekly job that lowers
the baseline downwards only.

### Tranche 1b - the observability contract (Phase 4 core)

`core/structured_logging.py` + `tests/test_structured_logging.py` (17).

- `log_event(logger, event, ...)` emits one redacted, bounded JSON line and
  returns the record. Composes what already existed (`TraceContext` shape,
  `redact`, `sanitize_error_message`) instead of inventing a second schema.
- Unknown reason codes are recorded as `reason_known: false`, never invented and
  never raised: the caller is already on a failure path.
- `REASON_CODES` is a registered vocabulary (`register_reason_code`), seeded from
  the codes in `orchestration/dispatch_slo.py`. Re-registering a code under a
  different category raises.

**Two consolidations, both forced by a guard test:**

1. `SENSITIVE_KEY_PARTS`, `REDACTED`, `redact` moved from
   `services/director/observability.py` into `core/redaction.py`;
   `observability` re-exports them so no call site moved.
   `tests/test_structured_logging.py` asserts **object identity** between the two
   modules - a stale second copy is a security bug, not a style issue.
2. `core/structured_logging.py` may not import `services/`. That import pulled the
   whole Director package (and therefore FastAPI) into every worker, script and
   CLI. The trace parameter is now a `TraceLike` Protocol. The guard test greps
   the module's own source and **caught this violation while it was being
   written**.

Near-miss worth remembering: the first move of the key list silently dropped
`credential` and `session_key`. Hence the identity test plus a per-key redaction
test.

Environment note: `pip install fastapi` in this sandbox pruned `pytest`, `ruff`
and `mypy` from site-packages. Install the full set in one command
(`pytest pytest-asyncio ruff mypy fastapi pydantic psutil pyyaml cryptography httpx`)
or the toolchain disappears mid-session.

Status, honestly stated: the emitter exists, the ~21 `getLogger` call sites have
not been converted. Phase 4's exit criterion is **not met**.
