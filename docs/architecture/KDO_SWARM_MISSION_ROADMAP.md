# KDO Swarm Mission — Roadmap to the Final Architecture

## Permanent strategic constitution — final destination

**KDO's final architecture is fixed as a Universal Digital Organism.** Kanyoza Digital Organism is a universal, intelligent, adaptive and governed Digital Organism capable of understanding, managing, coordinating and continuously improving almost any type of organisation or complex operation.

This is the permanent architectural destination for KDO. It is not a temporary product experiment or a roadmap option. Every human contributor, AI agent, subsystem and future implementation must align with it.

- **Initial commercial entry point:** businesses and organisations.
- **Long-term scope:** adapt to almost any organisational environment and complex operation.
- **Future ecosystem:** allow developers and organisations to build and operate their own governed digital organisms on KDO architecture.
- **Core differentiator:** persistent organisational intelligence, specialised coordinated agents and native engines, governed operational execution, continuous awareness, evidence-based adaptation and measurable outcomes—not merely multi-agent chat.

The universal core must remain sector- and organisation-neutral. Each organisation supplies its own identity, goals, knowledge, memory, policies, agents, workflows, resources and performance measures through bounded configuration and specialised domain/sector capabilities. The organism metaphor does not authorize uncontrolled autonomy or duplicate execution authorities.

**Architecture change control:** no agent may redefine, replace, narrow or independently fork this final destination. Agents may propose technical improvements that preserve it. A material change to the final architecture requires explicit approval from the project owner and a reviewed update to this constitution and all dependent documents. Ordinary implementation details, phase sequencing and acceptance checklists may evolve without changing the destination.


## Permanent destination and product evolution

The ten engineering phases below are the implementation path to the final architecture; they do not redefine or replace it.

- **Stage 1 — Organisational intelligence:** establish reliable context, reasoning, orchestration, durable missions, governed execution and measurable operational outcomes. This is the current engineering and initial commercial focus.
- **Stage 2 — Universal adaptability:** support different organisational identities, objectives, policies, knowledge, specialist capabilities, workflows and operating environments through reusable configuration and sector-neutral core contracts.
- **Stage 3 — Digital organism ecosystem:** provide governed extension and developer capabilities so other organisations and developers can create and operate their own digital organisms on the KDO platform.

All three stages serve the same fixed final architecture. Do not build a business-only core or a chatbot-only product.

**Status:** Authoritative architecture direction  
**Repository:** Kanyoza2096/AI-Automation-Platform  
**Last established roadmap:** 2026-11-28  
**Change control:** Update only through an explicit, reviewed roadmap change.

## 0. Owner execution directive (2026-12-03; revised 2026-12-04)

The destination in this document is unchanged. The execution strategy is constrained by the following owner-approved directive:

- **Phase 0 is owner-declared passed.** The project owner states Phase 0 passed on production-code test evidence on 2026-12-03. This roadmap records an owner attestation, not an independent live re-verification.
- **Only Phase 1 is admitted.** No new Level 3 collaboration or Level 4 autonomy feature work is admitted while Phase 1 is NOT PASSED. Phase 6 governance controls remain enforced continuously; fixes required to close a governance bypass are allowed.
- **Feature freeze.** New collaboration, swarm or autonomy features must wait for the Phase 1 gate unless they are required to close Phase 1 or to fix a production safety defect.
- **Gated sequence.** The admitted order is Phase 1 → Phase 3 → Phase 6 → controlled Level 4 pilot → Level 5. Phases 2, 4, 5, 7, 8 and 9 remain defined but are not admitted as parallel feature work until their dependencies and gates are satisfied and the owner opens them.
- **Binary gates.** A phase passes only with an owner, an acceptance checklist, automated tests, staging/runtime evidence, a rollback path and reviewed sign-off. Code presence, a local test run or a successful build is not a pass. Owner attestation is recorded separately from independent verification.
- **One canonical path.** Each capability must have one mission journal, one task lifecycle, one collaboration path, one health truth and one governed execution boundary. Legacy paths must be fenced and removed, not maintained in parallel.
- **Autonomy ceiling.** Default autonomy remains Level 2 reversible operations. Level 4 requires a clean operational record, bounded cost, reliable receipts, effective revocation, no unresolved governance bypasses and explicit owner approval. Level 5 is not a delivery target until real-organisation adaptability is evidenced.
- **Product wedge.** Keep the core sector-neutral, but prove one or two real organisational workflows before building universal adaptability or an ecosystem.
- **Status truth.** Do not describe a capability as active, complete or production-ready when its gate is not passed.

## 1. Mission

Evolve Kanyoza Digital Organism (KDO) incrementally into a governed, adaptive, resilient, traceable and budget-conscious AI operating system. This is an evolution of existing KDO infrastructure—not a rewrite or replacement.

The system must coordinate intelligence, agents, native engines, connected tools and organisations while preserving clear boundaries between reasoning, recommendation, authorization and execution.

## 2. Target architecture

Organisational Goals & Requests  
→ Intelligence & Context  
→ AI Brain  
→ Director Orchestration  
→ Adaptive Swarm Runtime  
→ Agent & Task Execution  
→ Native Engines & Connected Tools  
→ Evidence, Outcomes & Telemetry  
→ OODA feedback to Intelligence and Director

**Governance & Mission Admission** gate authorised execution. **Resource & Policy Control** apply across the lifecycle.

### Component responsibilities

- **Intelligence & Context:** organisation knowledge, workspace context, authoritative observations and evidence retrieval.
- **AI Brain:** reason, analyse, decompose objectives, assess complexity and propose strategies. Intelligence does not confer execution authority.
- **Director:** coordinate consultations, engines and agents; manage collaboration; compare evidence; synthesize recommendations. Director coordination does not bypass engine-native capabilities or governance.
- **Adaptive Swarm Runtime:** mission/task lifecycle, task graphs, dependencies, assignment, ownership, bounded concurrency, leases, persistence, cancellation and recovery.
- **Agents:** bounded specialist workers with explicit roles, task ownership, scoped context and traceable outputs.
- **Native Engines & Connected Tools:** retain specialised execution capabilities; expose clear contracts and evidence to orchestration.
- **Governance & Mission Admission:** permissions, policies, approvals, risk controls, audit, scope, expiry and revocation. Recommendation and admission are separate steps.
- **Resource & Policy Control:** budgets, quotas, provider routing, concurrency, context limits, retry budgets and stop conditions.
- **Evidence, Outcomes & Telemetry:** provenance, task events, observations, outputs, errors, costs, outcomes and uncertainty.
- **OODA:** observe, orient, decide and act through verified operational feedback. Learning must not silently alter governance or authority.

## 3. Ten implementation phases and acceptance gates

### Phase 0 — Stabilise the intelligence foundation
- [ ] Structured, schema-validated consultation outputs.
- [ ] Reconcile uncertain dispatch outcomes before any retry; preserve idempotency.
- [ ] Persist consultation results and transaction identity.
- [ ] Coordinate AI Brain, OODA and Content Engine consultations with explicit progress.
- [ ] Workspace-scoped context retrieval and evidence.
- [ ] Distinguish successful zero-record observations from failed/unavailable observations.
- [ ] Publish authoritative statuses: completed, failed, uncertain, partial, skipped and not established as appropriate.
- [ ] Classify evidence as verified, inferred, unknown or contradicted.
- [ ] Attach provenance to recommendations and outputs.

**Gate:** persisted results; completion distinct from failure; idempotent reconciliation; evidence classification; recommendations with provenance. Do not advance on a UI-only success signal.

### Phase 1 — Swarm Runtime foundation
- [ ] Canonical mission and task models with stable identifiers.
- [ ] Agent and mission lifecycle state machines.
- [ ] Dependencies, assignment, ownership and bounded concurrency.
- [ ] Integrate existing native engines through explicit contracts.
- [ ] Persist state across process restarts.
- [ ] Prevent duplicate execution and reconcile leases/worker restarts.
- [ ] Derive mission state from task outcomes, not optimistic assumptions.

**Gate:** tasks have identity, status, owner and evidence; dependencies are enforced; independent task tracking and restart persistence work; duplicate execution is controlled; mission state reflects actual outcomes.

### Phase 2 — Adaptive swarm sizing
- [ ] Assess complexity, independent subproblems, dependencies, evidence needs and risk.
- [ ] Consider marginal value of another agent and available resources.
- [ ] Decompose work and select specialist roles.
- [ ] Spawn agents conditionally; avoid unnecessary swarms for simple work.
- [ ] Enforce maximum swarm size, depth, concurrency and budgets.
- [ ] Detect overlapping/duplicated assignments.
- [ ] Record why the selected swarm size and roles are justified.
- [ ] Stop or shrink the swarm when additional agents no longer add value.

**Gate:** simple tasks remain simple; complex tasks expand when justified; roles are distinct; duplication is detected; bounds and rationale are visible.

### Phase 3 — Engine and agent collaboration
- [ ] Structured agent-to-agent and engine-to-engine messages.
- [ ] Director-managed coordination, follow-up questions and handoffs.
- [ ] Shared, workspace-scoped evidence/context exchange.
- [ ] Evidence-gap follow-ups and clarification loops.
- [ ] Detect and surface agreement, disagreement and contradictions.
- [ ] Preserve provenance for messages, claims and synthesis.
- [ ] Prevent duplicated work and uncontrolled communication loops.

**Gate:** relevant exchanges and follow-ups are traceable; evidence gaps trigger useful questions; duplication is controlled; contradictions are surfaced; workspace isolation is preserved.

### Phase 4 — Failure recovery and evidence-aware degradation
- [ ] Classify transient, permanent, policy, timeout, provider, dependency and uncertain failures.
- [ ] Bound retries by count, time and budget; use backoff where appropriate.
- [ ] Support timeout, cancellation, lease expiry and safe recovery.
- [ ] Retain successful specialist results when other agents fail.
- [ ] Synthesize partial results only with explicit completeness and confidence limits.
- [ ] Track mission health as Healthy, Degraded, Failed or Unestablished.
- [ ] Block readiness when critical evidence is missing.
- [ ] Make recovery idempotent and observable.

**Gate:** retries are bounded; exhaustion is explicit; successful evidence survives partial failure; gaps are disclosed; safe partial synthesis works; critical gaps block readiness.

### Phase 5 — Resource and cost intelligence
- [ ] Measure tokens/provider usage and cost per task, mission and workspace where available.
- [ ] Enforce per-mission and per-workspace budgets.
- [ ] Apply provider quotas, concurrency and routing policies.
- [ ] Use context minimisation and evidence reuse/cache safely.
- [ ] Make spawning and fallback decisions budget-aware.
- [ ] Stop or seek approval on budget exhaustion.
- [ ] Expose resource use and cost rationale.

**Gate:** budgets are enforceable and measurable; agent count is bounded; fallback is controlled; exhaustion stops safely; cost strategy is observable.

### Phase 6 — Governance and mission admission
- [ ] Enforce workspace authority and tenant boundaries.
- [ ] Scope agent and tool permissions to task and purpose.
- [ ] Separate Director recommendations from strategic-plan approval and mission admission.
- [ ] Require approvals for sensitive/high-impact actions.
- [ ] Audit authorization, approvals, decisions and execution.
- [ ] Support approval expiry and effective revocation.
- [ ] Ensure no agent, engine or Director path bypasses Action Kernel/governance.

**Gate:** no bypass; approvals are scoped and auditable; sensitive actions require appropriate authorization; revocation is effective; execution boundaries are enforced.

### Phase 7 — Mission Control observability
- [ ] Mission objective, status and lifecycle.
- [ ] Agent roster and dynamically spawned agents.
- [ ] Task graph, dependencies, ownership and progress.
- [ ] Visual collaboration execution timeline.
- [ ] Live consultation progress for each engine.
- [ ] Engine-to-engine and agent-to-agent follow-up visibility.
- [ ] Evidence comparison, agreement and disagreement detection.
- [ ] Retry/recovery history, resources and failure explanations.
- [ ] Director consolidated recommendation.
- [ ] Separate governed transition from recommendation to strategic plan and mission admission.

**Gate:** UI reflects persisted authoritative state; failed/retried work is inspectable; health is truthful; evidence and recommendations are traceable; admission remains a distinct governed action. Collaboration remains advisory unless separately admitted.

### Phase 8 — OODA adaptation and learning
- [ ] Evaluate outcomes against objectives.
- [ ] Learn from verified signals, not unverified claims.
- [ ] Detect recurring failure patterns and resource inefficiencies.
- [ ] Improve strategy, decomposition and priorities using evidence.
- [ ] Incorporate explicit human feedback.
- [ ] Trace every adaptation to supporting evidence.
- [ ] Prevent learning from silently changing permissions, policies or authority.

**Gate:** outcome evaluation exists; learning uses verified outcomes; adaptations are traceable; governance cannot be silently changed.

### Phase 9 — Ecosystem scale
- [ ] Multi-organisation orchestration with strict tenant isolation.
- [ ] Organisation-specific policies and resource boundaries.
- [ ] Explicit authorization for cross-organisation coordination.
- [ ] Distributed coordination and audit.
- [ ] Enterprise agent and integration capability monitoring.
- [ ] Ecosystem-wide health and failure visibility.
- [ ] Scale without weakening governance or evidence requirements.

**Gate:** isolation, explicit authorization, auditability, distributed coordination, policy boundaries and observable ecosystem health are demonstrated.

## 4. Priority order

| Priority | Focus | Dependency | Current admission |
|---|---|---|---|
| P0 | Collaboration and consultation reliability | Phase 0 | **OWNER-DECLARED PASSED — 2026-12-03** |
| P1 | Durable Swarm Runtime | Phase 1 | **ADMITTED — current** |
| P2 | Adaptive swarm sizing | Phase 2 | **DEFERRED — not admitted** |
| P3 | Engine/agent collaboration | Phase 3 | **BLOCKED — Phase 1 gate** |
| P4 | Resilience and partial failure | Phase 4 | **DEFERRED — not admitted** |
| P5 | Resource/cost intelligence | Phase 5 | **DEFERRED — not admitted** |
| P6 | Governance and admission | Phase 6 | **CROSS-CUTTING — enforce now; full acceptance after Phase 3** |
| P7 | Mission Control observability | Phase 7 | **DEFERRED — not admitted** |
| P8 | OODA adaptation | Phase 8 | **DEFERRED — not admitted** |
| P9 | Ecosystem scale | Phase 9 | **DEFERRED — final vision** |

Prioritize dependency gates over visually impressive features. A phase is not complete until its acceptance gate is evidenced. Phase 1 is the only admitted implementation priority; no other priority may be opened in parallel without an explicit owner decision recorded in this document and in the active work register.

## 5. Permanent architecture rules

1. Intelligence is not authority.
2. Director coordinates; native engines retain their specialised execution capabilities.
3. Spawn agents only when justified by task complexity and value.
4. Every mission/task must have traceable identity and lifecycle.
5. Distinguish evidence, inference, unknown and contradiction.
6. Partial failure is a first-class outcome; never assume all agents succeed.
7. Enforce budgets, concurrency and stopping conditions.
8. Recommendation, strategic planning, admission and execution are separate governed transitions.
9. Learning is evidence-based and cannot silently change governance.
10. Preserve tenant/workspace boundaries and auditability.
11. Evolve existing infrastructure incrementally; do not rebuild working systems without an explicit architectural decision.
12. Never claim completion, tests, deployment or production verification without evidence.

## 6. Delivery method

For each milestone: inspect existing implementation → identify gap → define narrow task → claim ownership → implement incrementally → run focused and regression tests → review diff/security/governance → merge through the agreed branch workflow → verify deployment and runtime evidence → update engineering state and checklist.

If a gate fails, record the blocker and evidence, fix the dependency, and do not mark the phase complete. The roadmap defines the destination; the engineering state file defines current reality.


## Phase 1 runtime evidence checkpoint — 2026-12-06

**Gate result: NOT PASSED. Owner sign-off: PENDING.** This checkpoint records verified progress and does not convert source or CI evidence into runtime acceptance.

### Verified source, CI, database and deployment evidence
- Backend staging head and live Render deployment: `e4a144489ad2a5c0d75b4815c9c8669e680cb36c`; deployment `dep-dcale740916s73dpcblg`; service `srv-dc1vqrafngtc738qfh40`; started 2026-12-06 12:37:48 UTC and became live 12:38:20 UTC. Render reports one instance.
- Startup logs at 12:38:53–12:38:55 UTC report boot complete (36 started, 0 degraded), Director routes mounted, 145 Director tasks restored and 32 legacy tasks held/flagged for reconciliation. This is startup evidence, **not** proof of canonical workspace mission-graph hydration.
- PRs #483, #528, #530 and #554 are merged into `staging`; the current deployed SHA contains them.
- PR #554 head `25a6308179aa539d1ec6591cb53aebf3dc3a453d`: Persistent Director Supervision CI run `47546351110` passed both `supervision-contracts` and `supervision-postgres`; Director Swarm Focused CI run `47545981809` passed `swarm-focused`, worker-wave PostgreSQL concurrency, engine-capacity PostgreSQL, task-dependency PostgreSQL, strategic-plan-revision PostgreSQL and production read-only contract jobs. Cross-Subsystem Event Lifecycle, Engineering Vertical, Director Admission PostgreSQL and Backend Connector Contract workflows on the PR head also completed successfully.
- Active KDO Supabase migration history confirms worker-wave migrations 191–194 and Director migrations 203, 204 and 205 are applied. This confirms schema history on the active KDO project, not a separate disposable staging database.
- Current source exposes read-only `GET /missions/{mission_id}/health`. Completion is an explicit operator-triggered `POST /missions/{mission_id}/orchestration/complete`; the state machine derives completion only after persisted task verification and lifecycle checks. This is the implemented operator-initiated completion model; owner acceptance is still required.
- Worker-wave reconciliation is exposed behind `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED`. The inspected reconciliation runtime path writes an audited database reconciliation and does not invoke an adapter or retry provider work.

### Runtime acceptance still outstanding
- Render's service-level environment listing reveals the names of `KDO_DIRECTOR_MISSION_RUNTIME_ENABLED`, `KDO_DIRECTOR_MISSION_RUNTIME_V2` and `KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED`, but not their values. `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED` is not in the service-level list; linked environment groups are omitted by that listing. All four effective values remain **UNKNOWN**; none were changed.
- No authenticated, authorised staging workspace was established for this run. No mission was created or executed. Therefore there is no live mission ID, timeline, event-level correlation/sequence/actor-recipient validation, or live health response.
- No post-restart `GET /missions/graph`, persisted workspace-task hydration, or expired-reserved-wave reconciliation was exercised. The deployment restart/startup logs above do not substitute for those checks.
- No external action, publish, adapter execution, provider replay or worker-wave retry was performed in this checkpoint.
- The reported local full-suite count of 989 passed / 19 skipped was not independently reproduced against this exact staging SHA.
- A rollback candidate is the immediately preceding Render deployment `dep-dcalbld9el5s739rnsng` (commit `5ca3c3e7d574ec10894ee48097d7b20c39b2aa01`). It is currently deactivated; verify artifact retention and configuration compatibility before any rollback. No rollback was performed.

### Required next actions
1. Owner reads and records the four effective flag values in Render, including linked environment groups; do not change them as part of evidence collection.
2. Owner identifies/confirms the authorised staging workspace and supplies an authenticated Command Center session for the bounded read-only mission.
3. Run the mission with the local read-only Meta Engine snapshot adapter (`meta_engine`, authority `none`, side-effect class `read_only`), then capture mission ID, timeline, health and all event provenance fields. This adapter consumes an existing in-process snapshot and does not initiate probes or recovery.
4. Prove graph hydration and task retrieval after a controlled restart or second instance; reconcile only an expired reserved-only wave and verify no adapter invocation or provider retry.
5. Owner accepts operator-initiated completion semantics, reviews rollback readiness, and signs the gate. Until then the gate remains NOT PASSED.


### Owner-supplied runtime flag values — 2026-12-06

The project owner supplied these Render values for the backend service:
- `KDO_DIRECTOR_MISSION_RUNTIME_ENABLED=true`
- `KDO_DIRECTOR_MISSION_RUNTIME_V2=true`
- `KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED=true`
- `KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED=false`

These values are owner-reported; they were not independently read from Render by this evidence run. The first three satisfy the requested mission-runtime and observability flag checks as owner attestation. Persistent supervision is a separate opt-in, platform-scoped read-only loop hook in `Director._main_loop`; with this value false, that hook is disabled. It does not by itself establish that the mission runtime API is disabled.

**Still unknown:** `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED`. Source treats this as a separate flag, default-off, independent of worker-wave observability. The owner has not supplied its value. Therefore the bounded reconciliation acceptance test must remain blocked until its effective value is established. No flags were changed.
