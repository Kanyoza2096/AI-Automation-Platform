# Director Supervisory Trigger Registry Contract

**Programme:** KDO-DS-001 — Persistent Director & Ambient Supervision  
**Session:** 3 of 20 — Trigger registry and event eligibility  
**Status:** Proposed design contract; no runtime implementation  
**Depends on:** docs/architecture/PERSISTENT_DIRECTOR_AMBIENT_SUPERVISION.md

## 1. Purpose
Define how trusted observations become bounded, deduplicated supervisory triggers for Director assessment. A trigger is a durable statement that a policy-relevant condition may need attention; it is not a mission, approval, command or execution request.

Reuse existing event infrastructure and producer provenance. Do not create a competing event bus, OODA loop, mission store or execution authority.

## 2. Trigger taxonomy

| Family | Example | Minimum eligible evidence |
|---|---|---|
| Platform health | Service down / health degraded | Canonical Health Monitor observation with freshness and producer provenance |
| Mission continuity | Admitted mission stalled / unresolved | Canonical workspace mission snapshot plus durable event/version evidence |
| Collaboration | Consultation incomplete / evidence disagreement | Persisted run/attempt/contribution evidence with source and correlation |
| Integration | Connector unavailable / auth degraded | Trusted connector health result; unknown is not down |
| Resource | Budget nearing limit / quota exhausted | Authoritative usage/counter snapshot with measurement window |
| Goal drift | Objective progress diverges from plan | Verified outcome and objective version; model inference alone is insufficient |

New families require schema/version, owner, source allowlist, evidence contract, severity policy, dedup key, expiry policy and negative tests before activation.

## 3. Eligibility gate
An observation may create or update a trigger only when all mandatory gates pass:

1. Supported observation and trigger schema versions.
2. Producer-specific verification: platform state must be reloaded from PlatformStateStore by revision; tenant Facebook must pass durable signature verification and receipt binding; no other source becomes eligible by label alone.
3. Exact platform or authenticated workspace scope; no implicit scope inference or cross-workspace widening.
4. Producer/source/event-type combination is allowlisted for the family.
5. Observation timestamp and source revision meet family-specific freshness limits.
6. Canonical observation status is interpreted correctly.
7. Required evidence references resolve to expected scope and source.
8. Trigger family and policy version are enabled for that scope.
9. Cycle, queue, token and concurrency budgets permit assessment.
10. Deterministic trigger identity is valid and does not conflict with a different request fingerprint.

Identity, provenance, scope, schema or policy failure means reject/quarantine as untrusted; never silently downgrade into a trusted trigger.

## 4. Existing source/event contracts inspected

The current source provides two different observation shapes; do not collapse them into one trust category.

### 4.1 Platform Health Monitor / Platform State
- Health Monitor uses service states `ok`, `unknown`, and `down`; transition alerts intentionally ignore transitions involving `unknown`.
- It constructs a canonical platform snapshot and, when configured, publishes it through `PlatformStatePublisher`.
- The publisher enforces `scope_type="platform"` and `scope_id="platform"`, persists a revisioned snapshot with compare-and-swap, then emits `platform.state.updated` with schema version, platform scope, revision, snapshot digest and changed service/capability IDs.
- This snapshot is the authoritative platform-state record. The event is only a revision notification; consumers must load the snapshot and reconcile missed/duplicate notifications.
- The notification currently uses `source="health_monitor"` without the tenant Facebook producer capability/signature. It is not authenticated producer provenance merely because the source label is present.
- The Health Monitor's process-local transition map is not a durable trigger registry.

### 4.2 Tenant Facebook connector health
- `main.py` conditionally installs the producer-specific provenance runtime on the canonical UnifiedEventBus.
- The opt-in installer validates signing/public-key configuration, service-role client identity, schema availability and the health-evidence attestation/probes before enabling the producer.
- The only installed producer identity is `kdo-tenant-health-facebook`; its signer is restricted to `connector.health.observed` and a strict evidence-bound payload.
- The producer persists a tenant-bound health evidence receipt before publishing; signed provenance is attached to the durable event row.
- The shared event consumer can verify signed envelopes using configured public keys; the organism bridge is attached to that transport. This is a narrow existing path, not general provenance for every KDO event producer.
- Connector health states are `healthy`, `degraded`, `unavailable`, and `unknown`; these are not interchangeable with Health Monitor's `ok/down/unknown` vocabulary.

### 4.3 Registry eligibility consequence
A platform-state notification may wake a platform-scope reconciler, but the reconciler must reload the canonical platform snapshot and use its versioned evidence; do not treat the unsigned notification's source label as authenticated identity. A tenant Facebook observation may be eligible only after durable signature verification, workspace/brand binding, receipt lookup and freshness validation. All other producers remain untrusted until an equivalent producer-specific contract and consumer verification path is established.

## 5. Canonical observation status mapping

| Status | Registry behavior |
|---|---|
| available | Evaluate thresholds and evidence; may open/update trigger |
| empty | Record successful zero-result observation; resolve only if family policy explicitly defines empty as authoritative resolution |
| unknown | Preserve uncertainty; never infer healthy/resolved |
| unavailable | Record source unavailability; create source-unavailable trigger only if source itself is trusted and policy permits |
| failed | Record failed observation; do not convert to service-down without independent evidence |
| stale | Quarantine for assessment or mark evidence stale; never resolve/escalate without corroboration |

Missing observation is not empty. Failed query is not zero count. Unavailable provider is not confirmed underlying system failure.

## 6. Deterministic identity and deduplication

A trigger identity is a canonical hash over this versioned tuple:

    trigger_schema_version
    scope_type
    scope_id
    trigger_family
    source_principal_id
    source_entity_type
    source_entity_id
    condition_key

The condition key is a stable bounded machine key, not generated prose. Include source event/revision identity in the observation receipt, not automatically in trigger identity; otherwise every repeated event creates a new trigger. Episodic families may include an explicit deterministic episode/window key.

- Same trigger key + same condition fingerprint updates the existing trigger idempotently.
- Same trigger key + incompatible fingerprint returns conflict and preserves both evidence receipts.
- Duplicate/out-of-order observations update last-seen monotonically without resetting first-seen or erasing stronger evidence.
- A resolved trigger reopens only on fresh eligible evidence and explicit transition policy.

## 7. Severity, confidence and freshness
Keep these independent:
- Severity: impact if condition is true (informational, low, medium, high, critical).
- Confidence: evidence strength (unknown, low, medium, high).
- Freshness: fresh, aging, stale, unavailable.

Severity comes from deterministic family policy using observed facts. Confidence derives from evidence quality, provenance, corroboration and contradiction—not an LLM's self-reported certainty. Critical severity with low confidence means urgent investigation, not confirmed critical incident.

Each family defines maximum observation age, corroboration for high/critical classification, escalation/downgrade conditions, evidence retention and whether source unavailability is actionable.

## 8. Lifecycle

    RECEIVED -> VALIDATING -> OPEN -> ASSESSING -> ACTIONABLE
                       |        |             |
                       |        +-> SUPPRESSED|
                       |                      +-> PROPOSED
                       +-> QUARANTINED
    OPEN / ASSESSING / ACTIONABLE / PROPOSED -> ACKNOWLEDGED
    OPEN / ACKNOWLEDGED / ASSESSING -> RESOLVED (fresh authoritative evidence)
    OPEN / ACKNOWLEDGED / ASSESSING -> EXPIRED (policy TTL; not resolved)
    Any nonterminal state -> CANCELLED (explicit policy/operator action)

Transitions are append-only/versioned and validated against prior state. EXPIRED and CANCELLED are not evidence of recovery. PROPOSED means Director prepared a recommendation; it does not mean a mission was admitted.

## 9. Cooldown, storms and suppression
- Per-trigger cooldown and per-scope family rate limits.
- Coalesce repeated observations into active trigger; retain bounded occurrence count and first/last-seen timestamps.
- Exponential backoff for repeated failed assessments, with maximum delay and expiry.
- Separate storm circuit-breaker per producer, family and scope; do not disable unrelated observations.
- Suppression requires reason, policy version, actor/system principal and expiry; evidence remains queryable.
- Critical trusted triggers may bypass notification cooldown but never identity, scope, evidence or governance gates.
- Do not create one mission per event; batch related open triggers into an assessment window.

## 10. Persistence and concurrency requirements
Eventual implementation must provide:
- Workspace/platform scope in every key and database predicate.
- Unique deterministic trigger identity within scope.
- Compare-and-swap/version checks on state transitions.
- Durable observation receipt before event notification.
- Idempotent upsert and conflict behavior.
- Lease/claim semantics for multi-instance assessment.
- Transactional outbox or equivalent durable notification after commit.
- Monotonic occurrence counters and timestamps.
- Explicit retention/expiry without treating TTL as resolution.
- Replay-safe consumers and bounded queue depth.

An in-memory map, process-local lock or event queue is not authoritative persistence. Existing platform health snapshot store is not a substitute for workspace trigger state.

## 11. Director interface
Director receives a bounded batch with trigger identity, scope, family/state, severity/confidence/freshness, evidence references and producer provenance, first/last seen, occurrence count, policy version, cooldown, contradictions, missing evidence and resource budget.

Director returns structured assessment/recommendation. It may request bounded read-only evidence refresh when policy permits. It cannot change trigger policy, resolve without authoritative evidence, admit missions or invoke consequential actions.

## 12. Initial activation policy
First rollout is observe-only / recommendation-only:
- No mission dispatch.
- No publishing, payment, deployment, permission, secret or database mutation.
- No automatic remediation.
- No trigger-derived admission or approval.
- No unverified legacy events for autonomous goal derivation.

Activation is blocked until the Persistent Director architecture contract is approved and P0/P1/P4/P6 foundations are independently evidenced. Design work may proceed while gates remain blocked.

## 13. Acceptance and test matrix

| ID | Assertion | Expected result |
|---|---|---|
| TR-01 | Valid trusted observation in exact workspace | One scoped trigger created |
| TR-02 | Same event delivered twice | One trigger; idempotent receipt/update |
| TR-03 | Same trigger key with conflicting fingerprint | Conflict; prior evidence not overwritten |
| TR-04 | Forged producer ID / caller-supplied verified flag | Rejected or quarantined; no eligible trigger |
| TR-05 | Workspace A event claims workspace B | Rejected; no cross-scope record |
| TR-06 | Platform event assigned to workspace without authority | Rejected |
| TR-07 | Missing event/source revision provenance | Ineligible for autonomous assessment |
| TR-08 | Successful empty query | Recorded as empty; not interpreted as failure |
| TR-09 | Failed/unavailable source | Not silently mapped to down/healthy |
| TR-10 | Stale evidence attempts to resolve trigger | Resolution denied |
| TR-11 | Duplicate/out-of-order event | Monotonic update; no state regression |
| TR-12 | Repeated noisy event stream | Coalesced; storm limits enforced |
| TR-13 | Cooldown expires without new evidence | Trigger remains unresolved |
| TR-14 | Trigger TTL expires | EXPIRED, not RESOLVED |
| TR-15 | Two workers claim same trigger | Single active lease/owner |
| TR-16 | Crash after durable receipt before notification | Outbox/reconciliation republishes safely |
| TR-17 | Critical severity but low confidence | Escalate investigation, not confirmed incident |
| TR-18 | Director output proposes remediation | Recommendation only; zero execution side effects |
| TR-19 | Different workspaces have same source entity ID | Distinct isolated trigger identities |
| TR-20 | Unsupported schema/policy version | Quarantined; fail closed |

All 20 assertions are design requirements; none are claimed executed.

## 14. Session 3 exit criteria
- [x] Define initial trigger taxonomy and family extension requirements.
- [x] Define producer, scope, schema, evidence and freshness eligibility gates.
- [x] Define deterministic trigger identity, deduplication and conflict behavior.
- [x] Define severity/confidence/freshness as separate dimensions.
- [x] Define lifecycle, cooldown, storm controls and suppression semantics.
- [x] Define persistence, concurrency, outbox and replay requirements.
- [x] Define Director advisory interface and observe-only activation boundary.
- [x] Define a 20-case acceptance/test matrix.
- [ ] Cross-review against actual producer provenance/event envelope and existing Health Monitor event payloads before implementation.
- [ ] Architecture-owner sign-off; no runtime code/tests/DB changes in this session.
