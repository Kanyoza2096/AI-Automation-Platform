# Director Observation Ingestion — Read-Only Adapter Contract

**Programme:** KDO-DS-001 — Persistent Director & Ambient Supervision  
**Session:** 4 of 20 — Observation ingestion adapters  
**Status:** Read-only adapters and a bounded platform-scope cycle runner are implemented; existing Director-loop wiring is opt-in and default-off  
**Baseline:** `staging` at `48ae784990b219107e570db745b576c1a1e7a356`  
**Working branch:** `feat/persistent-director-supervision-refresh-staging`

## 1. Purpose and hard boundary

Specify how Director may read three existing evidence sources and normalize them into the Session 2 observation envelope:

1. Canonical platform Health Monitor state through `PlatformStateStore`.
2. Tenant Facebook connector health events with verified durable provenance and their bound health-evidence receipt.
3. Canonical workspace mission aggregate and append-only event journal through `MissionRuntimeStore`.

The adapter layer adds no event bus, scheduler, trigger registry, lease, mission or execution authority. It remains read-only: adapters do not call provider APIs, refresh connector state, mutate snapshots, publish events, write telemetry, stage/admit missions, dispatch agents, reconcile worker waves or invoke Action Kernel. Durable supervisory checkpoints use a separate private state store and narrow service-role RPCs in migration 197; the source stores remain authoritative for their evidence.

The three adapters are deliberately distinct. A shared envelope does not imply equivalent source authority or provenance.

## 2. Adapter contract

Each adapter implements a narrow read operation and returns a bounded batch:

- `read(scope, cursor, limit) -> ObservationBatch`
- No write method is part of the interface.
- `ObservationBatch` contains `status`, `observations`, `source_version`, `observed_at`, `history_complete`, `next_cursor` and bounded `diagnostics`.
- Allowed batch statuses: `available`, `empty`, `unknown`, `unavailable`, `failed`, `stale`.
- A successful query returning no records is `empty`; a missing store/client, failed query or malformed response is never `empty`.
- If pagination or truncation prevents proof of complete history, set `history_complete=false`; do not infer completeness from a non-error response.
- Source exceptions are converted to typed adapter outcomes without leaking credentials, SQL, raw payloads or personal data.

The normalized observation envelope is:

| Field | Contract |
|---|---|
| `schema_version` | Versioned normalizer schema; unsupported versions are rejected |
| `observation_id` | Deterministic source-record identity; not a trigger identity |
| `scope_type` / `scope_id` | Exactly `platform/platform` or `workspace/{authenticated workspace id}` |
| `source_type` | Closed enum: `platform_state_snapshot`, `tenant_facebook_health`, `director_mission_snapshot`, `director_mission_event` |
| `source_id` | Stable source record/entity ID |
| `source_version` | Snapshot revision, mission version/event sequence, or connector version + receipt identity |
| `observed_at` | Original source observation time; never replaced with adapter read time |
| `read_at` | Adapter retrieval time, separate from observed time |
| `status` | Canonical batch/record status, preserving source vocabulary in `source_status` |
| `evidence_refs` | Original evidence IDs/references, hashes and correlation IDs; no fabricated references |
| `provenance` | `verified`, `not_applicable_by_contract`, `unverified`, or `invalid`, with verifier/source contract version |
| `completeness` | `complete`, `partial`, or `unknown`; includes truncation and pagination details |
| `attributes` | Allowlisted, bounded fields only; source payload is not copied wholesale |

The envelope is a transport-neutral read model. It is not a persisted record and is not itself proof of authenticity.

## 3. Source A — platform Health Monitor / PlatformStateStore

### Authoritative read path

Use the existing service-role-backed `PlatformStateStore.load(scope_type="platform", scope_id="platform")`. The store reads `platform_state_snapshots` and reconstructs the typed `PlatformStateSnapshot`. It must not read a process-local Health Monitor cache as the authoritative snapshot.

The current publisher:
- accepts only `scope_type="platform"` and `scope_id="platform"`;
- persists a monotonically revisioned snapshot using compare-and-swap;
- emits `platform.state.updated` only after persistence;
- includes schema version, scope, revision, snapshot digest and changed service/capability IDs in the notification;
- treats that event as a revision notification, not the snapshot itself.

### Mapping

- Scope: `platform/platform` only. Never attach a workspace ID.
- Source version: `revision` plus `schema_version`.
- Observation time: per-service `observed_at`; snapshot `updated_at` is projection/update time and must remain separately available.
- Evidence: preserve each `EvidenceRef` source, timestamp, source version, correlation ID and reference.
- Readiness mapping: `healthy -> available`, `degraded -> available` with degraded source status, `unavailable -> unavailable`, `stale -> stale`, `unknown -> unknown`.
- Missing snapshot: `unknown` or `unavailable` depending on whether the read succeeded with no row or the store could not be queried; record the distinction explicitly. It is not a healthy empty platform.
- Snapshot revision notification: may prompt a reload, but its legacy `source="health_monitor"` label is not authenticated producer identity. Always reload the canonical snapshot and compare revision/digest.
- Snapshot digest mismatch, unsupported schema, invalid scope, future timestamp or malformed evidence: reject/quarantine the snapshot; do not downgrade it to trusted unknown.

No platform-scope signed producer provenance is established by the tenant Facebook signing capability. The adapter records `not_applicable_by_contract` only for the authoritative platform snapshot read path and separately records that this is a platform-owned canonical store, not a cryptographically signed producer envelope. It must not claim Ed25519 verification.

## 4. Source B — signed tenant Facebook connector health

### Authoritative read path

Read the already-persisted durable event, its `provenance_envelope`, the `connector_health_observations` read-model row, and the referenced `integration_evidence` row. Migration 161's `record_connector_health_observation` RPC atomically appends the evidence record and inserts the health observation; `connector_health_observations.evidence_ref` points to the evidence ID. Do not call Facebook/Meta, connector refresh, token validation, publishing, or the health producer.

The current opt-in producer capability is:
- producer ID `kdo-tenant-health-facebook`;
- producer class `tenant_connector_health`;
- event name `connector.health.observed`;
- a strict payload contract binding workspace, brand, connection, social account, observation ID, evidence ID, evidence hash, connector/provider/version, status and observed timestamp;
- a signed durable envelope persisted with the event; the shared consumer verifies using configured public keys and key-owner policy.

This is a narrow producer-specific path. Other event producers and unsigned events are not trusted by association.

### Verification and mapping requirements

1. Load event by durable event ID from the existing event store.
2. Require exact event name and a non-empty workspace ID.
3. Verify the Ed25519 envelope against the event ID, event name, workspace ID, brand ID and canonical payload digest, using the configured public-key verifier.
4. Verify key ownership maps the key ID to the exact Facebook producer ID.
5. Validate producer ID/class and strict payload schema again at the adapter boundary; never trust a caller-supplied `verified=true`.
6. Resolve the observation row by its observation ID and exact workspace/connection, then resolve `evidence_ref` to the `integration_evidence.evidence_id` row. Verify exact workspace, brand/social-account metadata, connection, observation ID, evidence hash, event type and connector/provider/version bindings. The observation/evidence read model is corroborating receipt data; it does not replace signed event verification.
7. Require the receipt to be durable and available. A signed event without its referenced receipt is incomplete evidence, not a valid current health observation.
8. Apply freshness independently from signature validity. Historical signature verification may use `enforce_freshness=false`, but stale evidence must remain `stale` and cannot qualify as a current trigger.
9. Preserve source status exactly: `healthy`, `degraded`, `unavailable`, `unknown`. Do not map `unknown` to healthy or down.

Scope is exactly the event's authenticated workspace and brand. Brand ID is an entity binding, not a substitute for workspace identity. Any mismatch, unknown/revoked key, signature failure, payload digest mismatch, missing receipt, schema mismatch or cross-workspace reference is `invalid`/quarantined and ineligible for autonomous assessment.

The current durable verifier requires a workspace ID; this adapter must not use it for platform events or invent a platform-scope overload. Public-key availability and runtime installer state are deployment configuration and are not inferred from source code alone. The source audit confirmed the atomic write path and schema contract, but did not implement or execute a read adapter against the active production database.

## 5. Source C — canonical workspace mission snapshots and events

### Authoritative read path

Use the existing `MissionRuntimeStore` and `MissionOrchestrationRuntime` read methods:
- `get_mission(mission_id, scope_type="workspace", workspace_id=authenticated_workspace)`;
- `list_workspace_missions(workspace_id, limit, offset)`;
- `list_events(mission_id, scope_type="workspace", workspace_id=authenticated_workspace, limit)`;
- `load_snapshot(mission_id, workspace_id)` and `timeline(...)` where the runtime's validation is required.

The authenticated workspace ID must come from the trusted request context, not a query/body parameter or mission/event payload. The store predicates both mission ID and workspace ID. Platform missions are a separate scope and must never enter this workspace adapter.

### Mapping and completeness

- Mission snapshot source version: canonical mission `version`; retain mission ID, status, phase, task IDs and updated timestamp.
- Mission event source version: `sequence_number`; retain event ID, type, actor type/ID, task/message/thread IDs, correlation ID, timestamp and bounded evidence refs.
- Event records must match mission ID, `scope_type="workspace"` and the exact workspace ID. Any mismatch invalidates the batch.
- The event table is append-only; do not infer that a limited ascending timeline is the complete history. The current `list_events` method is bounded and returns the first `limit` events in ascending sequence order; until a complete-history/pagination contract is proven, mark history `partial` when mission version exceeds the returned event count or the configured cap is reached.
- A missing mission row after a successful exact-scope lookup is `empty` for that lookup, not proof that the workspace has never had missions. A missing task or event inside an existing snapshot is incomplete/unknown evidence.
- A query failure is `unavailable` or `failed`, never zero missions/events.
- A mission snapshot without its matching event history may be displayed as a versioned snapshot, but it cannot support claims requiring complete lifecycle chronology.
- Mission events are durable application records with actor attribution and database scope guards; they are not automatically cryptographically signed producer events. Record provenance as `not_applicable_by_contract` only for this canonical store boundary, and preserve actor attribution separately from producer authenticity.

The adapter is read-only and cannot call admission, append, task approval, worker-wave admission/claim/finish/finalize/reconcile, retry, replay, cancellation or execution methods.

## 6. Status and trust semantics

The normalizer must keep three dimensions independent:

- **Source status:** exact source vocabulary (e.g. platform `healthy/degraded/unavailable/stale/unknown`; Facebook `healthy/degraded/unavailable/unknown`; mission lifecycle status).
- **Read outcome:** `available`, `empty`, `unknown`, `unavailable`, `failed`, or `stale`.
- **Trust/completeness:** provenance verification result and whether source history/evidence is complete.

Do not collapse:
- missing into empty;
- failed into zero;
- unavailable into down;
- unknown into healthy;
- signature-valid into fresh;
- source label into authenticated producer;
- event notification into canonical snapshot;
- mission snapshot into complete event history;
- actor identity into producer identity.

An invalid or cross-scope record is rejected/quarantined, not normalized as a trusted `unknown`.

## 7. Resource, privacy and failure controls

- Bound page size, event count, payload size, evidence-reference count and string lengths.
- Use exact indexed scope predicates before limiting rows.
- Do not select secrets, access tokens, raw connector credentials, full provider payloads, message bodies or unrelated workspace records.
- Preserve references/hashes; redact sensitive content from diagnostics.
- No unbounded pagination in one request. Return cursor/partial completeness when the source contract supports it.
- Do not retry writes; there are no writes. A bounded read retry may be considered only if already supplied by the canonical store client and must not turn persistent errors into empty results.
- No cross-source inference may upgrade trust. One source cannot authenticate another.
- No adapter can write to the trigger registry or persistent supervisory state in this session.

## 8. Proposed adapter test matrix

These are required tests, not tests claimed executed.

| ID | Source / case | Expected |
|---|---|---|
| OI-01 | Platform snapshot exists at platform/platform | Exact scope and revision preserved |
| OI-02 | Platform snapshot absent after successful read | Unknown/empty distinction preserved; never healthy |
| OI-03 | Platform store read fails | unavailable/failed, not empty |
| OI-04 | Platform notification has newer revision | Reload canonical snapshot; ignore notification as evidence body |
| OI-05 | Platform notification source label only | No authenticated producer claim |
| OI-06 | Unsupported platform schema / digest mismatch | Reject or quarantine |
| OI-07 | Facebook event has valid signature and exact receipt bindings | Verified workspace observation |
| OI-08 | Facebook event signature invalid / key unknown or revoked | Invalid; ineligible |
| OI-09 | Facebook event workspace or brand mismatch | Reject; no cross-scope observation |
| OI-10 | Facebook receipt missing or hash mismatch | Partial/invalid; ineligible |
| OI-11 | Facebook signature valid but observation stale | Stale; no current trigger eligibility |
| OI-12 | Facebook status unknown | Preserve unknown; never healthy/down |
| OI-13 | Unsigned event claims Facebook producer ID | Reject; label is not provenance |
| OI-14 | Mission lookup with exact workspace | Only matching workspace aggregate returned |
| OI-15 | Mission ID belongs to another workspace | Not found; no disclosure |
| OI-16 | Mission event scope/mission identity mismatch | Reject entire affected batch |
| OI-17 | Mission event history truncated at limit | history_complete=false / partial |
| OI-18 | Mission snapshot exists but events are incomplete | Snapshot remains readable; chronology claims withheld |
| OI-19 | Mission read fails | unavailable/failed; never empty mission list |
| OI-20 | Any adapter invocation | No writes, provider calls, mission admission, dispatch, retry, replay or external side effects |

## 9. Current implementation gates and decision

The source review confirms the three canonical read boundaries exist. It does **not** establish that all required runtime conditions are satisfied:

- **P0 remains NOT PASSED:** issue #444 is open. Structured collaboration reliability work is bounded, but persisted uncertain-dispatch restart/idempotent recovery and UI consistency are not independently accepted.
- **P1 remains BLOCKED:** Agent B's #467 audit is open and explicitly keeps Phase 1 blocked pending P0 closure. Workspace task hydration, dependency persistence, replay and reconciliation gaps remain.
- **P4 remains NOT PASSED:** the merged read-only mission-health projection is not a full recovery/retry/replay/cancellation implementation.
- **P6 remains NOT PASSED:** issue #456 is open; the shared Action Kernel inline decision-ID validation gap has not been accepted as remediated.
- The Facebook provenance installer is opt-in and fail-closed; source code does not prove production signing configuration, public-key availability, schema readiness or active producer installation.
- The active source branch and PR base must be rechecked before runtime implementation; no production database state or deployment is inferred from repository source.

Therefore Session 4 may pass as a reviewed read-only adapter contract and test design. A bounded platform-scope hook has since been added to the existing Director loop behind a default-off flag; this does not activate continuous supervision, schedule workspace cycles, or satisfy P0/P1/P4/P6. Flag activation remains deferred until those gates and the Facebook runtime configuration/receipt read path are independently evidenced.

## 10. Session 4 exit criteria

- [x] Identify the canonical platform snapshot read path and notification semantics.
- [x] Identify the producer-specific Facebook signed-event contract and its receipt-binding requirements.
- [x] Identify canonical workspace mission aggregate/event read APIs and scope predicates.
- [x] Define normalized observation envelope, status mapping, completeness and provenance semantics.
- [x] Define bounded read-only adapter boundaries and a 20-case test matrix.
- [x] Reconcile current P0/P1/P4/P6 gate state; keep runtime integration blocked.
- [ ] Architecture-owner final review of the current implementation and explicit session sign-off.

Read-only adapter and bounded runner code plus automated tests are present in the refreshed PR branch. No live observation cycle, live database mutation, schema change, permission change, secret or environment flag update, provider call, mission, worker-wave, publishing, or deployment operation was performed.**


## 11. Implementation checkpoint — 2026-12-03

The following read-only adapters now exist in
\`services/director/supervision/observation_adapters.py\`:

- \`PlatformStateObservationAdapter\` reads only the canonical platform/platform
  snapshot via \`PlatformStateReader\`. It preserves revision/schema identity,
  per-service and capability readiness, observer observations, evidence refs,
  and distinguishes successful missing snapshots from failed reads.
- \`WorkspaceMissionObservationAdapter\` reads bounded mission pages and
  per-mission event pages through the canonical workspace-filtered
  \`MissionRuntimeStore\`. It rejects scope mismatches and marks capped or
  incomplete histories partial.
- \`TenantFacebookHealthObservationAdapter\` reads only persisted signed
  \`connector.health.observed\` events and their bound health-observation and
  integration-evidence rows. It requires the public-key provenance verifier,
  rechecks producer/workspace/brand/connection/page bindings, recomputes the
  current evidence hash and validates its immediate hash-chain predecessor.
  It does not probe Facebook or refresh credentials.

\`services/director/supervision/runner.py\` adds an explicit, bounded
\`run_cycle(identity)\` call. It loads the exact supervisor aggregate/version,
invokes only adapters valid for the requested platform or workspace scope,
bounds reads and committed receipts, preserves source status/diagnostics and
creates an advisory assessment committed through the existing CAS coordinator.

The runner is called once from the existing `Director._main_loop` through
`Director._run_persistent_supervision_if_enabled()`, but only when
`KDO_DIRECTOR_PERSISTENT_SUPERVISION_ENABLED` is explicitly truthy. The flag is
off by default. The hook constructs only a platform-scoped identity and uses
only the platform snapshot adapter; it does not enumerate workspaces or create
a workspace supervisor. It uses no timer, background task, event subscription
or second scheduler. Three consecutive cycle failures open a local circuit;
initialization failures fail closed until process restart. The hook does not
admit or dispatch any mission, worker, swarm task, or Action Kernel operation.

Mutating supervisor RPCs use a single attempt with a 32-second call budget
rather than the Director store's generic retry loop. A timed-out/lost
reservation response is fenced as `outcome_unknown` when possible; a commit
response ambiguity is handled through the same version/CAS rule. No provider,
observation or database mutation is automatically replayed.

A coordinator/store CAS hand-off defect was fixed: the reservation RPC advances
the supervisor version before commit, so commit now compares against the
returned reserved version and writes the checkpoint at the following version.
Missing, boolean, stale or unexpected reservation versions fail closed before
the commit RPC.

New focused tests cover the observation adapters, runner and CAS version
hand-off. CI must be checked against PR #500's latest head commit; success on an
earlier commit in the same PR is not acceptance of later changes.

### Verification and deployment boundary

This implementation is repository code only. Migration 197 has not been applied
to the live KDO database; the feature flag remains off unless a deployment
operator explicitly sets it. No live observation cycle has been run. A read-only Command Center
supervision-history panel is proposed in separate frontend PR #175; that PR is
still draft/unmerged and the panel has not been deployed. The adapter tests use
controlled test doubles and do not prove that the live KDO schema contains the Facebook
provenance column, that public verification keys are configured, or that any
tenant health records are present. A deployment must not enable the flag until
migration ownership, service-role RPC grants, schema readiness, verifier
configuration and runtime resource bounds are independently confirmed.

This session advances the read-only foundation and a platform-scoped, default-off
existing-loop hook, but does not close the P0/P1/P4/P6 gates or the operational
acceptance requirements for restart recovery, multi-instance fencing, resource
budgets, the separate draft UI PR #175, and deployment-owner migration rehearsal.
