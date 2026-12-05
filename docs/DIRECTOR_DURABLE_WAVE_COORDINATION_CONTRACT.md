# Director Durable Worker-Wave Coordination Contract

**Status:** Implementation contract / review required  
**Branch:** `feat/director-durable-wave-coordination`  
**Authority:** Advisory-only worker execution; no external action authority.

## 1. Current gap

The worker-wave helper currently uses a process-local `asyncio.Lock`. That prevents overlapping calls only inside one process. It does not establish durable admission, idempotent replay, or restart recovery across multiple instances.

### Verified active-database findings (read-only inspection)

The active KDO production project was inspected read-only on 2026-11-26:
- Applied migrations include Director mission schema/runtime migrations 175–181, trigger hardening 183, task cancellation sync 184, and later admission/approval hardening migrations 188–190.
- `director_missions` is a versioned mission aggregate with `state_snapshot`, task IDs, status and phase.
- `director_mission_events` is append-only and has unique indexes on `(mission_id, idempotency_key)` and `(mission_id, sequence_number)`.
- `append_director_mission_event` locks the mission row using `SELECT ... FOR UPDATE`, checks idempotency fingerprint conflicts, and atomically appends an event while advancing the mission version/snapshot.
- `append_director_mission_event_with_task_sync` composes that event append with canonical task status synchronization in one transaction.
- `stage_director_mission_v2` creates the mission aggregate and its initial admission event.
- No dedicated durable worker-wave/run table or wave-admission/agent-claim RPC was found in the inspected mission schema.

**Important interpretation:** the existing mission row lock serializes mission-event commits. It does not reserve a wave across the external adapter-call interval, nor does it atomically claim a set of spawned agents. Event idempotency is not equivalent to worker-run idempotency: a replayed event response reports the mission's current version/status, not necessarily a complete immutable worker-wave result. A separate durable wave/run contract is therefore still required.

## 2. Goals and invariants

- One durable wave identity for each workspace + mission + caller-supplied idempotency key.
- Request fingerprint is immutable; identical replay returns a persisted outcome/receipt without re-dispatch, and a fingerprint mismatch is rejected.
- A single transactional admission operation locks the mission aggregate and validates the requested agent set, task scope, and capacity before recording the wave admission.
- Concurrent wave admission for the same mission is serialized at the database layer, including waves selecting different agents.
- Agent dispatch ownership and state must be durable and attempt-specific; a process-local lock is only an optimization.
- Restart recovery may assess and reconcile records but may not blindly re-run an adapter. If invocation outcome is uncertain, classify it as unknown and hold.
- Workspace scope and persisted spawned-agent checks are enforced server-side.
- Bounded concurrency, timeouts and agent/token ceilings are enforced server-side, not solely in the API process.
- Unsupported database contracts or failed durable writes reject execution.

## 3. Canonical identity and fingerprint

Wave request identity: `workspace_id + mission_id + wave_idempotency_key`.

Fingerprint (SHA-256 over canonical JSON, versioned): contract version, mission/workspace identity, sorted agent IDs, each agent's objective hash, bounded input hash, correlation ID, and selected execution limits. Input/objective hashes are persisted rather than unbounded raw request payloads where feasible. Normalize and document canonicalization before implementation.

The wave idempotency key must be bounded and unique within the mission. Agent-attempt keys are derived from durable wave ID and agent ID, not caller-controlled unbounded strings.

## 4. Durable data and atomic admission

Do not add an independent mutable orchestration state store. Prefer additive wave records associated with the existing `director_missions` aggregate and append-only event journal.

Proposed persisted run record fields (subject to schema review):
- wave/run ID, mission ID, workspace ID, idempotency key, request fingerprint, contract version
- state: `admitted`, `running`, `partial`, `completed`, `failed`, `cancel_requested`, `needs_reconciliation`
- bounded selected-agent metadata, result summaries/refs, stop reason
- timestamps, lease/heartbeat metadata and schema version

Admission RPC transaction:
1. lock mission row using `SELECT ... FOR UPDATE`;
2. verify scope, active mission state and persisted agent/task assignment;
3. verify existing key: same fingerprint yields replay receipt; different fingerprint rejects;
4. verify mission and wave ceilings against durable active/completed counts and budget;
5. create run record and sequenced journal admission event atomically.

Schema and RPC access must be service-role-only with fixed search_path, explicit validation, and no public/client role grants. All idempotency conflict paths must compare fingerprints and return a safe recorded receipt, not dispatch.

## 5. Dispatch and recovery

Admission alone does not guarantee adapter dispatch. Dispatch claims need durable attempt IDs and state, committed before invoking an adapter. Persist per-agent dispatch/receipt/outcome events.

Recovery is read-only assessment initially:
- terminal durable outcome: return recorded result;
- not dispatched with authoritative proof: may be considered for a new governed dispatch;
- dispatched but no authoritative terminal evidence: `outcome_unknown`, held for reconciliation;
- known failure with authoritative no-effect evidence: a new attempt may be considered under existing admission/authority constraints.

Timeout, cancellation, lost HTTP response or worker death alone do not prove no side effect. Do not automatic-retry unknown outcomes. Cancellation is persisted and bounded; it does not claim adapter cancellation succeeded unless the adapter confirms it.

## 6. Limits

Preserve established mission limits: at most 8 agents in total, 4 active concurrently, 3 per task, 12,000 estimated tokens and bounded adapter timeout. Validate limits within atomic admission/claim transactions and revalidate before dispatch. Do not enlarge these limits in this work.

## 7. Tests

- Same idempotency key and identical fingerprint: replay without adapter call.
- Same key with changed agent/objective/input/limit fingerprint: reject.
- Concurrent admission for same mission, including disjoint agent IDs: one bounded admission wins/serializes.
- Agent claim collision and partial wave failures.
- Crash windows between durable admission, dispatch claim, adapter invocation and result commit.
- Cancellation and timeout do not trigger unsafe replay.
- Restart reconciliation and lease expiration yield a recovery candidate, not automatic dispatch.
- Workspace/mission/task/agent scope isolation.
- Limits at boundary and exceeded.
- Unavailable RPC/schema fails closed.

## 8. Sequence and release gates

1. Read-only schema/RPC compatibility verification against the active database.
2. Review this contract and canonicalization/fingerprint rules.
3. Design migration and transactional RPCs; inspect security and locking.
4. Implement repository/store/runtime integration.
5. Execute focused tests and full relevant test suite or CI; record results accurately.
6. Feature remains disabled until integration validation and rollout review.

No migration, production activation, merge, deploy, task approval, verification, publishing, KCPG, Action Kernel, or other external actions are part of the design contract.


## 9. Current implementation draft (PR #411)

The feature branch now contains a first additive implementation draft:
- `director_worker_waves` stores durable wave identity, immutable request fingerprint, status, selected IDs, result summary and a three-minute recovery lease.
- `director_worker_wave_agents` stores per-agent reservation, persisted engine/capability assignment, objective/input hashes, attempt identity and dispatch/result status.
- `admit_director_worker_wave` locks the mission row, validates the workspace mission and persisted spawned-agent assignment, checks limits, handles same-key replay/fingerprint conflict, and reserves all selected agents atomically.
- A partial unique index permits only one active wave per mission across service instances.
- Claim, finish and finalize RPCs are service-role-only. Direct table access is read-only for service_role.
- The Python worker path uses durable admission and per-agent claims. A replay reads the persisted wave summary and returns its stored results without invoking adapters again.
- New-wave admission preflights canonical task dependencies. An existing idempotency key is looked up first, so replay still returns stored results if a dependency later regresses.
- Timeouts or lost result acknowledgements are left unresolved for reconciliation; they are not automatically retried.
- `assess_stale_worker_waves` is read-only. It classifies expired waves as `outcome_unknown`, `not_dispatched`, or `review_required` and explicitly never authorizes retry.

**Unvalidated draft:** SQL has not been applied to a disposable database, Python tests have not been executed, CI has not been verified, and production remains unchanged. In particular, crash-window tests, database concurrency tests and full restart reconciliation still need implementation and execution before rollout.
