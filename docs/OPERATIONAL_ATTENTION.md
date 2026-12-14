# Operational Attention (KDO Mission Control)

Status: backend integration phase, additive and backward compatible.

This surface answers one question for a workspace operator: **what needs
attention right now, where did it come from, how fresh is it, and what may I do
about it?** It is a read model over records that already exist. It is not a
second source of truth and not an execution path.

> **KDO separation law.** Intelligence and recommendations are advisory. Plan
> admission, approval, dispatch and execution authority remain governed by the
> existing endpoints. "Intelligence is not execution authority."

Every response carries:

```json
"authority": {
  "readOnly": true,
  "actionAuthorityGranted": false,
  "advisoryOnly": true,
  "note": "Read-only projection. Intelligence is not execution authority. ..."
}
```

---

## 1. Endpoints

Base path: `/api/v1/operational-attention`

| Method | Path | Purpose | Minimum role |
| --- | --- | --- | --- |
| GET | `/` | Bounded operational-attention page | `viewer` |
| GET | `/decision-queue` | Unified decision queue referencing authoritative ids | `operator` |
| GET | `/recommendations` | Versioned advisory Director recommendations | `viewer` |
| GET | `/events` | Realtime attention events with cursor/replay | `viewer` |

Authentication uses the existing `require_auth_context` dependency. The
workspace is taken from the authenticated `RequestContext`; there is no
`workspace_id` query parameter and no cross-workspace aggregation. A request
whose principal has no workspace scope receives `403`. Platform operators must
select a workspace before reading this surface.

All four endpoints are read-only and idempotent. `ETag`/`If-None-Match` gives
cache-level idempotency; cursors and item ids are deterministic.

Common query parameters:

| Parameter | Type | Notes |
| --- | --- | --- |
| `limit` | int | `1..200` for attention/queue/recommendations, `1..500` for events |
| `cursor` | string | Opaque, workspace-bound, tamper-evident |
| `kind` | repeated string | Attention kinds (`command_approval`, `director_task`, ...) |
| `severity` | repeated string | `info`, `low`, `medium`, `high`, `critical` |
| `status` | repeated string | Source status |
| `source_type` | repeated string | Decision queue source types |
| `risk` | repeated string | Decision queue risk filter |

Responses are `Cache-Control: no-store`, `Vary: Authorization` and carry a weak
`ETag`. Send `If-None-Match` to receive `304` when the projection is unchanged.

---

## 2. Attention item contract (`OperationalAttention/v1`)

```json
{
  "itemId": "oa:command_approval:<sha256-prefix>",
  "workspaceId": "ws-...",
  "tenantScope": "workspace",
  "kind": "command_approval",
  "severity": "high",
  "status": "pending_approval",
  "lifecycleApplicability": "ACTIONABLE",
  "title": "Approval required: publish_post",
  "summary": "Governed command awaits approval.",
  "source": {
    "system": "governed_decisions",
    "authority": "governed_decision_gate",
    "referenceTable": "decisions",
    "referenceId": "d1",
    "observedAt": "2026-12-14T12:00:00+00:00"
  },
  "evidence": [
    {
      "source": "governed_decisions",
      "referenceId": "d1",
      "fingerprint": "sha256:...",
      "observedAt": "2026-12-14T12:00:00+00:00"
    }
  ],
  "freshness": {
    "observedAt": "2026-12-14T12:00:00+00:00",
    "ageSeconds": 30.0,
    "state": "FRESH",
    "ttlSeconds": 900
  },
  "actionPermissions": {
    "requiredRole": "operator",
    "governedEndpoint": "/control-plane/action-intents/i1/approve",
    "callerRoleSatisfiesDisplay": true,
    "advisoryOnly": false,
    "actionAuthorityGranted": false,
    "authorityNote": "Read-only projection. ..."
  },
  "advisoryOnly": false,
  "actionAuthorityGranted": false,
  "metadata": {"decision_id": "d1", "risk_level": "high"},
  "fingerprint": "sha256:..."
}
```

Rules:

* `itemId` is deterministic over `(kind, source system, authoritative id)`. The
  same source row cannot appear twice.
* `source.referenceTable` + `source.referenceId` are the authoritative pointers.
* `evidence[].fingerprint` identifies the source observation.
* `actionPermissions.callerRoleSatisfiesDisplay` is a UI hint only. It never
  authorizes an action.
* `actionAuthorityGranted` is always `false`.
* `advisoryOnly` is `true` for recommendations, Director/Meta alerts, and
  situation evidence gaps; `false` for authoritative transaction, task,
  security and incident records.

### Attention kinds and source mapping

| Kind | Authoritative source | Table(s) |
| --- | --- | --- |
| `command_approval` | Governed decision gate | `decisions` (unapproved) |
| `command_execution` | Governed decision / action outbox | `decisions`, `action_outbox` |
| `outbox_reconciliation` | Durable outbox reconciliation | `action_outbox` (`reconciliation_required`) |
| `director_task` | Director task store | `director_tasks` |
| `director_alert` | Director runtime alert history | `director_alert_history` (provider) |
| `meta_incident` | Meta Engine incidents / persisted snapshot | `meta_engine_incidents`, `meta_engine_snapshots` |
| `guardian_security_issue` | Security operations | `security_incidents`, `security_alerts`, `security_findings` |
| `situation_evidence_gap` | Platform control-plane read model | derived from `UNKNOWN`/`UNAVAILABLE` sections |
| `director_recommendation` | Advisory recommendation ledger | `business_intelligence_recommendations` |

The resolver reads each table with `.eq("workspace_id", <requested workspace>)`.
`meta_engine_snapshots` is read only for the `platform` scope and is marked
`tenantScope: "platform"`; it never contains another tenant's rows.

### Freshness TTLs

| Kind | TTL (seconds) |
| --- | --- |
| `command_approval` | 900 |
| `command_execution` | 300 |
| `outbox_reconciliation` | 120 |
| `director_task` | 900 |
| `director_alert` | 300 |
| `director_recommendation` | 3600 |
| `meta_incident` | 300 |
| `guardian_security_issue` | 900 |
| `situation_evidence_gap` | 300 |

States: `FRESH` (<= 50% TTL), `AGING` (<= TTL), `STALE` (> TTL), `UNKNOWN`
(no source timestamp). The backend never invents a timestamp.

---

## 3. Director recommendation contract (`DirectorRecommendation/v1`)

```json
{
  "contractVersion": "DirectorRecommendation/v1",
  "recommendationId": "r1",
  "workspaceId": "ws-...",
  "domain": "growth",
  "title": "Try reels",
  "rationale": "engagement up",
  "confidence": {"score": null, "band": "HIGH"},
  "impact": {"level": "medium", "direction": "unknown", "expectedImpact": 0.4},
  "suggestedNextStep": {
    "action": "content.reels",
    "description": "Review the advisory recommendation and, if appropriate, submit a governed action.",
    "requiresGovernance": true,
    "governedAuthority": "KCPG_GATEWAY",
    "governedEndpoint": null
  },
  "evidence": [{"source": "metrics", "referenceId": "m-1", "fingerprint": "sha256:..."}],
  "provenance": {
    "producer": "kdo.business_intelligence",
    "authority": "advisory_recommendation_ledger",
    "dataClass": "ADVISORY",
    "generatedAt": "2026-12-14T11:55:00+00:00"
  },
  "freshness": {
    "generatedAt": "2026-12-14T11:55:00+00:00",
    "expiresAt": "2026-12-14T12:55:00+00:00",
    "ttlSeconds": 3600,
    "state": "FRESH"
  },
  "lifecycle": "ACTIVE",
  "advisoryOnly": true,
  "executionSemantics": {
    "canApprove": false,
    "canAdmit": false,
    "canDispatch": false,
    "canExecute": false
  },
  "actionAuthorityGranted": false,
  "fingerprint": "sha256:..."
}
```

`DirectorRecommendationV1.validate()` rejects any payload where `advisoryOnly`
is not `true` or any execution semantic is not `false`. The class exposes no
`approve`, `admit`, `dispatch`, `execute`, `enqueue` or `run` method. A
recommendation can only lead to a governed action by an operator submitting it
through KCPG/Governance/Action Kernel.

Legacy `business_intelligence_recommendations` rows are adapted without
fabrication: missing confidence becomes `{"score": null, "band": "UNKNOWN"}`,
missing impact becomes `unknown`, and missing evidence falls back to a
fingerprint of the source row. `freshness.state` is `FRESH`, `AGING`, `STALE`,
`UNKNOWN` or `EXPIRED`; `EXPIRED` means `expiresAt <= now`.

---

## 4. Decision queue contract (`OperationalDecisionQueue/v1`)

```json
{
  "entryId": "dq:decision:d1",
  "workspaceId": "ws-...",
  "sourceType": "governed_decision",
  "authoritativeTable": "decisions",
  "authoritativeId": "d1",
  "title": "publish_post",
  "risk": "high",
  "status": "pending_approval",
  "requestedAt": "2026-12-14T12:00:00+00:00",
  "requiredRole": "operator",
  "governedEndpoint": "/control-plane/action-intents/i1/approve",
  "governedAuthority": "KCPG_GATEWAY",
  "freshness": {"state": "FRESH", "ttlSeconds": 900, ...},
  "secondApprovalAuthorityCreated": false,
  "actionAuthorityGranted": false,
  "metadata": {"readEndpoint": "/api/v1/decisions/d1"}
}
```

Source types:

| Source type | Authoritative table | Governed endpoint |
| --- | --- | --- |
| `governed_decision` | `decisions` | KCPG action-intent approval when a linked intent exists; otherwise `null` |
| `director_task_approval` | `director_tasks` | `POST /director/tasks/{task_id}/approve` |

The queue is a read model. It does not create a new approval authority, does
not add blanket dual approval, and does not bypass existing governed endpoints.
`secondApprovalAuthorityCreated` is always `false`.

A decision without a linked action intent has `governedEndpoint: null`. Its
`metadata.readEndpoint` points at the existing decision read endpoint, which is
evidence only and never an approval authority.

---

## 5. Realtime event contract (`OperationalAttentionEvent/v1`)

`GET /api/v1/operational-attention/events?cursor=<opaque>&limit=100`

The feed projects the unified event bus (`sequence_number`, `replay_events`) into
attention events:

```json
{
  "schema": "OperationalAttentionEventFeed/v1",
  "state": "LIVE",
  "workspaceId": "ws-...",
  "source": {
    "transport": "unified_event_bus",
    "available": true,
    "retainedFromSequence": 41,
    "headSequence": 87
  },
  "cursor": {
    "requested": "...",
    "next": "...",
    "headSequence": 87,
    "oldestSequence": 41
  },
  "replay": {
    "fromSequence": 42,
    "toSequence": 87,
    "gap": false,
    "missedFrom": null,
    "resumeFrom": null,
    "staleCursor": false,
    "duplicatesRemoved": 0,
    "replayAvailable": true
  },
  "events": [
    {
      "schema": "OperationalAttentionEvent/v1",
      "eventId": "...",
      "sequence": 42,
      "workspaceId": "ws-...",
      "tenantScope": "workspace",
      "eventType": "attention.transaction.lifecycle",
      "kind": "command_execution",
      "itemId": null,
      "occurredAt": "2026-12-14T12:00:00+00:00",
      "payload": {"eventName": "action_outbox.created", "status": "pending"},
      "actionAuthorityGranted": false
    }
  ]
}
```

Event types:

| Type | Meaning |
| --- | --- |
| `attention.item.raised` | A new attention-relevant record appeared |
| `attention.item.updated` | An existing record changed |
| `attention.item.resolved` | A record reached a terminal state |
| `attention.transaction.lifecycle` | Governed decision/outbox/mission lifecycle change |
| `attention.source.changed` | Other workspace-scoped source change |
| `attention.source.degraded` | Source/record failure signal |
| `attention.source.recovered` | Source recovery signal |

Cursor semantics:

* The cursor encodes `{seq, ws, checksum}`. A cursor from another workspace is
  rejected with `400 invalid_cursor`.
* `cursor` omitted: return the most recent page and a `next` cursor at the head.
* `seq > headSequence`: `staleCursor: true`, no events, `next` re-anchored to
  head. The client should refetch the snapshot.
* `seq < oldestSequence - 1`: `gap: true`, `missedFrom`, `resumeFrom`,
  `replayAvailable: false`. The client must refetch the snapshot and resume
  from `next`.
* Duplicate `eventId`s are suppressed and counted in `duplicatesRemoved`.
* Only events whose bound workspace equals the request workspace, or the
  `platform` scope, are returned. Unbound events are never surfaced.

Events are classified from the existing event name and payload. Payloads are
reduced to an allowlist of operational keys; tokens, passwords and secrets are
never projected.

---

## 6. Error behaviour

| Situation | Response |
| --- | --- |
| No/invalid credentials | `401` (existing auth dependency) |
| Authenticated principal without workspace scope | `403` |
| Decision queue requested below `operator` | `403` |
| Snapshot workspace mismatch | `403` |
| Malformed/foreign/tampered cursor | `400 invalid_cursor:*` |
| No durable store available | `503 operational_attention_unavailable:*` |
| One source fails | `200` with that source `UNAVAILABLE` and `state: DEGRADED` |
| Every source is unavailable | `200` with `state: UNKNOWN` and per-source reasons |
| Event bus unavailable | `200` with `state: UNKNOWN`, `source.available: false` |

A single source failure never becomes fabricated data or a misleading empty
success. It is reported in `sources[]`.

---

## 7. Frontend integration

The merged frontend can adopt the surface incrementally:

1. **Operational Attention panel**: call `GET /api/v1/operational-attention`
   with `limit` and optional `kind`/`severity` filters. Render `items[]` grouped
   by `kind`, using `severity` and `freshness.state` for visual priority.
2. **Evidence drawer**: render `source`, `evidence[]` and `freshness` directly.
   Do not infer a record from a missing field; show `UNKNOWN`/`UNAVAILABLE`.
3. **Action button**: use `actionPermissions.governedEndpoint` only as a link to
   the existing governed flow. Never treat `callerRoleSatisfiesDisplay` as
   authorization; the governed endpoint re-checks authority.
4. **Decision queue**: call `GET /decision-queue` for operators. Each entry
   points at an authoritative record and a governed endpoint.
5. **Recommendations**: render the advisory card with confidence/impact/expiry.
   There is no "execute" affordance on the recommendation itself.
6. **Realtime**: keep `cursor.next` and poll `GET /events`. On `gap` or
   `staleCursor`, refetch the attention page, then continue from the new
   `next` cursor. Deduplicate by `eventId`.
7. **Caching**: store the `ETag` and send `If-None-Match`; `304` means no
   visible change.

Suggested polling: 15-30 seconds for attention, 5-10 seconds for events while
the Mission Control view is open. The backend does not push WebSocket frames
for this surface in this phase.

---

### Mapping to the merged frontend gaps

The merged frontend PR (`Kanyoza2096/KDO-Control-plane-` #233) documented these
backend gaps. This phase closes them as follows:

| Frontend gap | Backend delivery |
| --- | --- |
| Canonical attention aggregate endpoint | `GET /api/v1/operational-attention` |
| First-class Director recommendation contract | `GET /recommendations` + `DirectorRecommendation/v1` |
| Attention realtime events with sequence/resume | `GET /events` + `OperationalAttentionEvent/v1` |
| Transaction lifecycle events | `attention.transaction.lifecycle` events |
| Unified decision queue | `GET /decision-queue` |
| Backend source freshness metadata | `freshness` per item and `sources[]` per response |

`lifecycleApplicability` maps to the frontend's boolean as:
`ACTIONABLE` → applicable `true`; `MONITORING`, `RESOLVED`, `UNKNOWN` →
applicable `false`. `advisoryOnly` identifies records that must never be
rendered as approvals.

## 8. Rollout and migration

* **No database migration is required.** The surface reads existing tables and
  the existing unified event bus.
* The router is mounted in `main.py` in the control-plane route list and is
  additive. Removing it restores the previous behaviour.
* No feature flag is introduced.
* No production policy, credential, tenant data or AI Engineering Worker setting
  is changed.
* Rollback: remove the router mount (or stop calling the endpoints). No data
  cleanup is required.

---

## 9. Operational limitations

1. **In-process event replay.** The unified bus event store is bounded and
   process-local. Replay is safe within the retained window, but a process
   restart resets sequence numbers. Clients must treat a `staleCursor` or
   `gap` as a signal to refetch the snapshot. A durable cross-process attention
   event table is a future phase; it was deliberately not added here because it
   is not required for a correct read model and would add migration risk.
2. **Meta incidents.** Individual incidents are projected when the live Meta
   Engine provider is attached. Otherwise the latest persisted platform
   snapshot is projected as a single platform-scope aggregate when
   `active_incidents > 0`. Individual durable incident rows do not exist today.
3. **Director alerts.** Alert history is provider-backed (runtime deque). When
   no provider is attached, the source is reported `UNAVAILABLE` rather than
   synthesized.
4. **Security tables.** `security_incidents`, `security_alerts` and
   `security_findings` are queried defensively. A deployment without those
   tables sees `UNAVAILABLE` for that source, not an error page.
5. **Decision queue scope.** The queue surfaces pending governed decisions and
   Director task approvals. It deliberately does not infer an approval from an
   `action_outbox` row: without an explicit approval-state column, a pending
   outbox row could be either awaiting approval or awaiting execution. Those
   rows remain visible on the attention surface as `command_execution`.
6. **Situation gaps.** Gaps are derived from the existing platform control-plane
   read model's `UNKNOWN`/`UNAVAILABLE` sections. They are advisory evidence
   signals, not new truth claims. That projection queries several tables, so
   attention latency includes its cost.
7. **Service-role reads.** The resolver uses the canonical service-role Supabase
   client, which bypasses RLS. Every tenant read therefore carries an explicit
   `.eq("workspace_id", <authenticated workspace>)` filter; this is the
   enforcement boundary for this surface. A future RLS-scoped client can replace
   it without changing the contract.
8. **No websocket push.** This phase is cursor-based polling over the existing
   bus. Socket transport can be layered on later without changing the event
   contract.

---

## 10. Tests

Focused coverage lives in:

* `tests/test_operational_attention_contracts.py`
* `tests/test_operational_attention_read_model.py`
* `tests/test_operational_attention_events.py`
* `tests/test_operational_attention_sources.py`
* `tests/test_operational_attention_routes.py`

They cover contract validation, advisory-only enforcement, workspace isolation,
authorization, freshness/staleness, aggregation/provenance, deduplication,
bounded pagination, event ordering/replay/gap/stale-cursor/duplicate handling,
tenant isolation, source unavailability and safe failure.

Run:

```bash
python -m pytest -q \
  tests/test_operational_attention_contracts.py \
  tests/test_operational_attention_read_model.py \
  tests/test_operational_attention_events.py \
  tests/test_operational_attention_sources.py \
  tests/test_operational_attention_routes.py
```
