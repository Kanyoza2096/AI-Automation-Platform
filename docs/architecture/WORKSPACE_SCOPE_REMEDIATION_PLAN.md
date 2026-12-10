# Workspace Scope Remediation Plan

## Objective

Complete KDO's workspace operating layer while preserving the distinct platform operating layer. Platform coordination must remain platform-scoped; organisation intelligence and operations must be explicitly bound to the owning workspace.

This plan is a remediation and verification sequence, not permission to weaken tenant isolation, enable dormant workers, or broaden execution authority.

## Scope model

- **Platform scope:** KDO-wide infrastructure, service health, platform supervision, shared capacity and cross-workspace coordination. These records must not be presented as belonging to an organisation.
- **Workspace scope:** One concrete workspace and its brands, evidence, decisions, learning, missions, configuration and operational outcomes.
- **Platform workspace:** An ordinary workspace record selected as the operator's default. It is not synonymous with platform scope.
- **Cross-scope coordination:** Platform components may aggregate or coordinate workspace signals only through explicit workspace identity, provenance and policy. Platform scope alone never authorises tenant data access or tenant execution.

## Verified findings at plan creation

1. Production Director observations, mission records and decision traces inspected for this audit were platform-scoped; the default workspace had no corresponding records.
2. The production `stage_director_mission` function requires workspace identity and validates workspace task ownership. The admission contract is workspace-aware.
3. The Director's normal observation and supervision startup paths inspected in the staging branch are platform-oriented; a complete per-workspace observation/supervision lifecycle was not demonstrated.
4. Workspace-aware evidence loading exists in the AI collaboration route. Organism state and runtime snapshot tables also contain workspace-level state.
5. Content Engine used `brand_id` as the AI Gateway `workspace_id` in its free-form, structured and fallback generation calls. The Brand model separately requires `workspace_id`. This is a confirmed identity-propagation defect.
6. Condition Engine contains both brand-oriented state and platform-labelled event publishing paths. Each event path needs provenance-aware classification before changing scope.
7. Some engine adapter registrations and workspace learning/supervision lifecycle paths remain incomplete or not operationally verified.

Database counts are point-in-time observations, not evidence that a capability is absent from all runtime paths. Code presence, schema support, configured state, live execution and verified business outcomes must be reported separately.

## Remediation sequence

### WS-1 — Identity propagation and scope contract

- Pass the Brand's actual `workspace_id` to every AI Gateway call.
- Keep `brand_id` separate for brand-level identity and persistence.
- Reject a supplied Brand with missing, platform or unbound workspace identity; do not silently fall back to platform scope.
- Retain explicit platform scope only for genuinely unbranded platform diagnostics.
- Audit all call sites that pass brand identifiers as workspace identifiers.

**Acceptance:** unit tests prove all three Content Engine generation paths use the Brand workspace ID; missing workspace identity fails closed before a Gateway call; brand identity remains unchanged.

### WS-2 — Platform/workspace ownership contract

- Publish a single documented scope contract for observations, decisions, memory, learning, missions, events and receipts.
- Enforce the cognition-record invariant at persistence boundaries: `workspace` requires a concrete non-reserved `workspace_id`; `platform` and `legacy_unclassified` require `workspace_id = NULL`; conflicting or unknown ownership fails closed.
- Preserve ambiguous historical payloads as `legacy_unclassified`; never infer platform ownership merely because workspace metadata is absent.
- Infer trace ownership from task candidates only when every candidate resolves to the same unambiguous scope; conflicting workspace candidates are not assigned to either tenant.
- Require workspace IDs at workspace ingress boundaries and validate them against authenticated context or a trusted internal resolver.
- Define which platform aggregates may consume workspace signals and preserve source workspace provenance.
- Do not rewrite or bulk-relabel existing platform records as workspace records without row-level evidence.

**Acceptance:** contract tests reject missing, conflicting, reserved and cross-workspace identities; legacy records remain unclassified; platform aggregates remain explicitly platform-owned.

### WS-3 — Workspace intelligence lifecycle

- Add workspace-aware observation collection using authenticated workspace context and bounded workspace evidence.
- Provide explicitly workspace-bound cognition engines, each with isolated pending decisions, memory, calibration and learned weights.
- Add a bounded, process-local workspace cognition registry with exact-ID ownership checks, explicit release, and no silent eviction.
- Add isolated workspace decision-memory and learning persistence, with durable hydration selected by exact workspace identity.
- Preserve platform cognition as a separate shared supervisory layer; never mix tenant evidence into global learning without an explicitly approved, privacy-safe aggregate.
- Add workspace-specific supervisor identities and cycles to the existing supervision runner.

**Acceptance:** two-workspace tests demonstrate strict input separation and independent memory/calibration. A request-triggered `POST /workspace/cognition/assessment` path uses trusted authenticated workspace context, hydrates that workspace's persisted memory/traces/observations/tasks with exact scope filters, and persists workspace-owned traces and memory. The response is advisory-only and has no execution authority.

**Runtime supervision integration (default-off):** the existing Director main loop has an opt-in workspace supervision hook. It enumerates a bounded set of active workspace IDs from the trusted service-role store, processes a round-robin batch of at most five, and creates a distinct workspace supervisor identity and exact-scope adapters. Each cycle reads canonical mission/event history and the signed Facebook connector-health evidence adapter. Connector health is trusted only when the durable event provenance verifier validates the producer envelope and the adapter confirms exact workspace, brand, connection, observation, evidence-hash and evidence-chain bindings. Missing verifier configuration is recorded as unavailable/unknown—not accepted as healthy. The runner commits workspace-scoped cycle state and evidence receipts; one workspace failure does not stop the batch. No feature flag was enabled as part of this change.

**Registry lifecycle:** cognition engines are now leased during assessments so cleanup cannot evict an in-flight engine. A complete trusted active-workspace inventory releases idle engines for inactive workspaces and clears their process-local hydration/rate-limit markers. Truncated inventories never trigger release. Lifecycle release is therefore bounded to the currently enumerated active workspace set (maximum 500); if the inventory reaches the cap, cleanup is withheld.

**Recurring cognition cadence (default-off):** a separate `KDO_DIRECTOR_WORKSPACE_COGNITION_ENABLED` opt-in hook now runs inside the existing Director loop. It requires the durable Supabase Director store, enumerates active workspaces from the trusted service-role inventory, and assesses a round-robin batch of at most five every 60 seconds. Each assessment rehydrates only that workspace's durable memory after process/engine recreation, reads only exact-scope traces/observations/tasks, and persists an advisory trace and scoped memory. It validates the response remains workspace-bound and explicitly has no execution authority. Per-workspace failures do not stop the batch; three wholly failed batches open a circuit. The hook does not create tasks/missions, dispatch work, call providers, or invoke Action Kernel. No feature flag was enabled.

**Restart/hydration acceptance:** automated tests now create a fresh Director instance against a shared persistence fixture and prove workspace A's persisted memory hydrates into A while remaining absent from workspace B. This validates the code-level hydration contract; it is not a live Render process-restart test.

**WS-3 closure boundary:** the code package is complete for the currently available trusted sources: workspace mission/event history and the signed Facebook connector-health producer. We deliberately do not generalize trust to other connector types because the repository currently has no corresponding signed producer contract for them. Other connector-health rows remain outside this adapter until their own producer identity, signed provenance, evidence binding and tests exist. This is a source-coverage boundary, not a reason to fabricate or accept unsigned observations.

**Operational activation remains separate:** both workspace supervision and recurring cognition are default-off. This PR does not enable their Render flags or claim live workspace cycles. The code-level restart/hydration and multi-workspace isolation contracts are tested; live recurring cycles and a real process restart remain an explicit operational acceptance step after separate authorization.

### WS-4 — Director task and mission lifecycle

- Restore/hydrate tasks by explicit scope identity.
- Restore workspace tasks without accidentally loading platform or legacy-unclassified tasks into a tenant.
- Verify workspace mission admission, task dispatch, Action Kernel invocation, receipt persistence and restart recovery end to end.
- Keep advisory tasks separate from admitted/executable missions.

**Acceptance:** restart and concurrency tests prove workspace task recovery, scope isolation, idempotency and governed execution.

**Current implementation slice (PR #625; pending validation, not merged or deployed):** canonical task restoration is platform-only, while request hydration requires an exact canonical row ID, `scope_type=workspace`, the authenticated workspace ID and compatible payload identity/ownership. Hydrated workspace tasks are returned to the request and are not inserted into the shared Director task map. Workspace task and approval lists now read the canonical workspace rows; recovery assessment, approval/rejection, outcome verification and dependency operations accept the request-scoped task object. Workspace dependency changes require the existing atomic database operation and fail closed when it is unavailable. Platform Director health, status and strategic projections exclude workspace task counts.

**Execution boundary:** the legacy Director executor can accept an explicitly supplied recovered task object, but it still passes through the existing `MissionExecutionAuthority`, proposal governance, DecisionGate and Action Kernel checks. Do not replace this with a blanket platform-only executor rule: admitted legacy workspace missions must retain their established governed path. V2-owned missions remain with Mission Runtime. Interrupted or uncertain work remains held for reconciliation; it is not automatically retried.

**Evidence currently available:** CI includes a disposable-PostgreSQL Director task hydration test proving startup exclusion, exact workspace recovery, cross-workspace denial and row/payload ID mismatch rejection. A separate disposable-PostgreSQL Mission Runtime suite verifies canonical mission persistence and restart replay. The end-to-end Director → Action Kernel proof currently uses deterministic in-memory Outbox/ledger fakes. A combined PostgreSQL-backed Action Kernel decision, Outbox and receipt test followed by fresh-process replay remains an explicit WS-4 acceptance gap. CI and concurrency validation must pass before merge; no production migration, worker activation, Render flag change or deployment is included.


### WS-5 — Specialist engine adapters

- Register workspace-safe adapters only after defining trusted brand-to-workspace resolution, idempotency and evidence contracts.
- Begin with Condition Engine because its state and event publishing currently mix brand and platform concepts.
- Keep Meta Engine platform-supervisory unless and until a separate tenant-safe diagnostic contract is implemented.
- Review Guardian and Council boundaries without duplicating the Action Kernel or approval authority.

**Acceptance:** adapter contract tests prove exact workspace binding, no cross-tenant reads, no duplicate decisions after interruption, and no execution outside governed paths.

### WS-6 — Workspace operational context

- Audit scheduler, publishing, analytics, integrations, knowledge retrieval, resource budgets, health and configuration for workspace identity propagation.
- Distinguish workspace configuration absence from platform defaults and from runtime fallback behavior.
- Verify that each workspace's brands, social accounts, jobs and outcomes are queried using its owning workspace ID.

**Acceptance:** integration tests cover multiple workspaces and confirm each operation uses the correct workspace, brand and connected account.

### WS-7 — Operational acceptance

- Run read-only inventory and then controlled workspace-scoped tests.
- Verify actual persisted observations, decisions, learning, missions, receipts and outcomes.
- Report configured, active, executed and verified states separately.
- Do not enable Engineering Worker, Outbox draining, automatic measurement schedules or other dormant execution paths as part of this scope remediation without separate explicit authorisation.

**Acceptance:** an auditable workspace mission demonstrates observation → recommendation → admission under existing policy → Action Kernel execution (only when authorised) → receipt → verified outcome, with no cross-workspace leakage.

## Explicit non-goals

- No blanket conversion of platform records to workspace scope.
- No weakening of RLS, tenant filters, authenticated workspace checks or Action Kernel controls.
- No new approval requirement for every routine action; existing policy and risk-based approval rules remain authoritative.
- No automatic activation of dormant workers or schedules.
- No production data migration until a row-level ownership mapping and rollback plan are reviewed.

## Delivery tracking

| Work package | State |
|---|---|
| WS-1 Content Engine workspace identity | **Code complete**; all three AI Gateway paths use the Brand workspace ID; missing ownership fails closed |
| WS-2 Platform/workspace ownership contract | **Code complete for Director cognition persistence**; task, observation, decision, trace and memory paths enforce exact scope; verified learning remains explicitly platform-owned; ambiguous legacy cognition records remain unclassified |
| WS-3 Workspace intelligence lifecycle | **Code complete within declared source coverage**; isolated cognition, authenticated assessment, bounded default-off supervision and cognition cadence, signed Facebook health evidence, scoped durable hydration and safe registry lifecycle are implemented and covered by focused tests. Runtime activation is intentionally separate and remains off |
| WS-4 Director task/mission lifecycle | **In progress — PR #625 open**; strict row/payload identity, request-scoped hydration, durable workspace task views and governed legacy task recovery added. Full database-backed Action Kernel receipt/restart proof and final CI/concurrency acceptance remain open |
| WS-5 Specialist engine adapters | Planned |
| WS-6 Workspace operational context | Planned |
| WS-7 Operational acceptance | Planned |
