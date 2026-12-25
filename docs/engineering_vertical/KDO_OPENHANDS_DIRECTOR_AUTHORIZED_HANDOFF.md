# KDO engineering vertical - Director-authorized OpenHands handoff (Phase 3)

Status: **implemented, not activated.** `KDO_OPENHANDS_CLOUD_ENABLED` is still off,
migration 243 is **not applied**, no environment, Render service, schedule or
secret was changed, and no provider result ingestion or cancellation exists.
This document records exactly what the handoff does, which existing authority
contract it rides, and what is still missing.

| File | Role |
| --- | --- |
| `services/kdo_engineering_openhands_dispatch_authority.py` | Director need intake + the Director-authorized handoff |
| `services/kdo_engineering_openhands_dispatch.py` | merged dispatch facade (PR #942), unchanged |
| `services/kdo_engineering_openhands_links.py` | merged durable link store, unchanged |
| `services/action_kernel.py` | governed execution boundary, unchanged |
| `core/decision_gate.py` | Director decision authority, unchanged |
| `services/kdo_engineering_governed_actions.py` | Director -> Action Kernel bridge, unchanged |
| `tests/engineering_vertical/test_openhands_dispatch_authority.py` | 57 offline tests |

No new provider client, queue, worker, store, migration or HTTP route was added.
The single existing dispatch route is untouched and remains operator-only; the
Director path below is an internal service seam, not a second endpoint.

## 1. What this phase adds

Two entry points, both additive:

### 1.1 Intake: a Director engineering need becomes a scoped task

`intake_engineering_need_from_mission(store=..., tasks_repo=..., mission_id=...,
task_id=..., workspace_id=..., actor_id=..., tenant_id=None)`

- Reads the mission task through the Director's own store
  (`MissionRuntimeStore.get_workspace_task`, the same call site the Director API
  uses), so scope comes from the store query and the persisted row, never from a
  caller field. The single identifier rule in section 2 applies here first.
- Re-asserts the scope the store already enforced: `row.workspace_id`,
  `row.scope_type == "workspace"`, `payload.workspace_id`,
  `payload.scope_type`, `payload.mission_id`.
- Derives the objective and acceptance criteria from the persisted mission task
  payload (`description`/`title`, `success_criteria`). Missing criteria is a
  blocked state, not an invented default.
- Creates a `PROPOSED` `EngineeringTaskContract` in the existing durable
  engineering task repository. A `PROPOSED` task grants nothing: dispatch still
  requires a submitted plan, a human approval, a verified GitHub binding and the
  Director authorization contract.
- Reads only an allowlist of payload keys (`description`, `title`,
  `success_criteria`, `capability`, `sector`). A payload carrying
  `repository_ref`, `base_revision`, `repository_binding`, `plan_review`,
  `authority_granted`, `execution_requested` or `approved` cannot influence the
  created task; a test asserts this.
- Identity is deterministic (`uuid5` over tenant/workspace/mission/task plus a
  deterministic idempotency key), so repeated intake returns the same task
  instead of creating a second one.

### 1.2 Handoff: the Director authorizes, the Action Kernel executes

`authorize_and_dispatch(workflow=..., action_kernel=..., openhands_service=...,
task_id=..., tenant_id=..., workspace_id=..., actor_id=..., authority_source=...)`

The chain is the existing canonical one, reused rather than re-implemented:

| Step | Existing contract |
| --- | --- |
| Caller is not advisory intelligence | `authority_source` must be `director_authorization`; the advisory set is refused before any read |
| One scope identifier | `_resolve_tenant_scope`: `tenant_id is workspace_id`; a missing workspace or a differing tenant is refused before any read (section 2) |
| Caller identity | `workflow._require(actor, "dispatch_openhands_task", tenant, workspace)` (`Phase162Error` on denial) |
| Task scope | `workflow.tasks.get(task_id, tenant_id=..., workspace_id=...)` |
| Approved plan digest/reviewer, verified GitHub binding, immutable base revision | `trusted_scope_from_task(..., dispatchable=True)` (PR #939) |
| Durable human approval | `workflow.workspaces.get_plan_review(...)`: `decision == approved`, `plan_digest`, `reviewer_id` must all match the task evidence |
| Director authorization | `resolve_or_mint_director_decision(...)` -> DecisionGate decision, `source=DIRECTOR_AUTO`, bound to a canonical parameter digest |
| Governed execution | `execute_council_governed_engineering_action(...)` -> `ActionKernel.execute` -> DecisionGate revalidation + atomic consumption -> handler |
| Durable receipt | injected authoritative receipt verifier, as required by `admit_approved_build` |
| Provider call | the merged `OpenHandsDispatchService.dispatch` inside the Action Kernel handler |

The registered contract is one high-risk action:

```python
ActionContract(
    action_type="kdo_engineering_openhands_dispatch",
    risk_level="high",
    requires_approval=True,
    inline_with_decision=True,
    decision_action="kdo_engineering_openhands_dispatch",
    required_parameters=(tenant_id, workspace_id, task_id, plan_digest,
                         base_revision, approved_by),
)
```

`inline_with_decision=True` is the same pattern `publish_content` and
`website_publish` use: a governed action may execute at the authorization
boundary only when a fresh decision was supplied, revalidated and atomically
consumed immediately before the handler. A decision minted for any other action,
workspace, or parameter digest cannot authorize it.

The DecisionGate decision is bound to the plan digest **and** the immutable base
revision, so a changed plan or a moved branch requires a new decision. The
Action Kernel intent key is deterministic
(`kdo-openhands-dispatch:{tenant}:{workspace}:{task}:{digest}:{base_revision}`),
so an exact retry replays its own consumed approval and nothing else can reuse it.

### 1.3 What the handoff never does

The response restates the invariants on every path:
`dispatch_authorized=false`, `execution_authority_granted=false`,
`publish_authorized=false`, `authoritative=false`,
`verification_status="not_verified"`, `task_lifecycle_modified=false`.

Nothing here completes a task, approves a plan, marks verification PASS, merges,
deploys, publishes or grants authority. The task row is asserted unchanged after
a successful handoff. Provider output stays untrusted evidence.

## 2. One scope identifier: `tenant_id` is `workspace_id`

KDO has a single scope identifier and no separate tenant id or tenant registry.
This module preserves that:

- `authorize_and_dispatch` and `intake_engineering_need_from_mission` accept
  `tenant_id=None` and then use the workspace id. Supplying a `tenant_id` that
  differs from `workspace_id` is refused **before any store read** with
  `openhands_dispatch_tenant_workspace_mismatch`; a missing or blank workspace is
  refused with `openhands_dispatch_scope_required` (`missing_contract: workspace
  scope`).
- The persisted task is re-checked: a row whose `tenant_id` and `workspace_id`
  disagree is refused with `openhands_dispatch_tenant_workspace_invariant_violated`
  before the plan or repository binding is examined.
- The derived dispatch scope (`trusted_scope_from_task`) is re-checked the same
  way, and the Action Kernel envelope (`tenant_id`, `workspace_id`) plus the
  DecisionGate metadata carry the same single value.
- The merged dispatch facade also fails closed, because it resolves the task by
  the exact tenant/workspace pair; a mismatched envelope simply finds no task.

A test asserts the mismatch path performs zero task-store reads, mints no
decision, and calls no provider.

## 3. `queued` is refused

`trusted_scope_from_task` accepts `planned` and `queued`, but the merged dispatch
service only dispatches `planned`. This module mirrors that pre-flight: a
`queued` task has already entered the internal build lane, so a second external
execution of the same revision would duplicate work. The pre-flight runs before
any decision is minted, so a refusal consumes no authority.

## 4. Blocked states (stable reason codes)

Every refusal returns `status="blocked"`, `dispatched=false`,
`provider_called=false`, and the exact `blocked_reason` plus a
`missing_contract` description of what is absent.

| Reason code | Meaning |
| --- | --- |
| `openhands_dispatch_advisory_authority_rejected` | an advisory/AI Brain/model/Council source tried to authorize a handoff |
| `openhands_dispatch_authority_source_required` | missing or unrecognized `authority_source` |
| `openhands_dispatch_scope_required` | anonymous actor, or blank/oversized workspace/task/mission scope |
| `openhands_dispatch_tenant_workspace_mismatch` | a supplied `tenant_id` differs from `workspace_id` |
| `openhands_dispatch_tenant_workspace_invariant_violated` | a persisted task or derived scope has `tenant_id != workspace_id` |
| `openhands_dispatch_service_unavailable` | no dispatch service composed |
| `openhands_cloud_provider_disabled` | `KDO_OPENHANDS_CLOUD_ENABLED` is off |
| `openhands_dispatch_workflow_authorization_denied` | the workflow gate refused this actor for this scope |
| `openhands_dispatch_task_not_found` | no task in the exact tenant/workspace scope |
| `openhands_dispatch_task_state_not_dispatchable` | not `planned` (including `queued`) |
| `openhands_cloud_task_not_plan_approved` / `openhands_cloud_plan_not_approved` / `openhands_cloud_plan_digest_mismatch` / `openhands_cloud_plan_reviewer_required` / `openhands_cloud_repository_binding_unverified` | trusted-scope derivation refused the persisted task |
| `openhands_dispatch_durable_plan_approval_required` | no durable plan review record |
| `openhands_dispatch_durable_plan_approval_mismatch` | durable review disagrees with the task evidence (digest or reviewer) |
| `openhands_dispatch_contract_not_registered` | the Action Kernel contract is missing or weaker than required |
| `openhands_dispatch_contract_service_mismatch` | the registered contract is bound to a different dispatch service |
| `openhands_dispatch_decision_gate_required` | no Director DecisionGate |
| `openhands_dispatch_receipt_verifier_required` | no authoritative receipt verifier |
| `openhands_dispatch_decision_binding_failed` | the Director decision could not be minted or reused |
| `openhands_dispatch_director_authorization_not_accepted` | the kernel answered `approval_required` / `governance_required` |
| `openhands_dispatch_failed_before_provider_mutation` | clean refusal (for example the task revision is already recorded differently); carries `dispatch_error` |
| `openhands_dispatch_receipt_not_verified` | the kernel ran but the receipt could not be read back |
| `openhands_dispatch_outcome_uncertain` | ambiguous outcome; `reconciliation_required=true`, never retried automatically |
| `openhands_dispatch_scope_mismatch` | the provider scope drifted between authorization and execution |
| `openhands_dispatch_authority_claim_rejected` | a provider projection claimed authority; surfaced as uncertainty |
| `director_mission_task_not_found` / `director_mission_task_scope_mismatch` / `director_mission_task_objective_required` / `director_mission_task_acceptance_criteria_required` / `director_need_intake_conflict` | intake refusals |

## 5. Exactly-once and replay

Three independent layers, all exercised by tests:

1. **Action Kernel intent + execution ledger.** The idempotency key is
   deterministic per task revision. A replay finds the recorded intent and the
   ledger returns the recorded receipt without invoking the handler. Reported as
   `status="replayed"`, `provider_called=false`,
   `evidence_source="durable_execution_ledger_replay"`, with the recorded
   `provider_object_id`.
2. **DecisionGate consumption.** The decision is consumed once per intent key;
   `require_for_action`/`consume_for_action` allow replay only for the same
   workspace, action, consumption key and parameter digest.
3. **Durable conversation link store (migration 243).** One row per
   `(tenant, workspace, task)` records the approved plan digest and base
   revision. A different digest or revision is refused as
   `openhands_conversation_link_stale` instead of creating a second conversation.

Restart behaviour: a fresh process with a fresh kernel and a fresh task store,
but the same durable link store, performs **no** second provider POST. The test
`test_replay_after_restart_reuses_the_durable_link` asserts exactly one POST
across both processes.

## 6. Why the Director may authorize this

The prompt asks for KDO-internal Director authorization rather than an operator
manually calling the merged route. The authority is not a model opinion:

- the plan was submitted and **approved by a human reviewer**, recorded durably
  with a plan digest and reviewer id;
- the task carries a **verified GitHub binding** whose commit equals the
  immutable base revision;
- the Director decision is minted from that durable approval record and is bound
  to the exact plan digest, base revision, repository, tenant, workspace and task;
- the Action Kernel revalidates and consumes it immediately before the handler.

Intelligence (AI Brain, cognition, model proposals, Council) can inform the
decision but never authorizes it: those sources are refused before any store
read, and the Council bridge itself already refuses Council-only authority.

## 7. Not implemented in this phase

- **Provider result ingestion.** A finished conversation produces no KDO
  evidence record. The status route still reports provider state only.
- **Cancellation / stop.**
- **Automatic reconciliation** of an uncertain dispatch or a stale plan link.
  Both are operator actions by design.
- **Repository binding from intake.** Intake creates no repository, branch or
  base revision; those still come from the existing governed binding flow, which
  is why an intaken task that has an approved plan but no verified binding is
  blocked at `openhands_cloud_repository_binding_unverified`.
- **A production host composition.** Nothing in `main.py`, the console provider
  or a Render service registers this contract, so the Director path is inert
  until an operator composes it. That is deliberate: the integration must not be
  activated before the auth-header question is settled.

## 8. Pre-activation blockers (unchanged)

1. `KDO_OPENHANDS_CLOUD_ENABLED` is off everywhere.
2. Migration 243 is not applied, so the durable link store has no table and every
   dispatch fails closed.
3. The provider auth header is unresolved (`Authorization: Bearer` per the usage
   guide vs `X-Access-Token` per the served OpenAPI). See
   `KDO_OPENHANDS_CLOUD_DISPATCH.md` section 4. The non-mutating readiness probe
   settles it with a real key; no key is guessed or added here.
4. A production composition of the contract is still required (section 6).

## 9. Test coverage

`tests/engineering_vertical/test_openhands_dispatch_authority.py`, 57 offline
tests: advisory/unknown authority sources, anonymous and out-of-scope callers,
the tenant/workspace single-identifier invariant (mismatch before any read,
missing workspace, tenant defaulting, an invariant-violating persisted row),
cross-workspace tasks, missing/mismatched durable plan reviews,
unapproved plans, digest mismatches, unverified repository bindings, missing
contract/decision gate/receipt verifier/service, disabled provider, `queued`
refusal, exactly-once dispatch, in-process replay, restart replay, autorun
handling, decision binding to the plan digest, provider authority-claim
rejection, and intake (scope derivation, payload authority rejection,
idempotency, missing criteria/objective, anonymous actor, unreadable stores).

Local run:

```
python -m pytest -q tests/engineering_vertical/test_openhands_dispatch_authority.py
# 57 passed
```

Full `tests/engineering_vertical` run: 786 passed, 30 skipped, 9 failed - the
same 9 pre-existing failures (`test_agent_team.py`, `test_daytona_provider_host.py`,
`test_trusted_worker_host.py`) that also fail on a clean `staging` worktree.
