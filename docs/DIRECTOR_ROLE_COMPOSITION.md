# Director role composition, dialogue and per-page learning

**Status:** design plan, not implemented.
**Scope:** how to make the Director genuinely compose, coordinate and improve
instead of fanning out isolated one-shot calls.
**Maps to:** the four discussion points - (4) why the system is not smart today,
(5) the target behaviour, (6) roles composed / capabilities declared, (7) the
100-page grounding problem.

Nothing here changes an existing guarantee. Publishing still goes through the
Action Kernel / governed handoff. Task verification still requires canonical
evidence plus an independent signed verifier (WP-04). No key material is
generated or accepted.

---

## 1. Diagnosis (point 4) - what each phase must fix

| Symptom | Root cause | Phase that fixes it |
| --- | --- | --- |
| Agents are stateless function calls with a 6KB stub | `api.py:3960-3977` builds `inputs` from the task row; adapter contract has no channel to peers or mission state | 3, 4 |
| Agents never see each other's work | `worker_loop.py:291` `asyncio.gather` over frozen inputs; no blackboard | 4 |
| Disagreement has no consequence | `engine.challenge.raised` (`runtime.py:2721`) is validated (`state_machine.py:1259`) but only read by projections (`mission_control_projection.py:213`, `collaboration_summary.py:93`) | 4 |
| Composition is keyword matching | model inference is opt-in per workspace (`workforce/inference.py:176`); default path is `detect_content_publishing` | 1, 6 |
| No role concept at all | `CapabilityRequirement` (`workforce/contracts.py:140-153`) has no role/persona/consumes/veto field | 1, 2 |
| Nothing is learned from outcomes | engagement data is read in `proposals.py` but never attributed back to a mission, role or page | 5 |
| "Better" is unfalsifiable | no Director-level eval, no rubric, no baseline | 0 |
| Confidence is meaningless | calibration ingests only VERIFIED/INEFFECTIVE outcomes, which cannot occur while verification is blocked | 0 (labels), 5 (signal) |

The unifying error: the system has **composition without coordination**, and
**execution without consequence**. Both are cheap to add and neither requires
weakening a single fail-closed check.

## 2. Target behaviour (point 5) - acceptance scenarios

These are the tests that define "done" for the whole plan.

**S1 - gospel Facebook page.**
Mission: "write this week's reflection for the gospel page".
Director infers niche + task nature, composes:
`writer` (capability `content_publishing`), `theologian_reviewer`
(capability `analysis`, `may_veto=True`), optionally `fact_checker`.
Writer drafts. Reviewer reads the draft from the blackboard, raises a blocking
challenge on a doctrinal claim. Task moves to `needs_revision`, writer revises
with the critique in context, reviewer clears. Mission completes as
`partial`/`review`. Publishing still requires the governed handoff.

**S2 - database investigation.**
Mission: "investigate why order reconciliation is lagging".
Director composes `db_investigator` (capability `analysis`), `data_analyst`,
`writer` for the summary. Investigator publishes findings as artifacts; analyst
builds on them rather than re-deriving; writer consumes both. Reviewer veto
applies to unsupported claims.

**S3 - the page that has no expertise yet.**
Mission targets a page with no niche knowledge pack. The system must degrade
*explicitly*: the context pack carries `knowledge_absent`, composition
confidence drops, and the mission completes as advisory with a named gap - never
as a confident post.

**S4 - the missing capability.**
Mission needs a capability nobody declared. The role plan records it as a gap;
the role may run `advisory_only` (producing a marked draft, never publishable) or
the mission blocks. Either way: no silent substitution, no invented authority.

## 3. Phase 0 - baseline and evaluation harness

**Why first:** every later phase claims an improvement. Without a number, that is
faith. This phase also creates the *learning labels* that unblock calibration
without touching WP-04.

Deliverables:
- `evals/director/<vertical>/` - 5-10 scored tasks per vertical (gospel,
  database investigation, finance, commerce), each with an objective, constraints
  and a rubric.
- `scripts/director_eval.py` - runs the eval set against a checkout, scores each
  mission, emits JSON.
- Scorer with two independent parts:
  - deterministic checks (artifact parses, constraints satisfied, required
    sections present, sources cited)
  - rubric judge (model-based, scored 1-5 per criterion, with the rubric text
    pinned in the repo)
- Metrics recorded per run: `quality_score`, `revisions`, `challenges_raised`,
  `challenges_resolved`, `cost_usd`, `latency_s`, `roles_used`.

**Critical framing:** the judge is a *learning and comparison signal*. It is
never evidence, never a verifier, never publish authority. This is the safe way
to get labels while verification stays blocked.

Acceptance:
- The current system scores reproducibly (the "before" number), twice in a row,
  within a stated tolerance.
- A deliberately degraded prompt scores measurably lower (proves the scorer
  discriminates).

## 4. Phase 1 - role plan contract (point 6)

**Principle:** roles are composed, capabilities are declared. A role is
`verb x knowledge x voice`; the verb set is small, audited and declared.

### 4.1 Contracts (`services/director/workforce/contracts.py`)

```python
@dataclass(frozen=True)
class RoleSpec:
    role_name: str                 # "theologian_reviewer"
    binds_to_capability: str       # must resolve in the capability catalogue
    persona_ref: str               # "theologian_reviewer@1" -> config/personas/...
    consumes: tuple[str, ...]      # artifact kinds: ("draft", "finding")
    produces: tuple[str, ...]      # ("critique", "verdict")
    may_veto: bool = False
    necessity: str = "required"    # required | optional
    rationale: str = ""
    confidence: float = 0.5
    evidence_refs: tuple[str, ...] = ()
    task_ids: tuple[str, ...] = ()
    advisory_only: bool = False    # True when no capability backs it
```

`CapabilityInferenceResult` (`workforce/inference.py:113-125`) gains
`roles: tuple[RoleSpec, ...] = ()` - additive, so nothing existing breaks.
`requirements` stays the authority-bearing view; `roles` is the composition view.

### 4.2 Validation (`validate_role_plan`)

Rejects or downgrades:
- a role whose `binds_to_capability` is not in the catalogue -> `advisory_only`
  (S4) or hard block, per the open decision below;
- a `may_veto` role with no producer role upstream of it;
- cycles in `consumes`/`produces`;
- more than `MAX_ROLES_PER_MISSION` (proposed 5) or more than one veto role per
  producer chain;
- a `persona_ref` that does not resolve to a shipped persona pack;
- any role claiming `side_effect_class` above the capability's declared class.

Composition never grants authority. The binding to a declared capability is what
carries authority, exactly as `CapabilityRequirement` does today.

### 4.3 Director composition step

In `scheduled_mission_processor` / `workforce/runtime_bridge`:
`infer(mission) -> RolePlan -> validate -> spawn`. The plan is persisted on the
mission so an operator can audit *why* these roles (see 8.3).

Acceptance: S1 and S2 produce the expected role plans; S4 produces a gap, not a
spawn; a plan with an unresolvable persona fails closed.

## 5. Phase 2 - persona packs

Personas are **content, not code**, and never carry authority.

- `config/personas/<name>@<version>.md` - role framing, what to check, what to
  refuse, domain heuristics, output contract, escalation rules.
- Loaded declaratively (consistent with `capability_registry.py:69`: never
  resolve entry points by importing code).
- Rejected at load if they contain authority claims ("you may publish", "you may
  approve", "you may mark PASS").
- Initial library: `content_writer`, `theologian_reviewer`, `fact_checker`,
  `editor`, `db_investigator`, `data_analyst`, `compliance_reviewer`.

Acceptance: persona loads, is size-bounded, fails on authority language; a golden
output test per persona so prompt edits are reviewable.

## 6. Phase 3 - per-page context pack (point 7, layer 1-2)

The unbounded dimension is context, not agent count.

### 6.1 Structure

```python
@dataclass(frozen=True)
class PageContext:
    workspace_id: str
    brand_id: str
    voice: VoiceProfile          # tone, audience, style refs (exists today)
    knowledge: KnowledgePack     # doctrine/stance, banned claims, required
                                 # sources, terminology, good/bad examples
    performance: PerformanceMemory  # top/bottom posts, angles, formats
    provenance: tuple[SourceRef, ...]
    knowledge_absent: bool = False
```

- `voice` already exists: `models/brand.py:190-211` (tone,
  audience_description, AI profile) plus `config/content_styles.yaml`.
- `knowledge` is new: a per-brand store, operator-authored or ingested, with
  versioning and provenance. Absence is explicit (`knowledge_absent=True`), never
  silent.
- `performance` is new: derived from engagement history already read in
  `proposals.py`, attributed per brand.

### 6.2 Assembler

`build_context_pack(mission, page, role) -> PageContext` with:
- a hard token budget per role (configurable, default ~6-8k),
- deterministic ordering so runs are reproducible,
- `provenance` on every field so an operator can see why an agent said something,
- strict workspace + brand scoping (no cross-page or cross-tenant leakage),
- `knowledge_absent` surfaced into the prompt as an explicit limitation.

Acceptance: budget never exceeded; missing knowledge degrades explicitly (S3);
tenant isolation test; identical inputs produce identical packs.

## 7. Phase 4 - blackboard and in-wave dialogue

This is the phase that converts a fan-out into a swarm. The runtime already has
the conversation primitives; they are simply unwired.

### 7.1 Artifacts on the mission event log

New event `mission.artifact.published`, validated in the state machine:
`artifact_id`, `kind` (`draft|critique|finding|revision|verdict|source`),
`author_role`, `author_engine_id`, `task_id`, `version`, `content_ref`,
`supersedes`, `idempotency_key`, `provenance`.

Reuse the append-only mission event log rather than a second store: it already
gives idempotency, ordering, workspace scoping and replay.

### 7.2 Adapter contract additions (`orchestration/contracts.py`)

- `read_artifacts(kinds) -> tuple[Artifact, ...]` - bounded, scoped to mission
- `publish_artifact(artifact) -> ArtifactRef`
- `consult(peer_role, question) -> Answer` - wraps the existing
  `runtime.ask_engine` (`runtime.py:3013`) / `answer_engine_question` (`:3084`),
  bound to mission + workspace + task, with `reconcile_engine_question` (`:3304`)
  as the timeout path
- `raise_challenge(target_artifact, blocking: bool, rationale)` - wraps
  `engine.challenge.raised` (`runtime.py:2721`)

### 7.3 Wave runner becomes dependency-ordered

Replace the flat `gather` (`worker_loop.py:291`) with a schedule derived from the
role plan:

1. **round 0** - producer roles with no `consumes` edges run in parallel
2. **round 1** - reviewers run with producer artifacts in context
3. **round 2** - revision roles run with critiques in context (max 2 rounds)

Unchanged guarantees: `MAX_AGENTS_PER_RUN`, one durable claim per agent
(`claim_worker_wave_agent`), idempotent replay, `outcome_unknown` on any adapter
exception, no adapter retry.

New guarantee: a **blocking challenge** moves the producing task to
`needs_revision` and prevents finalization until resolved. `engine.challenge.raised`
stops being decorative.

### 7.4 Budget

Dialogue is multi-round, so the wave budget must be per-round and route-aware.
This depends on the earlier deadline work (provider chain 90s+30s vs. the current
75s/120s caps). Without it, a two-round loop is impossible for non-trivial work.

Acceptance:
- S1 end-to-end: writer -> blocking challenge -> revision -> clear -> finalize.
- A blocking challenge prevents `finalize_advisory_mission`.
- Timeout mid-dialogue -> `outcome_unknown`, no publish, reconciliation route
  named.
- Replaying a wave creates no duplicate artifacts.
- Two instances cannot run the same wave (durable claim, not the process-local
  lock).

## 8. Phase 5 - outcome capture and per-page learning (point 7, layer 3)

The compounding loop. No model training; retrieval-augmented experience.

### 8.1 Capture

After the governed publish completes, record for each mission:
`brand_id`, `mission_id`, roles used, artifacts shipped, engagement
(impressions/reactions/comments/shares where available), and - when a human
edits or rejects - the diff and the reason.

### 8.2 Attribute and learn

- `page_learning` record per brand: which angle, format, length, tone and source
  mix correlated with engagement; which reviewer objections predicted poor
  performance.
- The next mission for that brand receives this as `performance` in the context
  pack (Phase 3).
- 100 pages become 100 independent learning curves. No per-niche code.

### 8.3 Guardrails

- Engagement is a **learning label, not authority**. A high-performing post never
  auto-approves a future one.
- Failed or unpublished missions record nothing (no phantom learning).
- Operator visibility: "why these roles, why this context, what did we learn"
  per mission.

Acceptance: outcomes recorded idempotently; the next mission for the same brand
contains prior outcomes; cross-brand isolation; no learning written on failure.

## 9. Phase 6 - enable the reasoning path

Only meaningful once composition is real.

- Model inference on by default (cost-capped), with deterministic composition as
  the fallback. The fallback must be *simpler*, never *more permissive*.
- Composition confidence floor: below it, the mission runs with the conservative
  plan and an explicit `composition_low_confidence` reason.
- Per-mission cost ceiling enforced from `cost.py` (and made provider-aware; the
  current projection uses a static price table).
- Operator view of the role plan: roles, rationale, evidence, confidence.

Acceptance: model unavailable -> deterministic plan with an explicit reason;
budget never exceeded; every plan auditable.

## 10. Invariants that must survive every phase

1. Director admission/dispatch != publish authorization.
2. Reviewer veto blocks **completion**, never authorizes **publish**.
3. Only canonical evidence + an independent signed verifier marks PASS (WP-04).
4. No producer self-attestation; no model completion treated as verification.
5. No key generation, no private keys in the Director, no new secrets.
6. `outcome_unknown` stays uncertain; dialogue timeouts fail closed.
7. Every new event and artifact carries an idempotency key.
8. Workspace + brand scoping on plans, packs, artifacts and learning.
9. No new direct provider/Facebook calls.

## 11. Measurement plan

Baseline from Phase 0, then per phase:

| Metric | Target |
| --- | --- |
| rubric quality score (eval set) | +20% vs. baseline |
| operator corrections per mission | -50% |
| defect caught by reviewer before publish | >60% of seeded defects |
| cost per mission | within existing ceiling |
| p95 mission latency | stated and enforced |
| per-page improvement over 5 missions | measurable upward slope |

## 12. Sequencing and effort

```
Phase 0 (eval)  ->  Phase 1 (role plan)  ->  Phase 2 (personas)  ->  Phase 4 (dialogue)
                                  \->  Phase 3 (context pack) ----/
                                                                  \-> Phase 5 (learning) -> Phase 6 (enable)
```

Rough single-engineer effort: 0 (3-5d), 1 (4-6d), 2 (3-4d), 3 (5-8d), 4 (8-12d),
5 (4-6d), 6 (2-3d). Phases 1/2 and 3/4 can run in parallel.

## 13. Risks

| Risk | Mitigation |
| --- | --- |
| Latency blow-up from multi-round dialogue | per-round budget, async, round cap = 2 |
| Cost blow-up | per-mission ceiling, role cap, provider-aware projection |
| Confident confabulation on narrow niches | `knowledge_absent` marker, reviewer veto, eval set |
| Director composes roles nobody can staff | gap reports, `advisory_only` roles, no silent substitution |
| Over-fitting to the judge | deterministic checks + human audit sample |
| Trust erosion from a bad post | publish path unchanged and fail-closed |
| Scope creep into verification | reviewer is a quality gate; WP-04 untouched |

## 14. Advanced concepts beyond the base plan

Techniques from current multi-agent / production-AI practice that are not in
phases 0-6 but materially raise the ceiling. Grouped by theme, each tied to a
KDO mechanism and tagged with the phase it attaches to.

### 14.1 Reasoning quality (attaches to phase 4)

| Concept | KDO application | Why it matters here |
| --- | --- | --- |
| **Evaluator-optimizer loop** | The reviewer is not a gate at the end; it is a loop. Writer and reviewer iterate until the critique is empty or the round cap hits. | One-shot generation is the single biggest quality ceiling. This is the cheapest large gain. |
| **Best-of-N with selection** | For high-risk tasks, generate 2-3 drafts in parallel (the wave already runs 4 agents concurrently) and have the reviewer select, not just approve. | Converts existing parallelism into quality instead of redundancy. |
| **Debate only on disagreement** | If the reviewer objects, spawn a rebuttal turn rather than a blind revision. Adaptive: no debate when the critique is trivially satisfied. | Multi-agent debate measurably improves factuality but is expensive; gate it on disagreement. |
| **Process-level review (PRM-style)** | Reviewer scores the outline, the claim list, and the sources separately, before the prose. | Dense, early signal; catches errors before they are dressed in good prose. |
| **Self-consistency** | Sample the same role twice on high-stakes tasks; divergence is itself a signal to escalate to human review. | Cheap uncertainty proxy without a calibrated model. |

### 14.2 Grounding and trust (attaches to phases 3-4)

| Concept | KDO application | Why it matters here |
| --- | --- | --- |
| **Claim-level attribution** | Every claim in a draft carries `source_ref` pointing at a knowledge-pack entry or artifact. Unattributed claims are a hard reviewer finding. | Turns confident confabulation into a detectable defect. This is the single most valuable idea for the 100-page problem. |
| **Entailment check (NLI)** | A separate cheap model verifies that each cited source actually entails the claim, not merely that it exists. | Citation theatre is common; entailment closes it. |
| **Spotlighting / datamarking for untrusted input** | Website payloads and scraped content are transformed with delimiters and markers before entering any prompt, plus a dedicated injection classifier. | KDO classifies website events as `untrusted_business_context` but I could not confirm prompt-level enforcement. This closes that gap. |
| **Abstention path** | Low reviewer confidence or `knowledge_absent` produces an explicit abstention (advisory draft + human review), not a confident post. | Fail-closed applied to *quality*, not just to publishing. |
| **Per-page constitution** | Each brand carries an explicit rule set (doctrine, banned claims, tone, required disclosures) that the reviewer evaluates against. | Constitutional-AI pattern localised per tenant; makes review auditable and page-specific. |

### 14.3 Memory and learning (attaches to phase 5)

| Concept | KDO application | Why it matters here |
| --- | --- | --- |
| **Episodic / semantic / procedural split** | Episodic = mission history; semantic = distilled per-page facts; procedural = learned playbooks ("question hooks outperform statements on this page"). | Raw history does not fit in context; distillation is what makes 100 pages compound. |
| **Consolidation job** | Offline pass every N missions that distils episodic into semantic/procedural, with provenance and an expiry. | The "sleep" pattern. Without it, memory grows and retrieval degrades. |
| **Preference pairs from human edits** | Every operator edit of a draft is a `(before, after, reason)` pair, stored per page and later used as few-shot exemplars or DPO data. | Free training signal from work you already do. |
| **Pairwise comparison over absolute scores** | Judge this week's post against last week's, not against a fixed rubric. Track a per-page Elo. | Absolute rubric scores drift; pairwise is more stable and directly answers "is it getting better". |
| **Judge hygiene** | Multiple judges with majority vote, position-swapping to cancel order bias, and measured judge-human agreement. | A single judge silently becomes the objective function and gets gamed. |

### 14.4 Runtime, cost and observability (attaches to phases 0-1, 6)

| Concept | KDO application | Why it matters here |
| --- | --- | --- |
| **Deterministic replay of orchestration** | The mission is already an event-sourced log; make the orchestration logic itself deterministic so a mission can be re-executed from the log with side effects isolated as activities. | Crash recovery, exactly-once side effects, time-travel debugging. KDO is ~70% there. |
| **OpenTelemetry GenAI spans** | One trace per mission: spans per role, round, tool call, with prompt/response redaction. | There are currently zero Director metrics. "Why did it do that" is unanswerable today. |
| **Prompt caching** | Persona + page context is a stable prefix; cache it. | 30-50% cost reduction at 100 pages, with no quality change. |
| **Quality-aware model cascade** | Cheap model for classification and first drafts, strong model for review and high-stakes, escalate on rejection. `select_ai_route` already exists; extend it with a quality tier. | Cost control without capping quality where it matters. |
| **Semantic cache** | Cache niche classification and role plans per (page, task type). | Removes repeated inference on near-identical scheduled missions. |

### 14.5 Autonomy and governance (attaches to phases 4-6)

| Concept | KDO application | Why it matters here |
| --- | --- | --- |
| **Tiered autonomy by risk class** | `risk_class` already exists on requirements. Auto-approve low risk, sample-review medium, mandatory human review high. | Autonomy proportional to blast radius; lets the system move fast where it is safe. |
| **Shadow deployment of personas** | New persona or prompt runs in shadow against live missions and is compared before promotion. | Prompt changes are currently unmeasurable and uncanaried. |
| **LLM proposes, code disposes (as an invariant)** | Formalise the existing pattern: models propose plans/roles/drafts; deterministic code validates and authorises. | Prevents the gradual erosion that turns "advisory" into "authoritative". |
| **Scoped capability tokens** | If agents get tools (e.g. the DB investigation scenario), each mission gets a read-only, scoped, expiring credential. | The investigation use case is otherwise an unbounded-privilege foot-gun. |
| **Per-tenant isolation of learned artifacts** | Playbooks and preference pairs never cross workspace or brand boundaries; test it explicitly. | A cross-tenant leak of learned content is a commercial and legal incident. |

### 14.6 What I would actually bet on, in order

1. **Claim-level attribution + entailment check** (14.2) - the highest
   value-per-line-of-code in the entire plan. It converts the biggest risk
   (confident wrongness on narrow niches) into a routine, machine-detectable
   finding.
2. **Evaluator-optimizer loop** (14.1) - the cheapest real quality gain, and the
   phase-4 schedule already makes it possible.
3. **Episodic -> semantic/procedural consolidation** (14.3) - this is what makes
   100 pages compound rather than merely coexist.
4. **OpenTelemetry spans + prompt caching** (14.4) - one makes the system
   debuggable, the other makes it affordable. Both are prerequisites for running
   this at 100 pages.
5. **Tiered autonomy by risk class** (14.5) - the only way to get speed without
   trading away the guarantees.

### 14.7 What I would deliberately skip for now

- **MCTS / tree search over plans** - high complexity, weak payoff until
  composition and evaluation are solid.
- **Fine-tuning / DPO** - collect preference pairs first (14.3); training is a
  later decision that needs volume you do not have yet.
- **Multi-agent debate as a default** - gate it on disagreement; as a default it
  triples cost for marginal gain.
- **Custom reward models** - the rubric plus entailment check covers the same
  ground for a fraction of the effort.

## 15. Platform-level intelligence (beyond the Director)

Phases 0-6 make the Director compose, coordinate and learn. This section is about
KDO as a whole: every sector, every engine, every workspace.

### 15.1 The diagnosis: vocabulary without a substrate

The platform already contains an extraordinary intelligence vocabulary:

| Layer | What it claims to be | Load-bearing today? |
| --- | --- | --- |
| `organism/world_model.py` | "Tenant-scoped world model foundation" | no - `organism_state()` only feeds a health briefing |
| `organism/state_synthesis.py` | "Canonical OrganismState from authoritative signals" | no consumer in the Director |
| `organism/prediction.py` | "Prediction and causal-hypothesis plane" | no |
| `organism/immune.py` | "Detect, contain, remember, recover" | no |
| `organism/dreaming.py` | "Offline dreaming and bounded simulation" | no |
| `organism/genome.py` | "Strategy evolution" | no |
| `organism/learning.py` | "Execution receipts -> experience" | no |
| `council/` | Democracy Engine: personas, weighted consensus, risk router | decorative (`core.py:724-726` logs it, never calls it) |
| `services/reliability/` | Diagnostician, executor, memory | partially real |
| `services/condition_engine/` | Condition evaluation | real, sector-scoped |
| `services/meta_engine/` | Meta learning | snapshot adapter only |
| `species/` | - | empty `__init__.py` |

So the problem is **not** a shortage of concepts. It is that concepts are not
connected to a shared substrate, so each one is a parallel narrative that no
decision ever reads. Adding a 25th intelligence module would make this worse.

### 15.2 The unifying thesis

> **Unbounded knowledge, bounded authority.**

The same principle that resolves the 100-page problem resolves the platform
problem. What should grow without limit: knowledge (ontology, playbooks,
outcomes, memory). What must stay small and audited: authority (capabilities,
policy, side effects). Every design decision below follows from that.

### 15.3 Tier 1 - the substrate (nothing intelligent works without it)

1. **One world model, one writer.** Make `OrganismState` the single canonical
   read model: workspace, brands, missions, agents, engines, capacity, budget,
   outcomes, incidents. Event-sourced from the existing mission/event logs, with
   time-travel. The Director, cognition, council and reliability all read it;
   none of them keep a private copy. This single change makes eight existing
   modules load-bearing.
2. **A typed domain ontology + entity resolution.** The same customer, brand,
   order or incident appears in commerce, CRM, finance and analytics under
   different ids. Without entity resolution there is no cross-sector
   intelligence - only per-sector silos. Define the entity set once in
   `contracts/`, resolve by deterministic keys plus fuzzy match, and record every
   merge with provenance.
3. **A label and evaluation service.** Each sector already produces its own
   ground truth: engagement (content), reconciliation outcome (finance),
   resolution time (support), recurrence (ops), incident (reliability). Capture
   it as a first-class `Outcome` record, then score continuously (online eval)
   rather than only in CI.
4. **An uncertainty bus.** Every subsystem publishes calibrated confidence and
   the platform routes on it. Abstention becomes a first-class outcome rather
   than a failure. (Calibration is currently impossible because it only ingests
   VERIFIED/INEFFECTIVE outcomes - see 17.5.)

### 15.4 Tier 2 - the intelligence (what makes it actually smart)

5. **Procedural playbooks as versioned artefacts.** `playbooks/` is unreferenced
   today. Make it the platform's procedural memory: each playbook declares
   preconditions, steps, success criteria, failure modes and its own eval. This
   generalises persona packs from "how a role thinks" to "how a job is done", and
   it is the unit of cross-sector transfer.
6. **Causal attribution, not correlation.** `organism/prediction.py` and
   `cognition/causality.py` already name the concept. For a system that acts
   (publishes, transacts, remediates), learning from raw correlation produces
   superstitions. Minimum viable version: for every intervention, record the
   counterfactual baseline (what happened on comparable missions without it) and
   attribute the delta with an explicit confidence.
7. **Capability gap discovery.** Cluster failures by missing capability, not by
   error string. The system should tell you "14 missions failed because no
   `data_analyst` exists" instead of you guessing which engines to build. This is
   what turns "unlimited specialists" from a manual catalogue into a demand-driven
   roadmap.
8. **Cross-sector transfer.** Once ontology + playbooks exist, a reconciliation
   playbook learned in finance applies to commerce order mismatches. This is the
   highest-leverage compounding available to a multi-sector platform, and it is
   impossible without Tier 1.
9. **Market allocation (later).** Replace fixed routing with bids: engines offer
   confidence, cost and expected quality; the orchestrator picks. Solves "which
   specialist should do this" without a growing rule tree. Only worth building
   once 1-8 exist.
10. **Digital twin / counterfactual replay.** `organism/dreaming.py` already
    gestures at this. Replay a proposed plan against the event log before
    executing it, for high-stakes sectors (finance, healthcare, government).

### 15.5 Tier 3 - governance that scales with autonomy

11. **A real policy engine.** Guardian is a code scanner, not a runtime policy
    layer. Replace scattered `if` checks and 29 flags with typed policy decisions
    (subject, action, resource, context -> allow/deny/require-approval) expressed
    as data. Then autonomy can be reasoned about, tested and diffed.
12. **Tiered autonomy keyed on policy output**, not on hand-placed flags: low
    risk auto-executes, medium is sampled, high requires a human. The `risk_class`
    field already exists on every requirement.
13. **Human corrections as typed learning events.** Today an operator edit or
    rejection is a journal entry that teaches nothing. Make it an `Outcome` with
    before/after/reason, feeding playbooks and preference pairs.
14. **Per-tenant isolation of all learned artefacts**, tested explicitly:
    playbooks, preference pairs, world-model facts and entity merges never cross
    workspace boundaries.

### 15.6 What to retire

- `species/` - empty; delete.
- `council/` - either wire the Democracy Engine to the world model as a
  multi-perspective evaluator for high-risk decisions, or delete it. Keeping a
  1,200-line decision engine that no decision reads is worse than not having it,
  because it makes audits claim capability the runtime does not have.
- Any organism module that cannot be connected to Tier 1 within one iteration
  should be marked explicitly as "not load-bearing" in its docstring, so future
  readers do not mistake presence for capability.

### 15.7 Sequencing against the Director plan

Tier 1 items 1-3 are prerequisites for phase 5 (per-page learning) at Director
level, so they should run in parallel with phases 1-4, not after. Tier 2 items
5-7 attach to phase 5. Tier 3 items 11-13 attach to phase 6. Item 9 (market
allocation) and item 10 (digital twin) are post-plan.

### 15.8 Honest ceiling

None of this produces a system that "understands" in the human sense. What it
produces is a system whose decisions are grounded in a shared model of its own
state, whose knowledge compounds per sector, whose failures become capability
demand, and whose authority stays small enough to audit. That is the difference
between a system that looks intelligent in a demo and one that gets better every
week in production - and only the second one is defensible at 100 pages.

## 16. Implementation status

First increment implemented on `feat/director-intelligence-substrate` (additive,
no migrations, no runtime hot-path change, no authority change):

| Module | Purpose | Tests |
| --- | --- | --- |
| `services/director/workforce/role_plan.py` | Plan-level composition over the existing `RoleManifest`: `RolePlanEntry` (persona, veto, artifact contracts), `RolePlan`, `validate_role_plan` with fail-closed checks (veto needs an upstream producer, advisory roles cannot veto, unresolved personas reject, budget enforced) | `tests/test_director_role_plan.py` (12) |
| `services/director/workforce/capability_gaps.py` | Fleet-level aggregation of the existing per-mission `CapabilityGap` into a deterministic, workspace-scoped report with recommended action. Never infers a capability from free text. | `tests/test_capability_gap_discovery.py` (11) |
| `services/entity_resolution.py` | Deterministic workspace-partitioned entity resolution: exact id, then alias, then normalised attribute; ambiguity reported, never merged; alias collisions raise. | `tests/test_entity_resolution.py` (11) |
| `services/director/orchestration/attribution.py` | Claim-level attribution with an injectable entailment checker; unattributed, unknown, unsupported, absent-checker and checker-failure all fail closed; `publish_permitted` is always `False`. | `tests/test_claim_attribution.py` (11) |
| `services/director/cognition/learning_signals.py` | Graded learning labels (`unusable`/`weak`/`usable`/`strong`) from cheap checks; never verification, never publish authority. | `tests/test_learning_signals.py` (13) |
| `services/director/orchestration/blackboard.py` | Append-only, versioned, mission-scoped artifact log for multi-round collaboration. | `tests/test_blackboard.py` (13) |
| `services/director/orchestration/deadlines.py` | Route-aware deadline plan; reports an insufficient budget instead of truncating a timeout. | `tests/test_route_deadlines.py` (11) |
| `services/director/output_eval.py` | Deterministic output-quality scoring and run-to-run regression comparison. | `tests/test_director_output_eval.py` (18) |
| `services/director/orchestration/precedent.py` | Brief-similarity precedent retrieval with explicit trust labels and a bounded prompt block; never authorisation. | `tests/test_precedent_retrieval.py` (16) |
| `services/director/orchestration/context_assembly.py` | The join: one pure function composing role plan, deadline plan, precedents and authority state into a decision record separating dispatch from publish. | `tests/test_mission_context_assembly.py` (14) |
| `tests/fixtures/director_eval/` | Four reference cases, reference submissions and a recorded score baseline. | `tests/test_director_eval_gate.py` (5) |
| `services/director/orchestration/dispatch_gate.py` | Enforcement at the dispatch boundary: advisory participation, capability limitations recorded, vetoes carried to publication only. | `tests/test_dispatch_gate.py` (18) |
| `role_plan` advisory policy + `context_assembly` veto scope | Advisory roles participate without execution authority; unresolved vetoes block publication only, scoped to their own mission. | `tests/test_advisory_and_veto_policy.py` (17) |

Deliberately not done in this increment: wiring into the runtime hot path,
persona pack loading, context-pack assembly, blackboard/dialogue, learning loop,
and the eval harness. Those change live behaviour and need the sequencing in
section 12.

## 17. Open decisions

1. **Roles without a backing capability:** allow `advisory_only` (draft, marked,
   never publishable, surfaced as a gap) or fail closed at composition with a gap
   report? Recommendation: allow `advisory_only`, because it turns every mission
   into a signal about which engines are worth building - but never let such a
   role participate in a wave that can publish.
2. **Blackboard storage:** mission event log (recommended, reuses idempotency and
   replay) vs. a dedicated artifact table.
3. **Veto semantics:** block completion (recommended at 100 pages) vs. block
   publish only.
4. **Knowledge pack authoring:** operator-only, or operator + ingested sources
   with provenance?
