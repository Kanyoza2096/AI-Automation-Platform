# Mission Intake Contract

Version: `mission-intake.v1`. Module: `services/director/orchestration/mission_intake.py`.
Status: contract + tests implemented on `feat/self-organizing-colony`. **Not wired
to any live engine**, and not to the durable store adapter. No production path
changes in this step.

## Why it exists

Before this, work entered the system through several engine-specific doors, each
carrying its own idea of identity, idempotency and scope. An engine could only
start work by driving the Director. The intake contract gives every authorized
native engine one door, and makes what comes out of that door *claimable board
work* rather than an assigned execution.

The division of responsibility is the whole point:

| Actor | May | May not |
| --- | --- | --- |
| Producing engine | submit intent, context, evidence refs, requested capabilities | name agents, order execution, own colony state, grant permission |
| Colony | decompose, match capabilities, discover, claim, coordinate, review, recover | grant execution or publish authority |
| Director | offer `strategic_planning` when asked | be a required gateway, dispatcher or approver |
| Action Kernel | authorize or refuse restricted external actions | be bypassed by intake, origin, consensus, claims or artifacts |

## Contract fields

Trusted (from the authenticated caller, never from the payload):
`produced_by`, `workspace_id`.

Producer-asserted and validated against the trusted values:
`contract_version`, `idempotency_key`, `objective`, `expected_outcome`,
`requested_capabilities`, `priority`, `brand_id`, `constraints`,
`dependency_refs`, `context_refs`, `evidence_refs`, `authorization_ref`,
optional `plan_id`, `correlation_id`.

If a payload asserts a `produced_by` or `workspace_id` that differs from the
caller, the submission is **rejected** (`producer_identity_asserted_differs_from_caller`,
`workspace_scope_mismatch`) rather than reconciled. Trust is not negotiable by
payload.

Derived, deterministic, never supplied:

- `mission_id = "mis_" + sha256(workspace_id|idempotency_key)[:24]` — a retry
  lands on the same mission.
- `request_fingerprint = sha256(canonical(request))` — 64 hex, so the same key
  with different content is detectable (`idempotency_key_reused_with_different_request`).

## What intake produces

`plan_intake_work()` returns one `BoardTask` per unique requested capability,
status `available`, no `depends_on`, no owner. Capabilities whose name is
review-shaped (`*_gate`, or containing `review`) are flagged
`requires_review=True` so reviewers are discoverable as their own work.

This is deliberately *not* decomposition. Intake records which capabilities the
mission needs; it does not sequence them or choose who runs them. Ordering and
ownership remain the colony's, which is why no task here carries an agent.

## Rejection codes

| Code | Meaning |
| --- | --- |
| `contract_version_unsupported` | producer speaks another contract version |
| `payload_must_be_object` | not a mapping |
| `producer_not_authorized` | caller is not in `TRUSTED_PRODUCERS` |
| `producer_identity_asserted_differs_from_caller` | payload claims another producer |
| `workspace_scope_mismatch` | payload or caller workspace missing/mismatched |
| `idempotency_key_missing_or_too_long` | no stable key |
| `objective_missing_or_too_long` | no objective |
| `expected_outcome_missing_or_too_long` | no expected outcome |
| `requested_capabilities_invalid` | empty, wrong type, oversized, or blank entry |
| `priority_invalid` | not low/normal/high/critical |
| `authorization_reference_missing` | no approval reference recorded |
| `references_invalid` / `constraints_invalid` | wrong type or oversized |
| `plan_binding_required_by_current_schema` | store requires `plan_id`; none supplied |
| `idempotency_key_reused_with_different_request` | key reused for different content |
| `admission_refused_by_store` | durable admission returned no result |

Every receipt reports `grants_execution_authority: false` and
`grants_publish_authority: false`. There is no field an engine can set to change
that.

## Schema change needing separate review

`director_missions.plan_id` is `NOT NULL REFERENCES director_strategic_plans(plan_id)`
(`migrations/176_director_mission_runtime_and_event_journal.sql`). Admission via
`store.admit_workspace_mission` therefore requires a Director plan artifact.

Intake does not fabricate one. A sink that requires plan binding refuses with
`plan_binding_required_by_current_schema`. Making the colony the mission origin
for real requires a **separate, reviewed migration**: either make `plan_id`
nullable for colony-originated missions, or introduce an intake provenance
column instead of a plan FK, plus a corresponding `stage_director_mission_v2`
variant. That is a schema decision with its own blast radius and is deliberately
not taken here.

## Adoption mapping per native engine

| Engine | Today | Target intake call |
| --- | --- | --- |
| `scheduler` | delegates to Director route with `automation_job_id` | `submit()` with `authorization_ref` from the schedule slot; capability chain from the schedule definition |
| `brand_scheduler` | BrandScheduler publish path (unchanged) | unchanged for routine publishing; may submit mission intent for non-routine brand work |
| `kdo_system_testing` | runs its own probes | `submit()` with capability `kdo_system_testing` and the target as `context_refs` |
| `engineering_worker` | build/admission flow | `submit()` once the planner contract lands |
| `director` | mission admission owner | becomes a producer like any other, plus `strategic_planning` on request |

Routing a producer through intake must not change its publishing behaviour:
routine scheduled and manual publishing continue on the existing BrandScheduler →
governed outbox → Action Kernel path. Intake never publishes and the colony loop
never publishes.

## Known limitations

1. Not wired: no route, no service, no engine calls `submit()` yet.
2. No durable adapter: `MemorySink` in tests only. The real adapter would wrap
   `store.admit_workspace_mission` and is blocked by the `plan_id` decision above.
3. Idempotency state is in-process (`MissionIntakeService._accepted`). Across
   restarts it relies on the store's `(workspace_id, idempotency_key)` admission
   ledger, which is exactly why the durable adapter is the next step rather than
   an optional one.
4. Concurrency is serialized per service instance by an `asyncio.Lock`; the
   cross-process guarantee must come from the database, not this lock.
5. Capability names are not validated against the workforce registry; an unknown
   capability produces claimable work nobody can claim. That should become a
   `proposed_gaps` check when wiring.

## Colony admission without a Director plan — design, blocked pending review

Status: **designed, not implemented, not applied.** No migration was added in
this step. Inspecting the schema turned up four facts that make a guessed
migration unsafe.

1. `director_missions.plan_id` is `NOT NULL` and FK-bound to
   `director_strategic_plans` (`migrations/176_...sql`).
2. `director_mission_admissions.plan_id` is **also** `NOT NULL`
   (`migrations/177_director_mission_admissions.sql`, re-declared by
   `178_director_mission_admission_scope_contract.sql`). The ledger, not just the
   mission row, carries the plan.
3. `stage_director_mission` rejects a null plan explicitly:
   `OR p_plan_id IS NULL ... RETURN error`. So the existing atomic RPC cannot be
   reused for a planless mission; a new function is required.
4. The identity check inside `stage_director_mission_v2` is
   `mission_row.plan_id <> p_plan_id`. With both sides NULL that evaluates to
   NULL, so the conflict check would **silently pass** instead of raising
   `director_mission_identity_conflict`. Any planless variant must use
   `IS DISTINCT FROM`.

Smallest backward-compatible shape, for review:

```sql
ALTER TABLE public.director_missions            ALTER COLUMN plan_id DROP NOT NULL;
ALTER TABLE public.director_mission_admissions  ALTER COLUMN plan_id DROP NOT NULL;

CREATE OR REPLACE FUNCTION public.stage_colony_mission(
    p_workspace_id TEXT, p_idempotency_key TEXT, p_mission_id TEXT,
    p_request_fingerprint TEXT, p_tasks JSONB,
    p_origin_engine TEXT, p_contract_version TEXT
) RETURNS JSONB LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$ ... $$;   -- admission ledger row with NULL plan, mission row with NULL plan,
                -- origin recorded in state_snapshot (no new column), then
                -- append_director_mission_event with actor_type 'colony',
                -- identity check using IS DISTINCT FROM
REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION ... TO service_role;
```

Why this is additive: `DROP NOT NULL` only relaxes; existing Director rows keep
their plan and the FK still validates every non-null value. A **new** function
leaves `stage_director_mission`/`_v2` untouched, so Director-admitted missions
and the scheduler hold path keep their exact semantics. Origin travels in
`state_snapshot`, so no extra column and no redundant table.

Why it was not written here: no PostgreSQL is reachable in this sandbox (no
`psql`, no `<secret-hidden>` daemon), so the plpgsql could not be executed even
once. Shipping ~60 lines of unrun SECURITY DEFINER code that sits on the mission
admission path is guessing, and the trigger pair
(`guard_director_mission_state_update`, `guard_director_mission_event_insert`)
means a subtly wrong sequence number or scope check fails at runtime, not at
review.

### Hold / rejection reason mapping (for the eventual consolidation)

| Scheduled hold reason | Intake reason code |
| --- | --- |
| hold: brand not active | `brand_inactive` (to add) |
| hold: slot already claimed | `idempotency_key_reused_with_different_request` |
| hold: capability unavailable | `capabilities_not_declared_in_workforce` |
| hold: workspace mismatch | `workspace_scope_mismatch` |
| hold: unverified producer | `producer_not_authorized` |

`record_director_scheduled_mission_intake_hold` stays the compatibility layer
beneath the contract; the scheduler keeps calling it until the mapping is proven.
