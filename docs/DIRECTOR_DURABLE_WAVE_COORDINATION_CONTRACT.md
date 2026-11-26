# Director Durable Worker-Wave Coordination Contract

**Status:** Implementation contract / review required  
**Branch:** `feat/director-durable-wave-coordination`  
**Authority:** Advisory-only worker execution; no external action authority.

## 1. Current gap

The worker-wave helper currently uses a process-local `asyncio.Lock`. That prevents overlapping calls only inside one process. It does not establish durable admission, idempotent replay, or restart recovery across multiple instances. Mission event versioning protects commits, but it is not a complete durable wave/run contract.

## 2. Goals and invariants

- One durable wave identity for each workspace + mission + caller-supplied idempotency key.
- Request fingerprint is immutable; identical replay returns a persisted outcome/receipt without re-dispatch, and a fingerprint mismatch is rejected.
- A single transactional admission operation locks the mission aggregate and validates the requested agent set, task scope, and capacity before recording the wave admission.
- Concurrent wave admission for the same mission is serialized at the database layer, including waves selecting different agents.
- Agent dispatch ownership and state must be durable and attempt-specific; a process-local lock is only an optimization.
- Restart recovery may assess and reconcile records but may not blindly re-run an adapter. If invocation outcome is uncertain, classify it as unknown and hold.
- workspace scope and persisted spawned-agent checks are enforced server-side.
- bounded concurrency, timeouts and agent/token ceilings are enforced server-side, not solely in the API process.
- unsupported database contracts or failed durable writes reject execution.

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
- workspace/mission/task/agent scope isolation.
- limits at boundary and exceeded.
- unavailable RPC/schema fails closed.

## 8. Sequence and release gates

1. Read-only schema/RPC compatibility verification against the active database.
2. Review this contract and canonicalization/fingerprint rules.
3. Design migration and transactional RPCs; inspect security and locking.
4. Implement repository/store/runtime integration.
5. Execute focused tests and full relevant test suite or CI; record results accurately.
6. Feature remains disabled until integration validation and rollout review.

No migration, production activation, merge, deploy, task approval, verification, publishing, KCPG, Action Kernel, or other external actions are part of the design contract.
