# KDO Mission Execution Authority

Status: WP3 implementation. No migration, feature flag, worker activation, or
production configuration change is part of this document.

## Problem

Director had two execution paths for mission work:

- Legacy `Director._execute_async()` in `services/director/core.py`.
- Durable Mission Runtime v2 in `services/director/orchestration/runtime.py`.

Mission admission was verified while staging work, but the legacy task path did
not re-check it at execution time. A task restored from `director_tasks` could
therefore run without proving that its mission had admitted that task. The v2
runtime also relied on its snapshot load and task lookup, without a single
explicit authority statement shared with the legacy path.

DecisionGate remains the independent authorization authority. The Action Kernel
remains the governed execution boundary. Director coordinates work; it must not
grant authorization.

## Canonical authority flow

```text
operator / KCPG / detector
        |
        v
Director coordination and proposal
        |
        v
mission admission
  - legacy: director_mission_admissions (workspace + mission + task_ids)
  - v2:     director_missions (scope, status, task_ids; workspace missions
            also carry the legacy admission FK)
        |
        v
MissionExecutionAuthority
  - verifies admission, task membership, mission status, and execution owner
  - fails closed on missing/blank decision context for governed modes
  - never mints a decision or executes a handler
        |
        v
DecisionGate (independent authorization)
        |
        v
Action Kernel (governed execution / durable outbox)
        |
        v
provider / connector / reconciliation
```

## One owner per mission

`MissionExecutionAuthority` resolves the execution owner before dispatch:

| Evidence | Execution owner | Legacy Director task path | v2 adapter path |
| --- | --- | --- | --- |
| `director_missions` row exists | Mission Runtime v2 | Denied: `canonical_mission_runtime_owns_execution` | Allowed only when status is active and task is in `task_ids` |
| Only `director_mission_admissions` row exists | Legacy Director | Allowed only when task is in the admission `task_ids` | Denied: no v2 mission aggregate |
| Approved proposal, no mission | Proposal compatibility path | Existing `GovernedExecutionRouter` + governed handoff | Not a mission execution |
| No mission and no proposal | Non-mission compatibility path | Existing read-only/legacy governance | Not a mission execution |

A v2-owned task is never mutated or persisted by the legacy path. The legacy
Director records the task in a process-local deferred set and publishes
`mission_execution_owner_v2`; the durable runtime remains the only writer.

## Enforcement points

1. `Director._execute_async()` calls `MissionExecutionAuthority.require_task()`
   before the engine-signal, proposal, or handler branch.
2. `MissionOrchestrationRuntime.execute_approved_task()` and
   `execute_agent()` call `require_mission()` before dependency checks,
   capacity reservation, event commits, or adapter lookup.
3. `MissionOrchestrationRuntime.answer_engine_question()` calls
   `require_mission()` before committing the answer-dispatch claim or invoking
   the recipient adapter.
4. `AdapterRegistry.invoke()` runs the authority guard before any native
   adapter invocation. This is the final boundary and covers future callers.
5. `Director.execute_capability()` refuses a mission-staged capability with
   `mission_execution_requires_orchestration`, so the manual platform endpoint
   cannot become an alternate admission path.
6. `Director.execute_capability()` refuses an `action_kernel` capability with a
   missing or blank `decision_id`.
7. `ActionKernel` normalizes `decision_id` in `_build_intent()` and inline
   `execute()`. Blank or whitespace-only values are treated as absent and
   cannot authorize an inline execution, durable enqueue, approval, or worker
   drain.
8. `ActionKernel.process_outbox_row()` revalidates every governed durable row
   through `DecisionGate.require_for_action()` after lease ownership is
   established and immediately before the executor can invoke the handler.
   Approval metadata and a non-blank `decision_id` are never sufficient.
9. `ActionKernel.approve()` validates the exact decision before promoting a
   durable row to `pending`; execution revalidates again so a decision revoked
   after approval still fails closed.
10. Decision-denial holds are lease-fenced (`status = 'processing'` and the
    current `lease_token`), and approval metadata is cleared on the hold.

## Durable outbox decision binding

The durable path uses the contract's `decision_action` as the canonical
DecisionGate action name when present (`publish_content` and `website_publish`
bind to `publish`). Otherwise it uses the registered action type. The decision
must exist, be approved, be active (not revoked, consumed, or expired), and be
bound to that action and workspace. If handler parameters also carry a
`decision_id`, it must match the intent's authoritative decision exactly. A
gate that is missing, unavailable, or raises is treated as a denial.

This preserves the existing DecisionGate semantics, including the
secret-authenticated `species_override` contract. It does not add a second
authorization path, mint decisions, or bypass the Action Kernel.

## Human-only fallback for mission mutations

Until the signed Director workload identity, persistent Agent Registry grants,
and proof-of-possession/replay controls are implemented, workspace mission
mutation and dispatch endpoints require a verified human workspace operator
(`principal_type=human`, `auth_method=supabase_jwt`, matching workspace,
operator/admin/owner role). The same check protects canonical task approval.
A workspace API token or the shared species/Gateway service credential alone
cannot impersonate a human or trigger agent registration, agent execution, or
worker-wave dispatch. KCPG may still authenticate the service hop, but its
short-lived signed human actor envelope must resolve to the human principal.

Read-only mission projections and swarm planning remain separate. This is a
temporary least-privilege boundary, not the final autonomous dispatch identity.
The future Director workload principal must use its own signed scopes and
registry grants; it must not be projected as a human actor.

## Mission Control admission visibility

The read-only Mission Control projection derives its admission summary from the
persisted `mission.admitted` event. A workspace-policy receipt with
`admission_decision=auto_admit` and `approval_mode=none` is shown as requiring
no human admission approval. This does not imply task execution authority or
external-action permission; both remain false.

Workspace-native plans are loaded by the exact workspace ID and workspace plan
ID and projected separately from platform strategic plans. The mission index
keeps its legacy-compatible column selection so deployments that have not yet
applied migrations 215-216 continue to list existing missions.

## Fail-closed rules

- Missing mission admission: denied.
- Task not listed in the admission or mission `task_ids`: denied.
- v2 mission status not in `admitted`, `queued`, `running`: denied.
- Workspace/platform scope mismatch: denied.
- Admission store read failure: denied as
  `mission_authority_store_unavailable`.
- Governed mode (`action_kernel`, `proposal_action_kernel`, or high/critical
  `legacy_direct`) without a non-blank decision id: denied.
- Blank or whitespace-only decision ids are never authorization.
- Durable governed actions are denied when the decision is unknown,
  unapproved, revoked, consumed, expired, action-mismatched,
  workspace-mismatched, or when the DecisionGate is unavailable or raises.
- A decision revoked after approval is denied at execution time.
- A v2-owned mission is never executed by the legacy Director path.

## Workspace-native admission receipts

Workspace missions created through the policy-controlled Scheduler-to-Director
path use the separate `director_workspace_mission_admissions` receipt and
the mission's `workspace_plan_id` /
`workspace_admission_idempotency_key` references. They do not create or
borrow rows in the legacy strategic-plan admission ledger.

`MissionExecutionAuthority` now resolves that exact receipt by both
workspace ID and admission idempotency key. It verifies the mission ID, plan
ID, task membership, `auto_admit` decision, `none` approval mode,
workspace-policy provenance, action type, and matching positive policy
revision. An incomplete reference pair, missing receipt, cross-workspace
receipt, task mismatch, or any approval-required receipt is denied.

This currently recognises only the implemented low-risk
`scheduled_content_research` policy admission. It does not treat a
workspace-native admission as task approval, execution permission for a
governed capability, Action Kernel approval, publishing permission, or
deployment permission. The native adapter boundary remains advisory/read-only;
governed execution still requires its existing independent authorization.

The lookup is read-only and uses the existing mission-authority store. It adds
no table, migration, token, or alternate identity system. Legacy strategic-plan
admissions retain their original lookup and behavior.

## Compatibility

- Legacy mission admissions remain valid and are the owner when no v2 mission
  aggregate exists.
- Workspace-native v2 missions use their own exact workspace admission receipt;
  they never require a synthetic legacy strategic-plan admission row. If the v2 relation is absent in an environment that has not
  received the schema, the authority treats it as absent and falls back to the
  legacy admission. Other read failures remain fail-closed.
- Proposal-backed, read-only, and non-mission compatibility paths keep their
  existing governance. They are not retroactively given a mission admission.
- No Render service, Procfile, feature flag, migration, or worker lifecycle was
  changed.

## WP6 follow-up

Readiness/projection changes are intentionally out of WP3 scope. A later
readiness work package should expose the authority decision and ownership
reason in mission/task projections so operators can distinguish:

- v2-owned mission tasks deferred by the legacy path;
- legacy admission denials;
- decision-context denials;
- store-unavailable fail-closed states.

Until then, the denial reason is carried in the task error/result and the
`mission_execution_denied` or `mission_execution_owner_v2` event.

## Evidence

Focused regression tests:
`tests/test_wp3_mission_execution_authority.py` and
`tests/reliability/test_wp3_durable_outbox_decision_authorization.py`.
Related suites: Director mission/runtime, worker-wave, Director governance, and
reliability/outbox tests.
