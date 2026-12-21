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

## Durable verified-outcome performance signals (2026-12-21)

Branch `feat/director-verified-performance-projection`, stacked on #860 head
(`feat/director-bounded-adaptive-allocation`, `ad1a544`). No migration applied,
no config/permissions/deploy/merge, no job execution.

Answers the #860 gap: a durable, engine-level, independently verified performance
source. Honours the #868 isolation finding (ledger stays `kdo_verification_writer`
only; Director/service_role get nothing; attribution never from agent bindings).

- `services/verification/verified_outcomes.py` (verifier): `resolve_canonical_attribution`
  (from `task_results`, cross-checks `task_assignments`, ignores `agents`),
  `VerifiedOutcome` (engine==producer, verifier!=producer, PASS/FAIL only),
  `project_verified_outcome` (returns None on every unsafe case),
  `sign/verify_verified_outcome_signature`, `PostgresVerifiedOutcomeStore`
  (append-only, idempotent, row cap), `PostgresVerifiedOutcomeReader`,
  `PostgresAttributionResolver`.
- `migrations/20261221120000_kdo_verified_outcomes.sql` (NOT applied): FK to
  `kdo_verification_records`, forced workspace RLS, append-only trigger, only
  `kdo_verification_writer` granted; guard rejects `service_role` SELECT.
- `services/verification/engine.py`: optional projection after signed persist;
  failure swallowed. Verifier runtime constructs adapters only when
  `KDO_VERIFICATION_VERIFIED_OUTCOMES_ENABLED` (default off).
- `services/director/orchestration/verified_outcome_signals.py`: advisory-only
  `VerifiedOutcomeSignalProvider`, default off, signature-verified via public
  keys, fail-closed, no authority. Env `KDO_DIRECTOR_VERIFIED_PERFORMANCE_ENABLED`.
- `docs/VERIFIED_OUTCOME_PERFORMANCE_SIGNAL.md`: design, attribution blocker
  analysis, transport gap, risks.

Key finding: attribution (engine_id == signed producer_id, capability from
canonical `task_results`) IS resolvable inside the verifier for unambiguous
single-agent tasks; ambiguous multi-agent tasks fail closed. Capability is not in
the signed record, so the verifier captures it in a signed append-only projection
row bound by `record_hash`. Production transport (verifier internal API -> Director
reader) is NOT wired; adaptive allocation stays default-off.

Tests: 34 verifier + 16 provider + 6 wiring + 8 migration = 64 unit, plus 11 real
`postgres:16` path tests in `tests/test_verification_verified_outcomes_postgres.py`.
The pre-existing #860 TTL rot (`test_director_adaptive_allocation_runtime.py`
hard-coded `2026-12-20T10:00` against a 24h TTL) is fixed in `4f88860d` by
deriving the observation from wall-clock; both allocation modules are now gated
in `director-swarm-focused-tests.yml`.

### Consolidation with #888 (2026-12-21)

#888 (`feat/director-verified-engine-outcome-attribution`, head `0fb5545`) was a
competing, standalone `staging` implementation on a *different* table
(`kdo_verified_engine_outcomes`, migration `241_...`). It is CLOSED and must not
be merged. #889 is canonical because it is a strict superset in trust terms:
FK to the signed ledger, an Ed25519-signed projection row bound by `record_hash`,
the verifier-side writer wiring, and the Director-side default-off provider.
Unique real-Postgres coverage from #888 was ported onto #889's single table:
FK binding to a persisted signed record and a real-DB producer-mismatch refusal
(`f404ca25`), plus workflow gating of the provider/wiring suites. No second
table or schema exists; `tests/test_verification_verified_outcomes_postgres.py`
asserts `kdo_verified_engine_outcomes` is absent.

Neither #888 nor #889 contains a `SECURITY DEFINER` function: RLS is enforced by
`FORCE ROW LEVEL SECURITY` + workspace-binding policies, not by definer RPCs.
The provider stays default-off because the authenticated verifier→Director
transport is still unimplemented.

