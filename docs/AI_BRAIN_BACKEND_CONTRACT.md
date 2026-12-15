# AI Brain backend contract

**Status:** read-only projection contract
**Scope:** Command Center AI Brain backend (`/api/v1/intelligence/brain/*` and the additive `intelligence` section of `GET /api/v1/organism/mind`)
**Authority:** none. This contract is advisory and read-only.

## 1. Purpose

The AI Brain frontend renders workspace cognition, decisions, evidence, and
model/provider execution. Before this contract the only backend inputs were
bus-event counts (`GET /organism/mind`), configured AI route fields
(`GET /ai/config`), AI profiles, the workforce control-plane projection, and
gateway health. Those sources are real but thin: they do not expose
intelligence decision evidence or provider execution receipts.

This contract projects existing canonical components into one deterministic
read model. It does not add a second intelligence engine.

| Surface | Canonical source |
|---|---|
| Provider/model execution receipts | `director_collaboration_attempt_receipts` (durable Supabase ledger) and `ai_receipts` (Phase 5.7 SQLite journal) |
| Council decision activity | `council_decisions` |
| Director decision activity | `director_decisions` |
| Cognition events | `agent_workforce_events` (the existing AI Brain engine evidence table) |
| Director observations | `director_observations` |
| Cognition evidence lineage | `intelligence_evidence_nodes` / `intelligence_evidence_edges` (Phase 5 graph) |
| Decision replay coverage | `intelligence_decision_replays` |
| Recoverable AI chain coverage | `intelligence_ai_chain_manifests` |

## 2. Endpoints

All endpoints require canonical authentication (`require_auth_context`) and a
workspace scope. Tenant principals always read their bound workspace; the
client cannot widen scope with a query parameter. Species/platform principals
may select a workspace they are authorised to access.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/intelligence/brain/overview` | Source availability, counts, routing summary, freshness, unknowns |
| GET | `/api/v1/intelligence/brain/activity` | Bounded evidence-graph cognition activity (`kind`, `since`, `until`, `order`, `limit`, `offset`) |
| GET | `/api/v1/intelligence/brain/activity/{node_id}` | One evidence node plus workspace-scoped lineage edges; `lineage_state=VALID` for a complete ActionIntent lineage |
| GET | `/api/v1/intelligence/brain/decisions` | Bounded decision records (`source=council_decisions\|director_decisions`, `since`, `until`, `action_name`, `approved`) |
| GET | `/api/v1/intelligence/brain/decisions/{decision_id}` | One workspace-scoped decision record |
| GET | `/api/v1/intelligence/brain/cognition` | Bounded cognition events (`source=agent_workforce_events\|director_observations`, `event_type`, `since`, `until`) |
| GET | `/api/v1/intelligence/brain/receipts` | Provider/model receipts (`status`, `provider`, `model`, `source`, `since`, `until`) |
| GET | `/api/v1/intelligence/brain/contract` | Static contract metadata; not runtime telemetry |

`limit` is 1–200. `offset` is bounded by the read model (10,000). Merged
receipt pages (both receipt sources, no `source` filter) require
`offset + limit <= 200`; deeper paging must name one source. The response
states this with a 400, it never silently changes the page.

Every response includes `advisory_only: true` and
`execution_authority: "none"`.

## 3. Truthfulness rules

A source is one of:

* `OBSERVED` — the source returned rows.
* `EMPTY` — the source was reachable and had no matching rows.
* `UNAVAILABLE` — the source is not configured or could not be read.
* field-level `null` + an entry in `unknowns` — the source does not persist the field.

No field is inferred from another source. In particular:

* Provider, model, status, timestamps, error code, finish reason, `attempted`
  routes, latency, and usage come from the receipt row or the persisted
  gateway result. Missing values stay `null`.
* `fallback_attempts` is the length of the reported `attempted` list minus one.
  When the list was not persisted, the field is `null`, not `0`.
* `latency_ms` and `usage` are only present for receipts that recorded them.
  Historical `ai_receipts` rows and pre-extension attempt rows report `null`
  and add `latency_not_reported` / `usage_not_reported` to `unknowns`.
* `ai_receipts` has no timestamp or fallback list. Those fields are `null` and
  the response discloses `timestamp_not_persisted` and
  `fallback_attempts_not_persisted`.
* Freshness is computed only from persisted timestamps. With no timestamp the
  state is `UNKNOWN`, never `FRESH`.

## 4. Redaction

`redact_payload` bounds depth (6), list length (50), key count (100), and
string length (2,000). Keys matching secret/token/password/authorization/
credential/api-key/private-key/system-prompt are withheld. Model prompts and
raw outputs (`prompt`, `raw_output`, `text`, `completion`, `content`) are
withheld and replaced with a redacted marker carrying the original length.
Numeric token counters (`prompt_tokens`, `completion_tokens`, `total_tokens`,
`input_tokens`, `output_tokens`, cached/reasoning tokens) remain visible
because they are measurements, not credentials.

Redaction is deterministic: the same record always produces the same
projection. Keys are preserved so "present but withheld" is distinguishable
from "absent".

## 5. `/organism/mind` compatibility

`GET /api/v1/organism/mind` keeps its existing keys and bus-event behaviour.
When the canonical stores are available, council and Director decision
records, workforce events, Director observations, and evidence-graph
decision/recommendation/signal rows are merged into `recent_decisions`,
`recent_proposals`, `recent_conditions`, and `recent_events`. The response
adds an `intelligence` object with the merged sources, unknowns, and advisory
provenance. If the stores are unavailable, the existing response is unchanged
and `intelligence.unknowns` says why.

This makes the deployed frontend meaningful without a frontend change: the
existing mind explorer, counts, and source ledger now include durable
intelligence records rather than only bus events.

## 6. Enabling the Phase 5 durable stores

The Phase 5 repositories default to `:memory:` and are not instantiated by the
runtime. This change adds an opt-in resolver:

```
KDO_INTELLIGENCE_STORE_PATH=/path/to/durable/intelligence.sqlite
```

When unset, the evidence graph, AI receipt journal, decision replay, and chain
recovery sources report `UNAVAILABLE`. No production environment variable was
changed by this change, no migration was added, and no table was created in a
production database.

## 7. Advisory boundary

* No Director mission dispatch.
* No Action Kernel invocation.
* No `IntelligencePolicyGovernor.evaluate` call.
* No `IntelligenceDecisionEngine.construct` call.
* No governance policy mutation, no ActionIntent admission, no store mutation.
* Routes are GET-only. Tests assert the absence of execution/governance imports
  and that a governance evaluation cannot run while reading the Brain.

## 8. Remaining gaps (explicit)

1. **Director is not wired to `IntelligenceDecisionEngine` or
   `CognitiveDecisionPlane`.** The Brain can display decision evidence that
   exists, but Director's `decide()` path still does not consume
   `services/intelligence_decision_engine.py` or
   `organism.cognitive.CognitiveDecisionPlane`. This is the same gap recorded in
   `docs/KDO_DIRECTOR_TARGET_ARCHITECTURE.md` §5 item 5 and is not resolved
   here.
2. **No runtime producer for the Phase 5 SQLite stores.** The evidence graph,
   AI receipt journal, decision replay, and chain recovery repositories are
   canonical but no production worker writes to them. The Brain reports them as
   `UNAVAILABLE` until a producer and durable path are authorised. Wiring a
   producer is a separate, governance-sensitive change.
3. **Gateway receipts are not persisted for every call.** Only Director
   collaboration attempts persist provider attempts today. General
   `LLMGateway` calls produce an in-memory `IntelligenceResult` receipt and a
   log line; they are not written to a durable receipt ledger. The Brain does
   not claim otherwise.
4. **Latency/usage history is incomplete.** Latency and usage are now persisted
   on new Director attempt receipts, but historical rows lack them. The Brain
   reports the gap per receipt.
5. **No neural topology, training, memory, or learning telemetry.** These are
   deliberately absent. No backend contract in this repository exposes layers,
   neurons, weights, checkpoints, training progress, retention, or learning
   curves, and this change does not invent them.
6. **Decision tables are existing shared tables.** `council_decisions` and
   `director_decisions` are read with exactly the column sets used by the
   existing chat evidence path (`_load_engine_context`). The projection treats
   missing values as `null` and does not add columns. A deployment whose
   columns differ reports the source as `UNAVAILABLE`, not as empty.
7. **Merged receipt pagination is bounded to 200 rows.** This is deliberate:
   merging two independently ordered sources cannot be exact for arbitrary
   offsets without a unified cursor. Consumers page one source for deeper
   history.

## 9. Test coverage

`tests/test_intelligence_brain_read_model.py`,
`tests/test_intelligence_brain_routes.py`, and
`tests/test_organism_mind_intelligence.py` cover workspace isolation, auth,
provenance/freshness/unknowns, redaction, pagination, provider receipt
truthfulness, source failure, and the no-dispatch boundary.
