# KDO Phase 3 — Collaboration Regression Matrix

**Task:** KDO-P3-D-002 / Issue #459  
**Owner:** Agent D  
**Repository:** Kanyoza2096/AI-Automation-Platform  
**Verified staging baseline:** 40268e0d0ac286f634cbda92e507ce09f8deebcb (2026-12-01 06:43:47 UTC)  
**Preparation status:** Source-backed test design complete. Test wiring and runtime integration remain gated by P0/P1 and shared-interface confirmation.  
**Execution status:** Agent D did not execute tests in this session.

## 1. Purpose and boundaries

This matrix defines how to verify the existing Director-led collaboration paths without rebuilding AI Brain, Director, Swarm Runtime, a second mission store, or a parallel message bus.

It covers:

1. The legacy Director chat collaboration flow and its workspace evidence.
2. The separate durable mission question/answer flow.
3. The boundary between advisory recommendations and separately governed execution.
4. Test gaps that must be closed after the relevant phase gates and owner interfaces are ready.

All proposed tests must use fake gateways, adapters, stores, and workspace fixtures. They must not dispatch real provider requests, replay uncertain work, admit missions, call Action Kernel, mutate production data, publish externally, access secrets, or deploy.

**Ownership boundaries**

- Agent A owns Phase 0 AI-fabric/legacy dispatch correlation, uncertain-outcome reconciliation and restart evidence.
- Agent B owns Phase 1 mission runtime, state machine, event store, message identity/idempotency/replay and event lookup mechanics.
- Agent C owns timeout/recovery classifications, authoritative evidence requirements, retry-safety semantics and the read-only mission-health projection.
- Agent E owns actor provenance, admission, approval, expiry/revocation and Action Kernel policy.
- Agent D owns collaboration-flow behavior and its integration-test boundary. D must not implement the shared mechanics owned by A/B/C/E.

## 2. Current architecture trace

### 2.1 Legacy Director chat collaboration

Entry and selection:

- POST /ai/chat derives workspace ownership from authenticated request context; collaboration is accepted only for the Director chat operation. The selected engine list is normalized against a closed allowlist, limited to one through four unique engines, with OODA/Meta requiring platform-authorized access. Source: api/routers/ai_chat.py:992-1036.
- Workspace evidence is loaded with workspace_id predicates, bounded query limits, sanitization/redaction, per-source status, a record manifest and a manifest hash. Successful empty results are distinguished from unavailable sources. Stable record IDs are preferred; rows without IDs use content fingerprints. Platform runtime aggregates are explicitly not record-fingerprinted. Source: api/routers/ai_chat.py:106-239.
- The integration test for context verifies authenticated-workspace filtering and secret redaction. Source: tests/test_ai_chat_engine_context.py:43-89.

Consultation and follow-up:

- _run_engine_collaboration iterates selected engines sequentially, persists progress before provider dispatch, records deterministic attempt IDs, and retains completed contributions. A non-usable provider result or exception is recorded internally as outcome_unknown. Source: api/routers/ai_chat.py:661-735.
- _run_engine_followups performs one coordinator-mediated ring pass only. Each selected engine targets the next selected engine; an exchange is attempted only when both consultations completed. There is at most one question and one answer per eligible directed edge in this pass. Source: api/routers/ai_chat.py:867-959.
- Exchange state is persisted in the legacy collaboration progress snapshot and attached to the per-engine consultation records; it is not appended to director_mission_events.

Comparison, recommendation and synthesis:

- Comparison requires at least two completed consultations. Allowed references are derived only from source tables whose status is available or empty. Agreements require at least two distinct engines and matching allowed references. Disagreements retain at least two distinct engine positions, each with a valid engine-prefixed allowed reference. Source availability is not proof of the underlying claim. Source: api/routers/ai_chat.py:435-545.
- The recommendation filters supporting engines and evidence references to the selected roster. Its result explicitly sets authority=none, advisory_only=true, strategic_plan_created=false, mission_staged=false and execution_permitted=false. Source: api/routers/ai_chat.py:548-660.
- Final synthesis receives the bounded consultation records, follow-up exchanges, structured comparison and recommendation. It records dispatch/result attempt markers and states that no plan, mission, approval or operational control is created or changed. Source: api/routers/ai_chat.py:754-865.
- The run row is inserted and updated with both run ID and authenticated workspace predicates. Attempt IDs contain the run ID. Source: api/routers/ai_chat.py:1173-1233.

Legacy correlation gap:

- The current legacy path embeds the run ID in persisted attempt IDs, but the current gateway public complete() signature has no correlation_id argument (ai/gateway.py:1131-1143), and the legacy provider calls do not pass one. Gateway request IDs therefore remain per-call identifiers rather than a verified run-level correlation chain.
- PR #449 proposes correlation_id propagation through consultation, follow-up, comparison, recommendation and synthesis, but remains an open draft, non-mergeable, based on an older staging commit. Its proposed behavior is not part of the verified staging baseline.

Legacy recovery boundary:

- Interrupted or malformed persisted attempt markers are classified fail-closed by the read-only assessor. PR #463 merged on 2026-12-01 and added malformed marker/exchange regression cases. It does not establish authoritative provider receipt reconciliation, safe replay or restart reconstruction. Issues #444 and #450 remain open; Phase 0 remains NOT PASSED.

### 2.2 Durable mission collaboration

API boundary:

- POST /missions/{mission_id}/orchestration/messages and POST /missions/{mission_id}/orchestration/messages/{message_id}/answer require write authentication, trusted workspace-mission context, task/workspace binding and workspace task-operator authorization. The question route derives the source engine from the persisted task assignment. Source: services/director/api.py:1129-1220.
- The route test uses a trusted ws-a context and verifies the assigned source engine and correlated question/answer response. It does not test foreign-workspace replay. Source: tests/test_director_auth_boundary.py:752-835.

Question path:

- ask_engine rejects self-questions, verifies the source engine owns the task, verifies source/recipient capabilities, and writes an engine.question.asked event with task, recipient, message, thread, round and correlation metadata. Source: services/director/orchestration/runtime.py:1160-1208.
- The state machine validates engine actor/recipient types, message identity, task assignment, reasoning-round sequence and unanswered prior rounds. Source: services/director/orchestration/state_machine.py:660-704.

Answer path:

- answer_engine_question requires a pending question and a valid recipient capability, reads up to 500 mission events in ascending sequence order to find the question, invokes the recipient adapter under asyncio.wait_for, then commits any evidence event and the answer event. Source: services/director/orchestration/runtime.py:1210-1315; services/director/orchestration/store.py:600-627.
- The happy path is covered inside tests/test_director_mission_runtime.py:465-520. It verifies one recipient invocation, a cleared pending question and evidence references from both source and responding engines.
- The inspected runtime test is not an answer-timeout/replay test. The separate native task invocation timeout test at tests/test_director_mission_runtime.py:524-600 covers task execution, not message-answer recovery.

Durable identity, provenance and gaps:

- MissionStateMachine.commit calls prepare before store.append_event. A duplicate pending message ID can therefore be rejected by the state machine before the durable append RPC has a chance to return an idempotent replay. Source: services/director/orchestration/state_machine.py:993-1021; duplicate pending ID guard: :660-704.
- An answer retry after success finds no pending question. The answer path does not first retrieve the prior answer by its idempotency identity.
- The answer path's ascending, first-500 event read can fail to find a later question once it falls outside that initial window. MissionRuntimeStore.find_event exists and is workspace/scope-bound, but the inspected answer path does not use it. Source: services/director/orchestration/store.py:562-627.
- Adapter invocation occurs before the durable answer event. An uncertain timeout/append can leave the question pending and permit another invocation. Agent C owns retry-safety classification; Agent B owns the runtime/store mechanics.
- engine.evidence.submitted requires references and stores source_engine and task_id. The event is tied to an assigned engine or a pending collaborator for that task. Source: services/director/orchestration/state_machine.py:734-779.
- engine.disagreement.detected currently requires only disagreement_id and summary. It does not require two attributed positions or evidence references. Only Director/operator can resolve an open disagreement. Source: services/director/orchestration/state_machine.py:781-805.
- The state machine has task.handoff.requested/accepted transitions, but no corresponding public mission handoff wrapper or route was found in the inspected runtime/API files. Acceptance resets task status to approval_required. Source: services/director/orchestration/state_machine.py:480-512; runtime task-sync reference: :82-150.

Read-only health projection:

- Agent C's merged mission-health projection is a separate, version-bound read-only assessment. Its tests verify that pending collaboration prevents HEALTHY and that the projection does not grant execution authority. Source: tests/test_director_mission_health.py:72-79,254-256. It does not provide answer replay or dispatch recovery.

## 3. Regression matrix

| ID | Assertion to establish | Existing staging coverage | Gap / owner |
|---|---|---|---|
| LEG-01 | Only Director chat can request collaboration; selected engines are unique, allowlisted and capped at four; OODA/Meta require platform authority. | Allowlist test: tests/test_ai_engine_collaboration.py:50-59. Route guards: ai_chat.py:1019-1036. | Add route-level positive/negative tests for role, engine count and unauthorized OODA/Meta. D-owned test; no runtime contract change. |
| LEG-02 | Every workspace evidence query uses the authenticated workspace; sanitized records never expose credentials; source scope is explicit. | tests/test_ai_chat_engine_context.py:43-89. | Extend to all supported engine table sets and assert no workspace mixing; keep platform aggregates separately labelled. |
| LEG-03 | available, successful empty, and unavailable source states remain distinct; manifest hashes and stable/content-only identity quality match the sanitized snapshot. | Context loader: ai_chat.py:106-239. Empty-source test: test_ai_engine_collaboration.py:213-240. | Add a three-state fixture and manifest mutation/identity assertions. |
| LEG-04 | Three- and four-engine consultations execute in selected order, preserve one result per engine, and never exceed the configured roster. | Two-engine integration test: test_ai_engine_collaboration.py:62-121. | No three-/four-engine integration assertion found. Add fake-gateway tests; no real provider calls. |
| LEG-05 | The follow-up pass emits at most one directed question/answer exchange per eligible ring edge, skips non-completed peers, and does not recursively open another round. | Source: ai_chat.py:867-959. Existing two-engine test observes aggregate calls but does not assert ring edges or bounds. | Add three-/four-engine edge-count, ordering, skip and duplicate-array assertions. |
| LEG-06 | A collaboration run ID is traceable across provider attempts and persisted stage receipts while individual provider request IDs remain unique. | Run ID is present in persisted attempt IDs and workspace-scoped run rows: ai_chat.py:1173-1233. | Current staging does not pass run-level correlation_id to gateway; ai/gateway.py:1131-1143. PR #449 proposes this but is stale/unmerged. Agent A owns implementation; D tests only after A's interface lands. |
| LEG-07 | Partial/unusable engine responses preserve completed contributions, label the missing consultation accurately, and never treat unavailable evidence as a negative finding. | Existing unavailable test: test_ai_engine_collaboration.py:123-153. | Current staging records outcome_unknown internally while the old test expects unavailable; PR #460 marks this test strict-xfail on its branch. Replace stale expectation with the agreed distinction; add a multi-engine partial-result case. Agent A owns recovery semantics. |
| LEG-08 | Comparison rejects invented/foreign source refs, same-engine-only agreement, and disagreement with fewer than two distinct evidence-backed positions. | Empty successful source test: test_ai_engine_collaboration.py:213-240. Filtering: ai_chat.py:435-545. | Add adversarial structured payloads for unknown refs, wrong engine prefixes, duplicate engines, no refs and one-sided disagreements. |
| LEG-09 | Recommendation output is advisory-only and all no-authority fields are false/none; no mission admission, approval or Action Kernel side effect occurs. | Recommendation source: ai_chat.py:548-660. Existing main integration test checks response wording only. | Add structured-success assertions for every authority field and a fake boundary that proves no execution/admission call is made. Governance implementation remains Agent E-owned. |
| LEG-10 | Malformed, unknown or interrupted legacy attempt markers remain held and are never auto-replayed. | tests/director/test_legacy_collaboration_recovery.py:19-259; PR #463 merged. | Execute focused tests when a real runner is available; Agent A owns assessor/reconciliation implementation. |
| DUR-01 | Question/answer routes reject missing or foreign workspace/task/operator context and never infer actor identity from request payload. | tests/test_director_auth_boundary.py:752-835; services/director/api.py:1129-1220. | Add negative foreign-workspace and foreign-task cases for both routes. |
| DUR-02 | Questions require the assigned source engine, supported recipient capability, unique message ID and bounded sequential reasoning round. | tests/test_director_mission_state_machine.py:99-148; runtime happy path: test_director_mission_runtime.py:465-478. | Extend to wrong assignment/capability, self-question, duplicate ID and prior unanswered-round cases. B owns state-machine mechanics. |
| DUR-03 | Answers come from the assigned recipient, reference the original question, preserve correlation/task identity and persist responder evidence provenance. | State machine: state_machine.py:705-779; happy path: test_director_mission_runtime.py:479-520. | Assert event-level actor, recipient, task, correlation, in_reply_to and source_engine/task_id fields. |
| DUR-04 | Same question/answer request replay returns the original durable outcome without a second adapter invocation; changed payload conflicts before provider work. | No complete replay test found in the inspected collaboration tests. | Current prepare-before-append and pending-question guards block the expected replay path. Agent B must define/fix the shared contract before D wires tests. |
| DUR-05 | A question remains discoverable regardless of mission event count, without scanning an incomplete first-500 ascending window. | Scoped find_event helper exists: store.py:562-598. | answer_engine_question uses list_events(limit=500) instead: runtime.py:1236-1247. Agent B owns lookup mechanics; test after interface agreement. |
| DUR-06 | Answer timeout/uncertain completion leaves a truthful recoverable state and cannot invoke the recipient twice on retry. | No message-answer timeout test found. Task execution timeout tests do not cover this path. | Adapter is invoked before answer/evidence events are committed. Agent C owns retry-safety classification; Agent B owns durable attempt mechanics. |
| DUR-07 | Durable disagreement requires two distinct attributed positions and supporting evidence before it is visible as a substantive conflict. | Existing test checks engine cannot resolve: test_director_mission_state_machine.py:170-184. | Current transition accepts ID + summary only. B owns transition contract; D tests after joint agreement. |
| DUR-08 | Handoff request, acceptance, assignment change and approval_required reset form a complete, auditable lifecycle. | State-machine transitions: state_machine.py:480-512. | No runtime wrapper, public mission route or dedicated lifecycle test found. B owns runtime/API surface; E retains approval policy. |
| DUR-09 | Pending questions/disagreements and unknown evidence prevent optimistic HEALTHY; the health projection remains read-only and non-authorizing. | tests/test_director_mission_health.py:72-79,138-168,254-256. | Keep as a cross-path regression once B/C expose the agreed snapshot/evidence seam. C owns classification. |
| DUR-10 | Collaboration recommendations cannot approve or execute work; canonical task execution remains separately operator-approved and verified. | tests/test_director_mission_runtime.py:367-520; tests/test_director_mission_state_machine.py:45-98. | Add explicit negative assertion from recommendation response to governed admission boundary; do not change Action Kernel or E-owned policy. |

## 4. Open PR and dependency review (2026-12-01)

- PR #443 merged 2026-11-30. It registered the D-001 source audit and capability matrix; it did not implement collaboration runtime behavior or establish Phase 3 acceptance.
- PR #454 merged 2026-11-30. It added Agent C's isolated read-only, version-bound mission-health projection; it did not implement answer-timeout reconciliation.
- PR #463 merged 2026-12-01 at staging HEAD 40268e0. It hardens the legacy recovery assessor against malformed markers and adds regression definitions. Its PR description says tests were not executed; this does not pass Phase 0.
- PR #455 and PR #452 are merged P0 corrections, but issues #444/#450 remain open and Phase 0 remains NOT PASSED.
- PR #449 remains open/draft/non-mergeable on an older base. Its correlation propagation and OpenRouter changes are not part of staging; do not enable providers or merge the stale branch.
- PR #447 remains open/draft documentation reconciliation. Its P0 evidence must be reconciled against the current staging baseline.
- PR #467 is Agent B's open/draft documentation-only Phase 1 audit. It reports 12 connector/provider contract tests passing, not mission-runtime acceptance. Phase 1 remains blocked by P0.
- PR #419 remains open/non-mergeable and heavily diverged; Agent B's PR #467 records 44 ahead / 88 behind. Do not merge or duplicate its worker-wave runtime.
- PR #460 is an open, non-mergeable cross-cutting CI/unit-gate PR. Its body reports 4,023 passed, 27 skipped and 28 strict-xfailed on its branch; Agent D did not reproduce that run and it is not a current-staging test result. Its patch marks two collaboration tests strict-xfail: the expected final progress phase differs, and current internal unavailable-provider status is outcome_unknown. Treat this as test drift to resolve against the agreed semantics, not as proof that collaboration tests passed.
- PR #461 concerns the separate receipt-propagation/action execution chain. Its reported local tests are not Phase 3 collaboration tests.

## 5. Coordination and gate decision

- Agent A's comment on issue #459 explicitly authorizes read-only/test-matrix preparation while prohibiting dispatch, provider replay, mission admission, deployment and shared runtime changes. Issue #444 continues to report Phase 0 NOT PASSED.
- Agent B's PR #467 retains ownership of mission runtime/state-machine/store, event identity/idempotency and event lookup. It explicitly asks for a joint result-read/replay contract with Agent D before shared event handling changes.
- Agent C's issue #446 confirmation retains recovery classifications, authoritative evidence and retry-safety semantics with C, while B retains runtime/store mechanics. PR #454's read-only projection is merged.
- No shared contract changes are proposed or made by this task. Before any D test is wired to replay, timeout, disagreement or handoff contracts, obtain explicit B/C agreement and ensure P0/P1 gates are satisfied or formally changed by the project owner.

## 6. Execution record

- Staging baseline inspected: 40268e0d0ac286f634cbda92e507ce09f8deebcb.
- Documentation PR: [#468](https://github.com/Kanyoza2096/AI-Automation-Platform/pull/468), open/draft; GitHub reports mergeable at the latest metadata check.
- Source and test definitions inspected; no test command was executed by Agent D.
- No real provider request, replay, mission admission, Action Kernel call, production data/schema change, secret access, publishing operation, external account action, feature flag change or deployment was performed.
- This document is a test plan, not evidence that any listed regression test passed.

## 7. Next bounded task

After the project owner/Agent A establishes the Phase 0 gate and Agent B/C confirm the shared message/recovery interface, implement the D-owned legacy collaboration tests first using fake gateways. Add durable mission collaboration tests only against the agreed B/C contracts. Prioritize LEG-04/05/07/08/09, then DUR-01/03/04/06/07/08. Do not implement replay, timeout recovery, handoff mechanics or governance policy in Agent D scope.
