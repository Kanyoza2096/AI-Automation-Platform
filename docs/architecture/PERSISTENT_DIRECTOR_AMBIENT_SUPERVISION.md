# Persistent Director & Ambient Supervision — Architecture Contract

**Status:** Proposed design contract; not an implementation or authority grant.  
**Programme:** KDO-DS-001, Session 2 of 20.  
**Baseline:** `staging` at `8683306938422380397e9d3f7bb0209e7b2474ce` (2026-12-01).  
**Governing references:** `docs/architecture/KDO_CANONICAL_ARCHITECTURE.md`, `docs/architecture/KDO_SWARM_MISSION_ROADMAP.md`, `docs/architecture/KDO_ENGINEERING_STATE.md`, `docs/architecture/KDO_AGENT_PROTOCOL.md`.

## 1. Purpose and non-goals

Persistent Director & Ambient Supervision makes Director the durable supervisory coordinator for ongoing organisational objectives. It observes trusted operational evidence, preserves supervisory continuity, identifies meaningful conditions, prioritises them, reasons over evidence, prepares recommendations and proposed missions, coordinates authorised specialist work, and evaluates verified outcomes.

This is an evolution of existing KDO infrastructure. It is **not** a second OODA loop, a second event bus, a replacement health monitor, a parallel mission store, or a new execution authority.

Non-goals:
- Reimplement `core.autonomous_loop.py`, Health Monitor, UnifiedEventBus, MissionRuntimeStore or Action Kernel.
- Treat event names, source labels, correlation IDs or model output as authenticated provenance.
- Convert every observation into a mission or every recommendation into execution.
- Allow the supervisor to bypass native engine contracts, governance, mission admission or approval.
- Treat process-local state as durable state.
- Treat platform health as tenant/workspace health.

## 2. Composition model

The intended composition is:

```text
Trusted platform/workspace observation producers
  -> existing Health Monitor / UnifiedEventBus / verified event sources
  -> observation normalizer + provenance/scope validation
  -> Persistent Supervisory State (durable, versioned, scoped)
  -> Trigger evaluation (dedup, freshness, confidence, severity, cooldown)
  -> Director supervisory reasoning and prioritisation
  -> recommendation / investigation proposal
  -> canonical mission planning and explicit admission boundary
  -> existing MissionOrchestrationRuntime + native engine adapters
  -> evidence, receipts and verified outcomes
  -> OODA feedback / supervisory state update
```

Reuse boundaries:
- `core.autonomous_loop.py` remains the existing platform OODA/event loop. Its current `WorldModel` is process-local in-memory state; it is not the durable organisational supervisory store.
- `services/health_monitor_service.py` remains the platform health observer. It reports `ok/unknown/down`; it is not a tenant health oracle.
- `core.platform_state_store.py` and `core.platform_state_publisher.py` remain platform-scoped canonical health snapshot components. They must not be silently repurposed for workspace state.
- `core.unified_bus.py` remains the in-process event bus. `core.shared_event_bus.py` is for multi-process workers, not a competing in-process bus.
- `core.event_provenance.py` and `tests/test_event_provenance.py` already exist on the inspected staging baseline as a **prototype** for validated actor identity and composition-root-minted producer capabilities. They are not proof that event publishing, persistence, queue propagation or the organism bridge currently enforce provenance end-to-end. Reuse/evolve this contract rather than inventing a parallel principal/capability model.
- `services/director/orchestration/runtime.py`, its state machine/store/contracts and native adapters remain the canonical mission coordination and persistence path.
- Action Kernel / existing governed execution path remains the only authority for consequential actions.

## 3. Scope and identity model

Every supervisory record has an explicit scope:
- `platform`: KDO platform operations only.
- `workspace`: one authenticated workspace/organisation only.

Workspace identity must be derived from trusted authenticated server context or a canonical workspace-owned record. Never infer a workspace from a task label, event payload, chat text, model output or source name.

Actor principal and producer principal are separate:
- **Actor principal:** authenticated human/service that requested or owns the work, where applicable.
- **Producer principal:** trusted server-side component that emitted the observation.

Legacy `source` strings and caller-supplied event metadata are diagnostic labels, not authenticated producer identity. The current staging source contains more than an isolated prototype: `main.py` calls `install_tenant_facebook_provenance()` on the canonical `UnifiedEventBus`; the installer is opt-in and fail-closed on signing/public-key configuration, service-role client identity, provenance schema probe and health-evidence readiness. It mints one producer capability for `kdo-tenant-health-facebook`, constrains signing to the `connector.health.observed` payload contract, and attaches a signer to the bus. `UnifiedEventBus.publish()` verifies that capability, signs the canonical event binding and persists `provenance_envelope` with the durable `events` row; its publish acknowledgement waits for durable persistence. Separately, `lifecycle.py` builds a public-key-only durable verifier and injects it into `SharedEventBus`; the shared bus verifies signed envelopes before placing verified provenance in event context, and the organism bridge is attached to that transport. This is a real, source-wired end-to-end path for one tenant Facebook health producer, not a general provenance fabric. The verifier/bridge path is conditional on configured public keys and the schema/producer gates. It remains workspace-scoped: `verify_durable_provenance()` requires a workspace ID, and the signed envelope has no typed platform scope variant. Platform-scoped `platform.state.updated` notifications are emitted by `PlatformStatePublisher` using the legacy `source="health_monitor"` label, not this tenant producer capability. Other event producers may still be unsigned. Thus the accurate gap is **partial producer-specific integration, not zero integration**: expand the typed scope/producers and prove runtime configuration, database schema, consumer enforcement and organism goal-derivation policy before treating the wider event stream as trusted. An observation without verified provenance may be retained as untrusted diagnostic evidence, but it cannot independently trigger autonomous goal derivation or consequential action.

Platform observations cannot be copied into a workspace scope. Cross-workspace aggregation requires an explicit, reviewed policy and must not expose tenant data.

## 4. Canonical observation envelope

The normalised observation contract should carry:
- `observation_id`: stable unique identity.
- `schema_version`: explicit contract version.
- `scope_type` and `scope_id`: platform or exact workspace.
- `producer_principal_id` and producer verification result.
- `actor_principal_id` / actor type where applicable.
- `source_event_id`, `event_type`, `correlation_id`, optional `parent_event_id`.
- `observed_at`, `received_at`, optional source version/revision.
- `status`: one of `available`, `empty`, `unknown`, `unavailable`, `failed`, `stale`.
- `severity`, `confidence`, `evidence_refs`, sanitised summary and bounded attributes.

Semantics:
- `empty` means the query succeeded and returned zero matching records.
- `unavailable` means the source could not be queried or reached.
- `failed` means the observation operation failed.
- `unknown` means evidence is insufficient or contradictory.
- `stale` means evidence freshness policy has expired.
- Missing evidence never means healthy, completed or safe.
- Raw prompts, credentials, secrets and unbounded payloads are excluded.

### Provenance integration requirements

- Preserve the distinction between authenticated actor and server-side producer. Do not substitute one for the other.
- Reuse the opaque composition-root capability pattern in `core.event_provenance.py`; do not accept producer IDs, `verified` booleans, signatures or trust scores from public payloads.
- Define separate, explicit platform and workspace scope variants. Do not fake a workspace ID for platform events or widen the current workspace-only verifier without a reviewed contract.
- For queue boundaries, persist a bounded authenticated job/provenance envelope and re-establish the producer identity in the trusted worker. Never treat a deserialized Python capability/object as proof.
- Keep legacy/unverified producers at zero trust for goal derivation until publishing, storage, queue/replay and bridge enforcement are integrated and adversarially tested.
- Existing tests include producer capability and durable signing/verification, runtime installer, event transport and signed-health-to-goal integration cases. Their presence is not evidence they executed in this run or that production configuration is enabled. The current source wiring covers one tenant Facebook producer and a shared-bus verifier; it does not establish a complete generic trigger feed, platform-scope signatures, every producer, live DB schema, or live worker configuration. Test execution and deployment configuration remain to be independently verified.

## 5. Durable supervisory state

The future state store must be separate in responsibility from the platform health snapshot and canonical mission store, but may reuse their persistence patterns (versioning, compare-and-swap, append-only evidence, idempotency).

Minimum logical records:
- **Supervisor aggregate:** scope, supervisor identity, lifecycle state, version, last observation cursor, last completed cycle, next due time and policy version.
- **Observation receipt:** canonical observation identity, provenance, freshness, result classification and evidence references.
- **Trigger instance:** trigger type, deterministic deduplication key, first/last seen, count, severity, confidence, status, cooldown and expiry.
- **Assessment:** evidence set, reasoning/model metadata, confidence, limitations, recommendation and status.
- **Mission proposal reference:** linked proposed plan/mission ID and admission state; proposal is not admission.
- **Outcome reference:** canonical mission/task outcome, verification evidence and learning eligibility.

State writes must be workspace-scoped, versioned/CAS-protected and idempotent. Event notifications follow successful durable commits; consumers can reload canonical state after missed/duplicate/out-of-order notifications. No process-local cache is authoritative.

## 6. Lifecycle and execution modes

The supervisor has explicit states:
`STOPPED`, `STARTING`, `OBSERVING`, `ASSESSING`, `PROPOSING`, `WAITING_APPROVAL`, `COORDINATING`, `DEGRADED`, `PAUSED`, `STOPPING`, `FAILED`.

Observation/assessment/proposal may operate automatically only within configured scope and resource limits. Mission admission and execution are separate governed transitions.

Initial rollout must be **observe-and-recommend only**. A later capability may prepare a mission proposal automatically, but admission remains separately authorised. No autonomous consequential execution is included in this first programme release.

Each cycle must have bounded wall-clock time, evidence count, context size, token/cost budget, trigger count and concurrency. It must stop safely on missing identity, unverifiable provenance, stale policy, store conflict, exhausted budget or uncertain side effect.

## 7. Trigger evaluation contract

A trigger is eligible for assessment only when:
- source and scope are valid;
- evidence is fresh enough for its type;
- observation status is interpreted correctly;
- confidence and severity meet policy thresholds;
- its deterministic deduplication key is not already active or in cooldown;
- resource budget and concurrency allow processing.

Trigger identity should be derived from stable source identity, scope, event/observation type and relevant entity key—not from generated prose. Repeated events update the existing trigger rather than create a storm of missions. Resolution requires fresh evidence; expiry alone does not prove resolution.

## 8. Director reasoning and recommendation contract

Director receives a bounded evidence bundle and must return structured output:
- problem/opportunity statement;
- affected scope and entities;
- supporting evidence references;
- facts vs inference vs unknown/contradicted claims;
- severity, confidence and expected impact;
- recommended next step and alternatives;
- dependencies, risks and resource estimate;
- whether human approval/admission is required;
- explicit statement of execution authority (initially `none`).

A model-generated recommendation is not evidence, approval, mission admission or execution. If required evidence is missing or provider output is malformed/empty, the assessment remains partial/unknown and fails closed.

### Runtime and mission lifecycle dependencies

Agent B's #441/#467 source audit identifies constraints the supervisor must inherit rather than work around:
- Workspace task hydration must use the canonical workspace-scoped reader before any process-local `director.tasks` cache/precheck; platform-only default restoration is not an acceptable workspace fallback.
- Dependency persistence must be acknowledged before publishing/scheduling dependent work. A failed save must stop downstream scheduling.
- The canonical mission state machine must represent/validate prerequisite completion; legacy scheduler dependency labels are not authoritative.
- Worker-wave reconciliation must have a real runtime/API caller and reconcile canonical state; a GET-time assessment alone does not recover persisted work.
- Idempotent replay must return the durable prior contribution/result, not only a wave ID/status with empty results. Same-key calls need request-fingerprint conflict detection.
- Per-process semaphores do not establish global cross-instance capacity. Durable claims/leases and a shared concurrency policy are required.
- Direct advisory-agent calls need same-key concurrency control and deterministic request identity; partial registration must not appear as complete swarm admission.

These are source-audit findings, not verified runtime failures; Agent B reports no mission-runtime tests executed in #467. Phase 1 remains blocked until P0 passes.

## 9. Mission and swarm integration

Recommendations may create a **proposal reference** through canonical Director planning. A proposal:
- is workspace-scoped;
- has deterministic request identity/fingerprint;
- records originating trigger and evidence refs;
- is not admitted and cannot dispatch native engines;
- must be revalidated at admission time against current workspace identity, policy, evidence freshness, dependencies, resource limits and approvals.

After authorised admission, existing mission runtime and native engine adapters own task lifecycle and specialist execution. Director supervises and synthesises; it does not duplicate engine capabilities or bypass native contracts.

### Collaboration and evidence integration boundary

The supervisor must consume the existing collaboration contracts; it must not invent a second consultation/message protocol:
- Legacy Director collaboration and durable mission question/answer are distinct paths. Correlation, replay, timeout and evidence semantics must remain explicit per path; do not conflate a legacy run ID with durable mission/task identity.
- Each engine contribution must retain engine identity, source/provider attempt identity, correlation/parent linkage, workspace scope, timestamps, status and evidence references. A summary string is not provenance.
- Follow-up consultation rounds must be bounded by explicit round, time, provider-call and token budgets.
- A disagreement is reportable only when competing claims have attributable evidence references; model-generated disagreement text alone is not evidence.
- Partial/unavailable engine responses remain partial/unknown and cannot be silently interpreted as agreement or completion.
- Advisory collaboration may recommend a mission proposal but must not dispatch tools, admit a mission, or invoke Action Kernel.
- Replay must be idempotent against canonical durable message/attempt IDs; process-local run history and empty replay result arrays are not proof that prior work did not execute.

Agent D's #468 source-backed regression matrix defines 20 assertions across bounded rounds, correlation, evidence-backed disagreement, partial results, workspace isolation and advisory-only boundaries. It is a test design only: Agent D reports no tests executed. These assertions should be adopted as the collaboration test baseline, with execution gated by P0/P1 and B/C recovery-interface agreement.

## 10. Recovery and multi-instance behavior

- Durable leases/claims or equivalent single-owner coordination prevent concurrent supervisors from processing the same scope/cycle.
- Same idempotency key + same fingerprint returns the durable prior result; same key + different fingerprint conflicts.
- Duplicate/out-of-order events are harmless.
- Process restart resumes from canonical cursor/state, not in-memory queues or world model.
- Uncertain provider/adapter side effects remain held until authoritative reconciliation; never blindly replay.
- Partial source/agent failures preserve valid contributions and label missing evidence.
- Cancellation, pause, policy revocation and workspace disablement are durable and checked before each transition.
- No global in-memory semaphore is presented as a cross-instance limit.

## 11. Governance and safety invariants

### Approval evidence is a distinct trust contract

The current Action Kernel / DecisionGate source audit identifies unresolved approval semantics that the supervisor must not paper over:
- A non-empty decision ID is not authoritative approval evidence.
- An AI Council/model decision is not automatically a trusted human approval.
- The existing Decision record does not currently establish a structured human approver identity, approval expiry or revocation state.
- The Action Kernel inline path has a source-confirmed gap where `inline_with_decision=True` can proceed on decision-ID presence without authoritative decision validation. The live reachability of the finance/IT adapter registrations is not established.
- The connected KDO Supabase schema snapshot showed approval audit columns expected by application code absent from `action_outbox`; the Render service's exact database binding was not verified. This is a connected-project observation, not proof of the live service database state.
- Therefore positive human-approval authorization cannot be inferred from the existing decision ID or current schema. The authoritative human approval record, actor/approver separation, scope/action binding, expiry and revocation contract must be defined and implemented at the shared governed execution boundary before any supervised consequential execution is considered.

Until that contract is independently verified, the supervisor may observe, assess and recommend, but must not treat a model decision, a caller-provided approver label, a non-empty ID, or an unverified database field as permission to execute.

1. Intelligence is not authority.
2. Recommendation is not admission.
3. Admission is not approval where approval is separately required.
4. Approval is not proof that an external action succeeded.
5. Only the canonical governed execution boundary can invoke consequential actions.
6. Approver identity and decision must be authoritative, action-bound and scope-bound.
7. Workspace isolation is enforced on reads, writes, event consumption, state recovery and mission proposals.
8. Producer provenance is verified independently of workspace scope.
9. No autonomous payment, deployment, publishing, permission change, secret change or database mutation is enabled by this design.
10. Audit and receipts are append-only/traceable; unknown outcomes remain visible.

## 12. Session 2 acceptance criteria

- [x] Identify existing components to reuse and explicitly reject duplicate loop/bus/store/execution authority.
- [x] Define platform vs workspace scope and actor vs producer identity.
- [x] Define observation status semantics and evidence/provenance requirements.
- [x] Define durable supervisory records, lifecycle, trigger and recovery contracts.
- [x] Define recommendation/proposal/admission/execution separation.
- [x] Identify and document the current Action Kernel/DecisionGate approval evidence gap and explicitly distinguish an AI Council decision from trusted human approval.
- [x] Reconcile Agent D's 20-assertion collaboration test-design matrix (#468) into the observation, evidence, bounded-follow-up and advisory-only contracts; tests remain unexecuted.
- [x] Reconcile Agent B's current-staging Phase 1 audit (#467) into workspace hydration, dependency durability, replay fingerprint, reconciliation and cross-instance capacity prerequisites; Phase 1 remains blocked by P0.
- [x] Reconcile the proposed contract with Agent B/C/D/E ownership boundaries by posting focused review requests to #457, #454, #459 and #456; specialist responses remain pending.
- [x] Review against the governing canonical architecture, swarm roadmap, agent protocol and active work register; confirm this milestone aligns with the Universal Digital Organism destination and does not create a competing subsystem.
- [x] Inspect `core/event_provenance.py` and `tests/test_event_provenance.py`; add explicit requirements to reuse the existing capability prototype while acknowledging it is not integrated end-to-end and currently has a workspace-only verifier.
- [ ] Obtain Agent B/C/D/E-authored review responses or explicit architecture-owner sign-off, resolve any contract changes and approve the contract before marking Session 2 complete; no code/DB/runtime mutation in this session.

## 13. Explicit implementation gates

Do not implement durable workspace supervisor state or mission preparation until:
- Phase 0 uncertain-dispatch and persisted-result recovery contracts are accepted and tested;
- Phase 1 canonical workspace hydration, idempotency, dependency and reconciliation contracts are agreed;
- Phase 4 recovery/lease semantics are agreed;
- Phase 6 shared approval/execution boundary is remediated and reviewed;
- event producer provenance and tenant observation eligibility are verified.

The contract can be refined in parallel, but integration stays gated. This is a proposal for review, not proof that any capability is already implemented.
