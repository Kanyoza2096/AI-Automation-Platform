# Persistent Director Supervisory State — Data and Checkpoint Contract

**Programme:** KDO-DS-001 — Persistent Director & Ambient Supervision  
**Session:** 5 of 20 — Persistent supervisory state  
**Status:** Design contract with a partial implementation addendum in PR #500; migration 197 remains unapplied and the runtime flag remains off  
**Primary source-review baseline:** `8683306938422380397e9d3f7bb0209e7b2474ce` (current staging after durable collaboration receipt recovery merge)  
**Current implementation branch:** `feat/persistent-director-supervision-refresh-staging`  
**Depends on:** Sessions 2–4 contracts

## 1. Objective and scope

Define the minimum durable, workspace-isolated supervisory state required for Director to resume observation and assessment after process restarts without duplicating cycles, losing evidence, or confusing recommendations with admitted missions.

This session defines logical records, identity, versioning, checkpoint, retention, provenance, read/write boundaries and acceptance tests. It does not create a database schema or runtime implementation.

**Implementation status update — 2026-12-03:** Backend PR #500 now contains the private schema/RPC implementation, authenticated read/reconciliation API, restart fencing and a bounded platform-only cycle call inside the existing `Director._main_loop`. The call is gated by `KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED` and remains off by default. It does not enumerate or schedule workspace supervisors. All mutating supervisor RPCs are single-attempt and time-bounded; ambiguous outcomes remain unknown rather than being retried. Migration 197 has not been applied to live KDO. The read-only Command Center panel is in separate draft frontend PR #175 and is not merged or deployed.

The supervisory state is a distinct domain from:
- `platform_state_snapshots` — canonical platform health projection;
- `director_missions` and `director_mission_events` — canonical admitted mission aggregate and event journal;
- `director_collaboration_runs` — legacy collaboration progress;
- `events` / `SharedEventBus` — event transport and delivery;
- `integration_evidence` — tenant integration evidence;
- `director_tasks` and worker-wave records — task and worker lifecycle.

Do not repurpose any of those as a general supervisory aggregate. Reuse their proven patterns only after their own correctness gates are accepted.

## 2. Scope and identity

Every durable supervisory record is keyed by an explicit scope tuple:

```
(scope_type, scope_id, supervisor_id)
```

Allowed scope variants:
- Platform: `scope_type="platform"`, `scope_id="platform"`.
- Workspace: `scope_type="workspace"`, `scope_id={canonical authenticated workspace ID}`.

A workspace supervisor may read and write only its exact workspace partition. Platform state is not inherited into a workspace partition, and a workspace record is never promoted to platform scope. Cross-workspace aggregation requires a separate explicit policy and a privacy-reviewed projection; it is outside this session.

Identity fields remain distinct:
- `supervisor_id`: stable logical supervisor identity, not a process/instance ID.
- `writer_instance_id`: ephemeral service instance identity for lease/fencing diagnostics.
- `actor_principal`: authenticated human/service requester, where applicable.
- `producer_principal`: trusted component that produced an observation.
- `policy_version`: immutable policy revision applied to the cycle.

Never use a display name, chat text, model output, source label or caller-provided workspace ID as an authority-bearing identity.

## 3. Logical record model

These are logical records, not a migration prescription. A later schema design must choose normalized tables or another transactional representation while preserving the same constraints.

### 3.1 Supervisor aggregate

One current aggregate per scope and supervisor:

| Field | Meaning |
|---|---|
| `supervisor_id` | Stable logical supervisor key |
| `scope_type`, `scope_id` | Exact scope partition |
| `status` | `active`, `paused`, `disabled`, `needs_reconciliation` |
| `version` | Monotonic aggregate version, incremented on every accepted state transition |
| `policy_version` | Version of active supervisory policy |
| `last_committed_cycle_id` | Last fully committed cycle identity |
| `last_observation_cursor` | Per-source cursor vector, not a single opaque global offset |
| `last_observed_at` | Latest source time considered; separate from commit time |
| `last_committed_at` | Durable commit timestamp |
| `next_due_at` | Scheduling hint only; not a lease or execution command |
| `checkpoint_ref` | Reference to immutable checkpoint content |
| `created_at`, `updated_at` | Durable timestamps |

The aggregate is a compact current-state pointer. It must not contain unbounded event history, raw provider payloads, prompts or secrets.

### 3.2 Observation receipt

An immutable receipt for every observation accepted or explicitly rejected by the normalizer:

- deterministic `observation_id`;
- exact scope and source type/ID;
- source version/revision and original `observed_at`;
- adapter `read_at`;
- source/read status and completeness;
- producer identity and verification result;
- actor identity when available;
- evidence references, hashes and correlation IDs;
- schema/normalizer version;
- validation outcome and bounded reason codes.

A receipt records what was observed and how it was validated; it does not assert that the source's claim is true beyond its evidence contract. Rejected records may be represented in a bounded quarantine ledger without allowing them into eligible trigger evaluation.

### 3.3 Cycle record

A durable unit of one bounded observation/assessment pass:

- cycle ID and deterministic idempotency key;
- scope, supervisor ID and expected aggregate version;
- source cursor vector at cycle start and end;
- policy and normalizer versions;
- lifecycle status: `prepared`, `observing`, `assessing`, `committing`, `completed`, `partial`, `failed`, `outcome_unknown`, `abandoned`;
- bounded observation/trigger/assessment counts;
- resource budget reservation and actual usage;
- start, heartbeat and terminal timestamps;
- result/checkpoint reference and reason codes.

A cycle is not a mission. It cannot contain a task dispatch command or imply execution authority.

### 3.4 Checkpoint

An immutable, versioned recovery point that references:
- supervisor aggregate version;
- completed cycle ID;
- source cursor vector;
- observation receipt IDs or bounded receipt range references;
- open trigger IDs and versions;
- in-progress assessment IDs and statuses;
- policy/normalizer/schema versions;
- evidence-set digest;
- checkpoint creation time and writer identity.

Checkpoint payloads must be bounded and schema-versioned. Large evidence bodies remain in their authoritative source stores; checkpoints contain references and hashes only.

### 3.5 Assessment and recommendation references

Assessment records retain:
- assessment ID, cycle ID, exact scope;
- input observation/trigger IDs and evidence-set digest;
- reasoning engine/model/version metadata;
- structured result status: `available`, `partial`, `unavailable`, `failed`;
- explicit unknowns, contradictions and limitations;
- confidence with evidence basis;
- recommendation reference and expiry.

A recommendation is immutable and advisory. If later linked to a strategic plan or mission proposal, store the exact reference and state. Do not mutate a recommendation into an admitted mission; admission remains a distinct canonical operation.

### 3.6 Outcome reference

Outcome references may point to canonical mission/task IDs and verified result evidence. They must retain:
- exact scope;
- mission/task identity and version;
- terminal status;
- verification evidence references;
- outcome verification timestamp;
- learning eligibility decision and policy version.

An unverified or partial mission result cannot be recorded as a successful organisational outcome.


## 3.7 Storage boundary reconciled against existing staging schema

The source review of staging migrations 166, 176, 181 and 157 establishes these constraints:

- `platform_state_snapshots` is a bounded readiness projection. Migration 166 allows platform/workspace keys at the database constraint/RPC level, but the active `PlatformStatePublisher.publish()` intentionally accepts only `platform/platform`. It is not the Director supervisor's tenant memory or checkpoint store.
- `director_missions` is a mission aggregate with a required strategic-plan foreign key, mission lifecycle statuses/phases, task IDs and a matching append-only event journal. Its event sequence is coupled to mission version. A supervisor cycle is not a mission, so storing cycles in mission rows/events would corrupt domain semantics and create false mission/admission meaning.
- `director_mission_events` is append-only and uses a mission-specific event schema, sequence and idempotency identity. Do not attach non-mission supervisor observations to it.
- `director_collaboration_runs` is legacy workspace collaboration state with a separate lifecycle and a finalization immutability guard. It is not a generic supervisory ledger.
- Existing mission writes use narrow service-role-only RPCs and atomic version/event/task updates. This is a useful security/transaction pattern to evaluate, not a reusable RPC for supervisor state.
- Platform snapshot notification is emitted after the snapshot CAS commit and is explicitly best-effort; it is not a transactional outbox. Do not claim an existing general-purpose durable outbox has been proven by this audit.

**Resulting storage recommendation:** if implementation is later approved, use a minimal supervisor aggregate/checkpoint pointer plus append-only cycle/transition ledger, with immutable observation/evidence references only where needed for audit/recovery. Avoid a separate persisted row for every read poll if the source cursor and checkpoint can prove what was considered. Quarantine storage should be bounded and governed by explicit retention. The precise normalized table count is a schema-review decision, not fixed by this logical contract.

**Notification is optional for the first implementation.** The authoritative aggregate can be reloaded by scope/version on bounded polling or an existing best-effort revision hint. If reliable push delivery is later required, introduce a transactional outbox in the same commit as the state transition; do not treat the existing event bus or post-commit platform notification as an outbox.

## 4. Atomicity and versioning

A future write path must commit a logically consistent transition atomically:

1. Verify exact scope and trusted writer context.
2. Verify expected aggregate version and policy version.
3. Validate source cursor monotonicity and cycle idempotency.
4. Append immutable receipts/transition records.
5. Persist checkpoint content or its immutable reference.
6. Advance the aggregate version and cursor vector.
7. If reliable push notification is enabled, persist an outbox record in the same transaction. The initial implementation may omit push and rely on canonical aggregate reload/polling.

If any required write fails, the aggregate must not advance. No success-shaped response may be returned after partial persistence.

Required concurrency semantics:
- Compare-and-swap on aggregate version.
- A unique idempotency key for each cycle within exact scope.
- Same key + same request fingerprint returns the prior durable cycle receipt.
- Same key + different fingerprint returns a conflict; no overwrite.
- A cycle commit is all-or-nothing for aggregate pointer, checkpoint reference and required immutable ledger records; an outbox joins that transaction only when reliable push is part of the approved design.
- If an outbox is used, notification delivery occurs only after the durable transaction commits; the outbox is authoritative for delivery recovery. Without an outbox, notifications are best-effort hints and readers must reload canonical state.
- Timestamps and cursors advance monotonically; late observations may be retained but cannot roll back a committed cursor.

Do not rely on a process-local lock, in-memory map, queue order, event ID alone or an HTTP 200 response as proof of durable commit.

## 5. Checkpoint and restart semantics

A checkpoint means the supervisor can resume from a known committed boundary; it does not mean every source is current or every in-progress action is safe to repeat.

On restart:
1. Load the exact scope aggregate and its latest committed checkpoint.
2. Verify schema, policy, checkpoint digest, aggregate version and scope identity.
3. Rehydrate only committed receipts and references.
4. Reconcile source cursors independently per adapter; never assume all sources share one ordering.
5. Mark any cycle without a committed terminal receipt as `outcome_unknown` or `needs_reconciliation` until its durable state is inspected.
6. Do not repeat provider calls, mission admission, agent dispatch, publish, payment, deployment, or other external side effects as a recovery shortcut.
7. Start a new cycle only after ownership, freshness, policy, resource budget and idempotency gates pass.

If checkpoint content is missing, corrupt, from a future schema, scope-mismatched or digest-invalid, fail closed and retain the last known valid checkpoint. Do not rebuild state from model memory or event notifications alone.

## 6. Provenance and trust

Persist both source evidence and the verification result used at ingestion time:
- producer ID/class and verification mechanism/version;
- key ID or capability reference where applicable, never private key material;
- event ID/name and payload digest;
- receipt IDs/hashes and scope bindings;
- actor principal separately from producer principal;
- source observation timestamp and freshness decision;
- verifier policy version and revocation result.

Verification is not permanent freshness. On each assessment, re-evaluate evidence age, key revocation/retention policy, schema support and scope. Historical authenticity may remain valid while the observation is too stale for current trigger evaluation.

Platform State is trusted through the canonical platform snapshot store and its owner/evidence contract; it is not signed by the tenant Facebook key. Tenant Facebook health is eligible only through the producer-specific signed event and exact receipt binding described in Session 4. Other producers remain untrusted for autonomous supervisory decisions until their own source-specific contracts are established.

## 7. Retention, privacy and boundedness

- Retain minimal metadata and evidence references; do not duplicate source payloads.
- Define separate retention periods for aggregates, cycles, receipts, checkpoints, quarantined records and audit evidence.
- Never delete evidence still referenced by an open trigger, assessment, recommendation or outcome.
- Expiry is not resolution; retention deletion is not proof of recovery.
- Support explicit workspace deletion/retention policy without cross-workspace leakage.
- Bound checkpoint size, receipts per cycle, open triggers, assessment history and diagnostics.
- Avoid storing prompts, secrets, tokens, full social-account records, message bodies or personal data in supervisory state.
- Record redacted reason codes rather than raw exception text.

## 8. Notification and read model

Notifications are hints, not authoritative state. A consumer receiving a supervisor-state notification must reload the canonical aggregate by exact scope and version.

The future API read model should expose:
- scope and supervisor identity;
- lifecycle state and aggregate version;
- last completed cycle and last observation time;
- freshness and completeness per source;
- checkpoint version/time;
- counts of open triggers and assessments by status;
- pending recommendation references;
- explicit blocked/unknown reasons.

It must not expose another workspace's records, private event payloads, secrets or unbounded internal reasoning. UI status must distinguish current, stale, partial, unavailable and unknown. A zero count is valid only after a successful scoped query.

## 9. Prohibited shortcuts

- No single global row that mixes platform and all workspaces.
- No workspace ID inferred from source event payload or model response.
- No direct writes to platform health or mission tables to simulate supervisor state.
- No mutable checkpoint overwritten in place without version/digest history.
- No event notification treated as a durable commit.
- No model-generated claim used as provenance or verification.
- No automatic mission admission from an assessment.
- No automatic retries/replays of uncertain external work.
- No cross-instance guarantees based only on asyncio locks/semaphores.
- No schema or runtime activation while prerequisite gates remain open.

## 10. Proposed test matrix

These are acceptance requirements; none are claimed executed.

| ID | Scenario | Expected |
|---|---|---|
| PS-01 | Workspace A reads its aggregate | Only workspace A rows returned |
| PS-02 | Workspace A requests workspace B scope | Denied; no B metadata disclosed |
| PS-03 | Platform scope read | Only platform/platform aggregate returned |
| PS-04 | Aggregate version CAS succeeds | Exactly one next version committed |
| PS-05 | Stale expected version | Conflict; no partial writes |
| PS-06 | Same cycle key and same fingerprint | Prior durable receipt returned |
| PS-07 | Same cycle key and different fingerprint | Conflict; original record preserved |
| PS-08 | Receipt append fails before aggregate update | No aggregate/checkpoint advancement |
| PS-09 | Checkpoint persist fails | Cycle not reported completed |
| PS-10 | Outbox write fails | Transaction rolls back aggregate transition |
| PS-11 | Notification delivery fails after commit | Outbox retries; state remains committed |
| PS-12 | Crash before cycle commit | Restart sees incomplete/unknown cycle; no side-effect replay |
| PS-13 | Crash after commit before notification | Reload/outbox safely reconstructs current state |
| PS-14 | Checkpoint digest mismatch | Fail closed; last valid checkpoint retained |
| PS-15 | Unsupported checkpoint schema | Fail closed; migration/review required |
| PS-16 | Cursor moves backwards | Reject cursor regression; preserve late evidence separately |
| PS-17 | Authentic but stale Facebook event | Preserve authenticity; mark stale and ineligible |
| PS-18 | Unsigned source label claims trusted producer | Unverified/quarantined |
| PS-19 | Recommendation links to mission proposal | Advisory reference only; no admission/dispatch |
| PS-20 | Any state cycle runs | No provider call, mission admission, dispatch, publish or external side effect |

## 11. Dependencies and implementation gate

Implementation remains blocked until all of the following have independently accepted evidence. The subsequent staging commit `d1ce37e3fe0f63fcee09376d67a9d807a37dc014` adds bounded correlation propagation/provider-attempt logging and structured collaboration correlation. This is a useful P0 traceability increment, but it does not establish restart-safe uncertain-dispatch reconciliation, persisted result recovery or UI consistency, so P0 remains open:

- P0 (#444): persisted uncertain-dispatch recovery, restart/idempotency and result/UI consistency with focused tests.
- P1 (#467): canonical workspace hydration, dependency durability, request fingerprint/replay semantics and worker-wave reconciliation/capacity contracts.
- P4: recovery lifecycle, lease ownership, partial outcomes and cancellation/reconciliation semantics accepted with tests.
- P6 (#456): shared governed Action Kernel approval validation and negative adapter tests accepted.
- Session 4: actual production source configuration, Facebook public-key verifier/receipt read path and platform snapshot availability verified without enabling new behavior.
- Schema owner review: least-privilege RLS/GRANT, indexes, immutable history, CAS/RPC security-definer review, retention and rollback plan.
- Test plan: adversarial tenant-isolation, concurrency, crash-point, duplicate-delivery and no-side-effect tests executable against an isolated database.

No production schema change, service-role grant, secret/flag change, database mutation or deployment is authorized by this design.

## 12. Session 5 exit criteria

- [x] Define explicit platform/workspace scope and stable supervisor identity.
- [x] Define aggregate, receipt, cycle, checkpoint, assessment, recommendation and outcome references.
- [x] Define atomic commit, CAS, idempotency and outbox semantics.
- [x] Define restart/checkpoint recovery and uncertain-cycle behavior.
- [x] Define provenance retention, freshness, privacy and boundedness.
- [x] Define read-model requirements and a 20-case test matrix.
- [x] Reconcile implementation gates and prohibit runtime/schema work while blockers remain.
- [ ] Architecture-owner final review and explicit session sign-off.

**No runtime code or tests were added/executed. No database, schema, permission, secret, environment flag, provider, mission, worker-wave, publishing or deployment operation was performed.**


## 13. Current-staging reconciliation — 2026-12-01

The original design baseline is now superseded by current staging commit `8683306938422380397e9d3f7bb0209e7b2474ce`. The merged Director collaboration receipt work adds a durable provider-attempt ledger, result persistence, explicit unknown-outcome handling, and operator-gated no-replay reconciliation for the legacy collaboration workflow. Its migrations 194–196 are applied to the KDO Supabase project, and its Render deployment is live. The focused lifecycle workflow passed 361 tests with 4 warnings; connector contract CI passed.

This closes a material part of the prior P0 implementation gap, but it does **not** satisfy Persistent Director's full restart/reconciliation gate: current read-only production inspection found 10 historical collaboration runs, 0 running runs and 0 attempt receipts. There is no eligible live run to reconcile, and no historical receipts may be fabricated. P0 therefore remains open pending a genuine receipt-bearing run and UI/read-model consistency proof. P1 workspace task/dependency/worker-wave durability, P4 broader recovery lifecycle, and P6 shared Action Kernel approval validation remain separate blockers. Their acceptance is still required before schema/runtime activation for the ambient supervisor.

### 13.1 Implementation implications
- Do not reuse `director_collaboration_attempt_receipts` as the supervisor cycle/observation ledger. It is provider-attempt evidence scoped to collaboration runs, not a generic supervisor aggregate.
- Do not infer supervisor completion from a successful collaboration result. A collaboration can contribute evidence to an assessment, but supervisor cycle commit/checkpoint remains a separate transaction and identity.
- The supervisor must link to collaboration attempt receipt IDs only as external evidence references, preserving workspace/run/stage scope and receipt immutability.
- No schema migration, runtime activation, worker enablement, or new provider/mission execution is part of this documentation update.


## 14. Implementation-ready persistence blueprint (design only)

This section narrows the logical model into a minimal relational/RPC proposal for the later implementation session. It is not a migration and does not authorize production schema changes.

### 14.1 Proposed core relations

| Relation | Write model | Purpose |
|---|---|---|
| `director_supervisor_states` | One mutable row per exact scope/supervisor; versioned CAS | Current status, policy version, cursor vector and latest checkpoint pointer |
| `director_supervisor_cycles` | Mutable lifecycle projection | Idempotent bounded cycle identity, state, start/end metadata and terminal reason |
| `director_supervisor_cycle_transitions` | Append-only | Immutable, sequenced lifecycle transitions; terminal states cannot be rewritten and unknown-to-committed requires reconciliation evidence. |
| `director_supervisor_observation_receipts` | Append-only | Exact source observations considered/rejected, provenance decision and evidence references |
| `director_supervisor_checkpoints` | Append-only immutable | Versioned recovery payload, source cursors and evidence-set digest |
| `director_supervisor_assessments` | Append-only immutable | Structured assessment status, evidence digest, unknowns, contradictions and advisory recommendation references |

A separate notification outbox is **not** required for the first implementation if consumers can reload by scope/version or poll with a bounded interval. If reliable push is required, add an outbox in the same transaction as the aggregate transition; never retrofit best-effort event publication as proof of atomic delivery.

### 14.2 Required keys and constraints

- State primary key: `(scope_type, scope_id, supervisor_id)`; allowed scope variants are enforced by a CHECK constraint.
- State version is non-negative and increments exactly once per accepted state transition.
- Cycle identity: primary key `cycle_id`; unique `(scope_type, scope_id, supervisor_id, idempotency_key)`.
- Reuse of an idempotency key with a different request fingerprint returns a conflict and preserves the original cycle.
- Observation identity: unique deterministic `observation_id`; every receipt's scope and cycle must match its parent cycle.
- Checkpoint identity: unique `checkpoint_id` and unique `(scope_type, scope_id, supervisor_id, aggregate_version)`; checkpoint content is immutable and digest-verified.
- Assessment identity: unique `assessment_id`; references a committed cycle and exact evidence-set digest.
- Foreign keys include scope columns where needed so a child cannot be attached to a parent in another workspace.
- Enforce bounded JSON payload sizes, bounded receipt/assessment counts per cycle, and explicit schema/policy versions.
- Index the exact scope tuple and descending committed/created time; index open-cycle status only if query plans justify it.

### 14.3 Transactional RPC contract

All writes go through narrow database functions invoked by the trusted backend service. No browser/client role receives direct table write access.

1. `director_supervisor_begin_cycle`: validate trusted server-resolved scope, compare expected aggregate version, reserve deterministic cycle identity, and return an existing cycle only when the request fingerprint matches.
2. `director_supervisor_append_observation_receipts`: append immutable receipts after validating exact cycle/scope/source bindings; duplicate identical receipts are idempotent, conflicting content is rejected.
3. `director_supervisor_commit_cycle`: in one transaction, validate cycle ownership and expected aggregate version, insert immutable checkpoint and assessment references, append terminal cycle transition, then CAS-update the aggregate's version/cursors/checkpoint pointer. Any failure rolls back all writes.
4. `director_supervisor_mark_cycle_unknown`: record an interrupted/uncertain cycle as unknown/needs-reconciliation; it must never dispatch or repeat external work.
5. `director_supervisor_read_state`: return a bounded read model for one exact authenticated scope; unavailable/failed reads must not be represented as empty state.

A retry of a database commit may return the already committed result only when cycle identity, request fingerprint, checkpoint digest and expected scope all match. A stale aggregate version returns a conflict with no partial state change.

### 14.4 Security and workspace isolation

- Enable RLS on every table in the exposed schema. Revoke direct table privileges from `anon`, `authenticated` and `PUBLIC`; grant only the narrow function execution rights required by the backend service role.
- Prefer `SECURITY INVOKER` RPCs. If a later design demonstrates a genuine need for `SECURITY DEFINER`, it requires a separate security review, fixed search path, explicit caller authorization and proof that no broader privilege is exposed.
- Because the backend uses a service-role connection, do not pretend `auth.uid()` alone authenticates a workspace. The API must resolve workspace membership from its trusted auth context before invoking a function; the function must still validate scope consistency across parent/child rows.
- Never accept a workspace scope solely from model output, event payload, query text or arbitrary client input.
- Keep platform/platform and workspace/{canonical ID} partitions disjoint. Platform observations are not automatically copied into tenant state.
- No direct client grants, service-role secret exposure, cross-workspace aggregate query, or policy bypass is allowed.

### 14.5 Commit and recovery invariants

- The only operation that advances the aggregate cursor or checkpoint pointer is the successful `commit_cycle` transaction.
- Observation receipt insertion alone does not mean the cycle completed.
- A checkpoint must reference exactly the receipts/assessment evidence digest committed for that cycle.
- Crash before commit leaves an incomplete cycle; restart marks it unknown or reconciles its database state. It never reruns provider work.
- Crash after commit is safe: reload the aggregate by exact scope/version; notification loss cannot roll back the committed state.
- Cycle completion is not mission admission. Recommendations remain advisory references until the canonical governance/mission path independently accepts them.

### 14.6 Implementation sequence after gates pass

1. Reconfirm current staging source contracts and migration numbering; do not assume the proposed relation names are unused.
2. Produce a migration draft with RLS/grants, indexes, constraints and rollback plan; run it only against an isolated test database first.
3. Implement typed repository methods and narrow RPCs; prohibit direct table writes in application code.
4. Implement the supervisor cycle coordinator as a consumer of existing OODA/observation sources, not a second perpetual loop.
5. Add crash-point, CAS race, duplicate, conflicting fingerprint, cross-workspace, stale-source, unknown-read and no-side-effect tests.
6. Add a bounded read-only API projection; UI must distinguish empty, stale, partial, unknown and unavailable.
7. Only after P0/P1/P4/P6 acceptance and schema-owner approval consider production migration and controlled activation.

**Explicit deferral:** lease ownership, fencing tokens, cross-instance scheduling and global concurrency belong to Session 6. This schema must leave room for those fields but must not claim multi-instance safety before that session is implemented and tested.


## 15. Current-staging name-collision preflight (source-only)

A source-only preflight fetched and inspected 18 current-staging Director/platform migrations spanning `153` through `196`, including mission admissions, strategic plans, mission runtime/journal, platform snapshots, state-scope classification, collaboration runs, worker-wave persistence/reconciliation, and the new collaboration attempt receipt ledger.

No exact occurrence of the proposed relation names was found:
- `director_supervisor_states`
- `director_supervisor_cycles`
- `director_supervisor_observation_receipts`
- `director_supervisor_checkpoints`
- `director_supervisor_assessments`

This is a migration-source name-collision check only. It is **not** proof that the names are absent from every historical migration, the live database catalog, another branch, or a manually-created object. Before implementation, repeat the check against the complete current migration set and the target database catalog, then reconcile with schema ownership and migration numbering.


## 16. Current-staging runtime integration map (source reviewed)

This section records the actual composition found in current staging. It supersedes any simplifying assumption that KDO has only one existing loop.

### 16.1 Existing lifecycle owners

- `lifecycle._boot_director()` creates the canonical Director with the service-role Supabase client, discovers engine observers, wires the evidence-only website event adapter, starts Director, registers shutdown and health hooks, and binds capabilities.
- `Director.start()` owns a `director-loop` task and an `director-events` drain task. Its main loop runs observer collection, periodic planning, due-task execution, mission-approval journal reconciliation when enabled, detector scheduling and briefings. Its startup task restores bounded decision/task state and performs initial observation/planning.
- `lifecycle._boot_autonomous_loop()` separately initializes the organism-wide `AutonomousLoop` with the same Director reference, UnifiedEventBus, Meta Engine and Condition Engine, then installs the workforce bridge and shutdown/health hooks. The AutonomousLoop has its own OODA task and adaptive cadence.
- Meta Engine monitoring is also started by lifecycle after service registration. These are existing distinct responsibilities, not a reason to add another ambient scheduler.

**Integration decision:** Persistent Director must not create a third perpetual loop. Its bounded `run_cycle()` should be invoked by the existing Director lifecycle at a controlled point in the existing Director main loop, after canonical observation collection and before any optional advisory context is consumed. It must not call `_build_plan_async`, `_execute_due_async`, mission admission, worker-wave dispatch or external adapters itself. Its first release writes/readies an advisory assessment only; any later planning consumption requires a separately reviewed explicit interface.

### 16.2 Canonical source adapters and ownership

| Existing source | Current owner/API | Permitted supervisor use | Boundary |
|---|---|---|---|
| Platform readiness | `PlatformStateReader.get_snapshot()` → `PlatformStateStore.load(platform, platform)` | Read one canonical revision and derive platform observations | Health Monitor's publisher accepts platform/platform only; `platform.state.updated` is a revision notification after CAS, not producer authentication |
| Director observers | `Director._observe_async()`, observer registry and bounded in-process observations | Capture the exact observation batch and its freshness/identity metadata | Do not assume in-process `Director.observations` alone is a durable receipt |
| Meta Engine observations | `services.director.observation_bridge` / `meta_engine.observations/v1` | Read-only coverage and health evidence with explicit incomplete/unavailable states | Independence is not established merely because an observer is registered |
| Workspace mission state | `MissionRuntimeStore.get_mission()` and exact scoped mission journal reads | Reference exact mission version/events as evidence | Event reads cap at 500; truncation means history incomplete, not healthy |
| Collaboration provider results | `director_collaboration_attempt_receipts` via the existing recovery read path | Reference receipt IDs and verified result fingerprints as evidence | Provider-attempt ledger is not the supervisor cycle ledger; never replay providers to fill gaps |

The platform reader is explicitly platform-scoped. Workspace supervisor cycles must obtain workspace identity from the authenticated Director request/runtime context and use exact workspace-scoped mission/evidence reads. They must never relabel a platform snapshot as a workspace observation or trust workspace IDs supplied only by model output or event payload. Every observation receipt therefore carries both the supervisor aggregate scope and a separate explicit source scope. A workspace supervisor may reference a platform snapshot only with `source_scope=(platform, platform)`; it must not rewrite that provenance as workspace-owned.

### 16.3 Persistence integration

- Keep `platform_state_snapshots` as the canonical readiness projection. Do not extend its JSON payload to hold supervisory cycles, assessments or checkpoints.
- Keep `director_missions` / `director_mission_events` as the mission aggregate and append-only mission journal. A supervisor cycle is not a mission.
- Keep `director_collaboration_runs` and `director_collaboration_attempt_receipts` in their existing collaboration/provider-attempt ownership.
- The proposed `director_supervisor_*` relations and RPCs are a separate persistence boundary. They are not yet implemented.
- Use the typed pure contracts in `services/director/supervision/contracts.py` as the in-process validation model. They intentionally do not perform I/O and cannot claim persistence.
- Repository/RPC construction must use the canonical service-role client and narrow RPCs. If durable DB access is unavailable or Director is using its in-memory fallback store, supervisor persistence must report unavailable and remain inactive; it must never silently downgrade to process memory and label itself persistent.

### 16.4 First safe call point and lifecycle

The first candidate call point is the existing `Director._main_loop()` after `await self._observe_async()`. A future coordinator may:
1. Snapshot the just-completed observation batch with source identities and freshness.
2. Load canonical platform state and any explicitly selected workspace/mission evidence using bounded, exact-scope readers.
3. Build immutable receipt and assessment objects; preserve unknown, unavailable, stale, partial and disagreement states.
4. Commit one supervisor cycle/checkpoint through one CAS-protected database transaction.
5. Publish only a best-effort revision notification after commit, or let readers poll/reload by aggregate version.
6. Return to the existing Director loop without invoking task execution or changing governance state.

Shutdown must stop accepting new cycles, allow the current database transaction to finish within a bounded timeout, and leave interrupted nonterminal cycles recoverable as `outcome_unknown`. A later restart reads the canonical aggregate and does not repeat external provider or engine calls.

### 16.5 API/read-model integration

Add read-only endpoints to the existing authenticated Director API only after persistence contracts and scope checks are implemented. Workspace requests derive scope from trusted request context; platform reads require existing platform-operator authorization. Return aggregate version, checkpoint reference, last cycle status, source freshness/completeness, unknowns/disagreements and recommendation references. An unavailable or failed read must return an explicit unavailable/error response, never an empty healthy state.


### 16.6 Current implementation increment

The implementation branch now contains the immutable contracts, transactional persistence boundary, bounded observation adapters, evidence pagination, read-only API projection and an explicitly operator-attested unknown-cycle close path. It also attaches one bounded platform-scope cycle call to the existing `Director._main_loop()` after the current observation step. This reuses the existing Director/OODA lifecycle; it adds no second scheduler, timer, background worker or event subscription. The hook remains default-off and is not activated. Workspace cycle scheduling remains deferred. Runtime acceptance still depends on the P0/P1/P4/P6 gates, target-database migration/owner review, restart/multi-instance/resource-bound tests and architecture review.


## 17. Transactional persistence implementation increment (migration 197 draft)

The branch contains a durable implementation foundation, still unmerged and unapplied:

- `migrations/197_director_persistent_supervisor_state.sql` defines six private relations: supervisor aggregate, cycles, append-only transition facts, source-scoped observation receipts, checkpoints and advisory assessments.
- `reserve_director_supervisor_cycle` serializes reservation with a row lock, checks aggregate version (CAS), enforces idempotency fingerprint consistency, and records initial lifecycle facts in the same transaction.
- `commit_director_supervisor_cycle` inserts the bounded receipt set, rejects duplicate receipt IDs, verifies the exact receipt ID set, recomputes SHA-256 in PostgreSQL using pgcrypto over C-collated sorted IDs, creates checkpoint and assessment, commits cycle transition, and advances aggregate version atomically.
- `mark_director_supervisor_cycle_unknown` records interruption as unknown and advances the aggregate; a later reservation is held until an operator reconciliation decision is recorded.
- `reconcile_director_supervisor_unknown_cycle` closes only a current `outcome_unknown` cycle as `failed`, records a trusted operator actor, reason and 1–20 unique evidence references, enforces aggregate-version CAS and same-key idempotency, and refuses partial commit artifacts. It does not replay providers or mark a cycle committed.
- Aggregate last-cycle and latest-checkpoint pointers use composite foreign keys that bind each reference to the same supervisor/scope partition. All six tables have RLS enabled, no browser-role access, and no direct service-role table mutation grants. Four fixed-search-path SECURITY DEFINER RPCs are executable only by `service_role`.

The RPCs deliberately use `SECURITY DEFINER` because `service_role` receives read-only table grants and must not have direct mutation privileges. Each narrow function is created by the same migration role that owns the six tables, uses the fixed `pg_catalog, public, pg_temp` search path, and is executable only by `service_role`; application table references are schema-qualified. This is a reviewed exception to the earlier preference for `SECURITY INVOKER`, not a claim that the migration-owner review is complete. The disposable PostgreSQL privilege test now asserts function-owner/table-owner equality, `prosecdef`, the fixed search path, RLS on all six tables, and the absence of direct service-role DML or browser-role SELECT/EXECUTE grants.
- `services/director/supervision/store.py` invokes only those RPCs for writes and offers exact-scope reads with explicit bounded transition/receipt pagination. Failed reads raise; an uninitialized aggregate returns `None`, not a fabricated healthy state.
- The coordinator fingerprints full immutable receipt provenance, recommendation references and source cursors, and validates every immutable assessment/cursor payload before reservation so rejected input cannot leave a phantom running cycle.
- Reservation ambiguity is deliberately not converted immediately to `outcome_unknown`: a concurrent Director instance may own the same deterministic time-window key and still be completing its bounded cycle. A reservation error or untrusted reservation acknowledgement therefore stops this caller without fencing the potentially live peer. The next runner observes the durable aggregate and applies the stale-cycle fence only after the configured running-age budget. Commit-result ambiguity remains separately fenced with the reserved-version CAS.
- The authenticated Director API exposes `GET /supervision/state` with caller-derived platform/workspace scope and bounded pagination, plus `POST /supervision/cycles/{cycle_id}/reconcile` for a signed human operator. The API derives actor identity from trusted request context, never from the submitted body.
- The store verifies receipt-set equality, supervisor/cycle identity and source scope before calling the commit RPC.
- The committed-cycle replay branch in `commit_director_supervisor_cycle` also verifies exact receipt-ID set equality, every persisted source-scope/receipt fact, assessment status, and the full normalized advisory assessment payload. It no longer acknowledges a replay based only on matching checkpoint/assessment IDs plus the receipt-ID digest. Disposable-PostgreSQL negative cases were added for changed receipt provenance, changed assessment status and changed assessment content; these new cases have not yet executed because current GitHub Actions jobs fail before runner assignment.

### Known limitations before merge/application

1. The base migration 197 DDL and four RPCs were executed in the PR's disposable PostgreSQL 16 CI service on the previously green head `4487841`, including CAS, reservation idempotency, atomic commit/rollback, source-scope isolation, service-role execution and direct `anon`/`authenticated` denial. The latest change strengthens committed-cycle replay equality and adds new negative replay cases; those newest changes have not yet executed because subsequent Actions jobs fail before runner assignment. This is not a substitute for migration review and verification under the actual KDO Supabase migration executor/owner roles.
2. The operator reconciliation evidence references are recorded as operator attestations. The RPC does not fetch or independently verify the external evidence they name; that review remains a human responsibility. Its only resolution is `outcome_unknown` → `failed`. It cannot reconstruct a checkpoint, mark work committed, or replay a provider.
3. The read API returns bounded pages of current aggregate/cycle/checkpoint/assessment plus receipt and transition rows. A read-only Command Center panel with bounded history paging is proposed in separate draft frontend PR #175; it remains unmerged and undeployed.
4. A disposable CI database tests role grants and RPC behavior, but does not validate project-specific Supabase policies, migration ownership, schema drift, backup/rollback, or live service bindings.
5. A bounded platform-scope call is wired into the existing `Director._main_loop()` behind a default-off runtime flag. The flag is not activated; migration 197 is not applied; no live KDO database mutation or worker activation has occurred.
6. Workspace-scoped adapters and API projections exist, but workspace cycles are not scheduled by the current platform-only loop hook. Workspace orchestration requires its own reviewed, exact-scope admission and resource policy.
7. The repository bootstrap helper `scripts/verify_migrations.py` is not a safe substitute for the managed KDO Supabase migration path: it iterates the entire root `migrations/*.sql` directory and tracks applied filenames in its own unqualified `schema_migrations` table. The active KDO project reports its own Supabase migration ledger, currently through migration 196. Do not run the generic bootstrap against the existing project without a full history reconciliation. The managed Supabase `apply_migration` API is available as the candidate deployment mechanism, but migration 197 has not been applied; its execution role/owner and transactional result still require review.

### Live KDO read-only preflight (2026-12-01)

A read-only catalog check against the configured KDO Supabase project `kfgutijhrywnxpsjjacd` confirmed:

- `pgcrypto` is installed in schema `extensions`.
- `extensions.digest(bytea,text)` is available; `public.digest(bytea,text)` is not.
- None of the six proposed `director_supervisor_*` relations exists yet, so the candidate names do not collide with current live relations.
- A read-only SQL digest vector using deliberately reversed input IDs produced the same SHA-256 as the Python contract after C-collated sorting and newline joining.

This validates the extension/schema assumption and one digest test vector only. It does not execute migration 197, validate its DDL/RPC bodies, change the database, or prove the live role grants.
