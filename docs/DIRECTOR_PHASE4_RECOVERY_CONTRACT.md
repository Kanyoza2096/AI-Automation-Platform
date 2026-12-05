# KDO Phase 4 — Failure Recovery and Evidence-Aware Mission Health

**Owner:** Agent C  
**Implementation slice:** Read-only, version-bound mission-health projection  
**Boundary:** services/director/orchestration/mission_health.py  
**Status:** Initial isolated implementation; integration and verification pending

## 1. Purpose and non-goals

Phase 4 defines how KDO describes incomplete, failed, interrupted, and uncertain work without turning uncertainty into an unsafe retry. The mission-health projection is an advisory interpretation of the existing canonical mission snapshot and explicitly supplied evidence.

It is deliberately pure and read-only. It does not access persistence, append events, alter task or mission status, dispatch an adapter, retry or replay work, cancel work, approve/admit work, or grant execution authority. It creates no parallel mutable source of truth.

The assessment is bound to the exact mission_id, scope_type, workspace_id, and MissionRuntimeSnapshot.version it was asked to assess. Callers must supply expected_version and the history-completeness assertion. If the snapshot version differs, the result is UNESTABLISHED.

## 2. Mission-health classifications

| Classification | Meaning | Required interpretation |
|---|---|---|
| HEALTHY | Every canonical task is verified and required evidence is complete and internally consistent | Positive evidence supports completion at the assessed mission version |
| DEGRADED | Work is partial, incomplete, awaiting review, or has a known recoverable/review condition | Do not report full mission health |
| FAILED | The canonical mission aggregate is explicitly failed and no higher-priority uncertainty contradicts that state | Report the recorded mission failure |
| UNESTABLISHED | Identity, version, scope, history, evidence, or outcome is missing, contradictory, malformed, or uncertain | Do not infer success or safe retry; obtain authoritative evidence |

Precedence is intentional:

1. Invalid snapshot identity/version, cross-scope evidence, malformed records, incomplete history, and contradictions produce UNESTABLISHED.
2. Unknown attempt, unknown worker outcome, or uncertain governance/cancellation evidence produces UNESTABLISHED, even if the mission snapshot appears completed.
3. An explicit canonical mission failure produces FAILED only after higher-priority uncertainty checks.
4. Known partial failure or incomplete/review work produces DEGRADED.
5. HEALTHY is the narrowest outcome and requires all canonical tasks to be verified, task assignment/result provenance, a verification event for each task, complete scoped event history, no unresolved collaboration, no active agents, and no higher-priority recovery uncertainty.

An empty worker-wave observation is not itself a failure. A missing critical task status, incomplete event history, or absent verification evidence is not an empty-success observation; it prevents HEALTHY.

### Verified task evidence chain

A task contributes to HEALTHY only when its canonical journal proves the lifecycle in order: assignment (including a later reassignment or accepted handoff), governed approval, start, completion, and verification. The latest assignment event must agree with the canonical engine/capability; the start event must bind its attempt ID and assignment; the completion event must bind to that same attempt through its idempotency-key suffix and correlation ID, identify the assigned engine, and agree with the canonical result summary/completion timestamp. A verification event must be authored by the Director/system and contain a non-empty `verification_ref` or evidence reference. A terminal status alone is not sufficient proof.

## 3. Recovery classifications and retry safety

The existing native task recovery classifier in recovery.py is consumed as evidence, not reimplemented or mutated by the projection.

| Recovery classification | Evidence meaning | Retry / next action |
|---|---|---|
| not_started | Canonical approval exists and no start event exists | A new governed attempt may be considered only through normal approval/dispatch controls |
| not_stale | Attempt is within the configured observation window | Do not retry; continue observing |
| outcome_unknown | Start was recorded but no authoritative outcome proves what happened | Hold; no automatic retry or replay |
| completed_response_lost | Matching authoritative completion is already durable | Reconcile the existing result; never invoke the engine again |
| failed_reconsiderable | Authoritative evidence proves failure and no side effects remain | Return to review/approval; any future run needs fresh approval and a new attempt identity |

The classification outcome_unknown is the safe default for missing, stale, contradictory, malformed, truncated, cross-scope, or unattributable evidence. A timeout, lost response, process crash, elapsed lease, generic engine-health observation, or local cancellation request is not proof that remote work did not occur.

### Retry-safety invariants

- Never repeat an adapter call under the same attempt identity.
- Never automatically retry an outcome_unknown attempt.
- Never treat lease expiry as proof that an adapter was not dispatched.
- Never infer no-side-effects from a timeout, exception, connection loss, or local cancellation.
- A new attempt is distinct from replay and requires the existing authorization/approval boundary.
- Preserve successful partial contributions and their evidence when another task or agent fails.
- If the acknowledgement of a durable write is uncertain, read authoritative state before deciding what happened.
- If canonical evidence cannot be read completely, report uncertainty rather than manufacturing a terminal state.

### Terminal event attempt binding

The current event schema stores `attempt_id` in `task.started.payload`. Runtime `task.completed` and `task.failed` events bind to the attempt through the attempt-specific idempotency-key suffix and the matching correlation ID; they do not necessarily repeat `attempt_id` in their payload. The projection therefore requires the payload ID on the start event, accepts an absent terminal payload ID, and rejects a terminal payload ID that is present but conflicts. This matches the live runtime contract rather than a synthetic payload shape.

## 4. Worker-wave evidence

The existing worker-wave assessment vocabulary includes:

- outcome_unknown: at least one agent may have been dispatched or run without a proven terminal outcome. Hold.
- partial_not_dispatched: some agents completed/failed while reserved agents were not dispatched. Preserve completed contributions; review remaining work.
- not_dispatched: the evidence shows reserved work did not begin. This is not an automatic retry instruction.
- review_required: evidence is insufficient for a stronger classification. Keep under review.

The projection validates wave identity against the mission/workspace and validates an assessment against the matching wave. It does not call the store reconciliation RPC. Agent B retains ownership of durable wave claims, persistence, and reconciliation mechanics.

The live stale-wave assessor can report `partial_not_dispatched` while the parent wave still has status `running`: some agents may have completed/failed while other agents remain `reserved`. The projection treats that shape as UNESTABLISHED until the matching authoritative assessment is supplied; with a matching assessment it is DEGRADED, never retryable. A `running` wave with dispatching/running/outcome-unknown agents remains UNESTABLISHED.

## 5. Governance interaction

The projection may observe scoped facts such as approval expiry/revocation and uncertain in-flight cancellation. It reports uncertainty; it does not decide policy.

Agent E retains ownership of actor provenance, admission, approval, expiry, revocation, and governance policy. The projection must never approve, admit, authorize, cancel, retry, replay, or execute work.

The current `governance_observations` input is a provisional mapping envelope; no canonical typed/versioned governance-observation DTO was found in the live repository. These observations are advisory only and cannot prove current authorization or grant authority. Agent E must publish the scoped observation contract (including the relevant approval/authorization identity and freshness or policy-version provenance) before the projection can make stronger claims about governance state. Missing or adverse authorization evidence must remain fail-closed at the governed dispatch boundary.

### Collaboration answer-timeout semantics

If the recipient adapter may have been invoked but no durable answer/evidence acknowledgement exists, classify the attempt as `outcome_unknown` and the mission health as UNESTABLISHED; hold for authoritative reconciliation and never retry/replay automatically. A pending question by itself does not prove whether the adapter was invoked, so it cannot distinguish `not_started` from an uncertain side effect. The current `MissionOrchestrationRuntime.answer_engine_question()` path invokes the recipient adapter before appending answer/evidence events. The durable attempt-receipt work found on staging is wired to the legacy `api/routers/ai_chat.py` path, not this mission answer path. Agent C owns this classification/evidence rule; Agent B/D own the durable claim/receipt and collaboration mechanics.

## 6. Ownership boundaries

| Area | Owner | Agent C boundary |
|---|---|---|
| Health projection, recovery classifications, evidence requirements, retry-safety semantics, failure-injection matrix | Agent C | Own |
| Mission/task runtime, state machine, canonical stores, durable claims, event identity/idempotency, workspace hydration, worker-wave reconciliation mechanics | Agent B | Consume existing read-only interfaces; do not edit shared contracts |
| Collaboration behavior and collaboration integration tests | Agent D | Provide recovery semantics; do not take over collaboration runtime |
| Admission, actor provenance, approval, expiry, revocation | Agent E | Observe scoped uncertainty only |
| P0 verification and cross-agent integration coordination | Agent A | Record dependencies; do not claim P0 passed |

## 7. Failure-injection and regression matrix

The focused test module is tests/test_director_mission_health.py.

| Scenario | Expected result |
|---|---|
| All tasks verified with matching assignment/result and complete event evidence | HEALTHY |
| Assessed version differs from canonical snapshot version | UNESTABLISHED |
| Event history is truncated or declared incomplete | UNESTABLISHED |
| Canonical task status or assignment/result evidence is missing | UNESTABLISHED |
| Completed mission contains an unverified task | UNESTABLISHED |
| Event identity is duplicated with conflicting content | UNESTABLISHED |
| Event, wave, recovery assessment, or governance observation belongs to another workspace | UNESTABLISHED |
| Canonical mission is failed with no higher-priority uncertainty | FAILED |
| Known task failure/blocked/cancelled state in a partial mission | DEGRADED |
| Work remains executing or awaiting review | DEGRADED |
| Attempt outcome is unknown | UNESTABLISHED |
| Completion response was lost but durable completion exists | DEGRADED pending reconciliation; never retry |
| Worker wave or agent outcome is unknown | UNESTABLISHED |
| Worker wave has a known partial failure or reserved work | DEGRADED |
| Approval expiry/revocation or cancellation outcome is uncertain | UNESTABLISHED |
| Pending handoff/question or unresolved disagreement remains | UNESTABLISHED |
| No worker waves were observed and no other failure evidence exists | No failure is inferred from the empty collection |
| Same mission ID is presented with duplicate task IDs | UNESTABLISHED |

Additional runtime integration tests for interruption/restart, adapter dispatch, idempotent reconciliation, and cross-process task hydration remain with Agent B/Agent D and the P0 verification work. The pure projection tests do not prove those runtime behaviors.

## 8. Verification and release limitations

A source-level implementation or a passing pure-function test does not prove runtime integration, authoritative adapter reconciliation, production health, or Phase 4 completion. Report exact commands and outcomes. Distinguish code/test failures from CI runner/quota failures. Do not claim the P0 gate passed because this isolated slice was released.

No migration, production database mutation, provider replay, deployment, publishing action, or workflow/job mutation is part of this assignment.
