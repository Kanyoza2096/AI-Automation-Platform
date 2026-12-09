# Scheduler-to-Director Mission Delegation

## Architecture boundary

The Scheduler decides **when** a scheduled content slot is due. It creates a durable, tenant-scoped request and does not own content generation, images, quality checks, or publishing. Director decides what proposal is justified and which registered advisory specialists may contribute. Swarm Runtime remains the bounded execution substrate after a separate, valid mission admission. Governance and the Action Kernel remain the only path to consequential external actions.

This implementation adds two safe integration slices: durable request intake and workspace-scoped proposal generation. It deliberately does **not** admit a mission, create canonical Director tasks, spawn runtime agents, or publish content.

## Request and proposal flow

1. The brand scheduler obtains or reuses the existing durable `automation_jobs` row for the scheduled slot.
2. When `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=true`, and only for scheduled slot sources (`scheduled`, `queued_retry`, `dead_letter_retry`), it creates the deterministic `kdo.director.scheduled-content-mission-request.v1` envelope.
3. The request event is persisted in the existing durable `events` table before the Scheduler acknowledges the slot. The feature flag defaults to `false`.
4. EventConsumer validates the request and calls the service-role-only `record_director_scheduled_mission_request` RPC. This receipt is not mission admission.
5. Director claims the received request with a bounded processing lease. A second consumer cannot process the same live claim concurrently; failed processing releases the lease, and abandoned claims become available after expiry.
6. Director reads the brand through the exact `workspace_id + brand_id` scope and projects only approved editorial fields. Credentials, social-account tokens, and unrelated metadata are not passed to the planner.
7. Director constructs a bounded plan using only registered **workspace-scoped** advisory adapter/capability pairs. The current registry includes Content Intelligence research and Condition Engine brand-health analysis. Platform-wide Meta Engine is excluded from workspace proposals. No unregistered creative, image, publishing, or action capability is invented.
8. Director assesses a candidate specialist roster against each task's exact allowed engine/capability pair. `plan_swarm` bounds the preview by the existing eight-agent, four-parallel-agent, three-per-task, and 12,000 estimated-token limits.
9. A tenant-scoped proposal is persisted in `director_scheduled_mission_proposals`. It is marked `review_required` or `blocked`, with `authority=none`, `advisory_only=true`, `execution_started=false`, `tasks_created=false`, `mission_admitted=false`, `agents_spawned=false`, and `external_actions_authorized=false`.
10. Authenticated workspace users can read their proposals through:
   - `GET /scheduled-mission-proposals`
   - `GET /scheduled-mission-proposals/{proposal_id}`

The `proposal_scope_id` used during roster assessment is an ephemeral correlation label only. It is not written to `director_missions` and is not a canonical mission identifier.

## Tenant, replay, and governance controls

- The Scheduler delegation flag is off by default; the existing Scheduler workflow remains unchanged until explicitly enabled.
- The inbox is idempotent per workspace and existing automation-job slot key. Request fingerprints detect request mutation.
- Proposal creation uses a separate service-role-only claim/save/release RPC contract and a durable lease. A duplicate event returns the already persisted proposal instead of regenerating it.
- Brand identity is rechecked against the exact workspace when a reviewable proposal is committed. A missing or inactive brand creates a blocked record where the request can still be safely archived.
- The proposal read API always derives workspace scope from the authenticated request context and filters every query by that workspace. It does not accept a workspace ID from the caller's query or body.
- The proposal's candidate roster contains assignments only. It does not call `runtime.spawn_swarm`, `run_spawned_wave`, or `runtime.execute_agent`.
- External actions remain unauthorised. The current proposal processor does not call Content Engine generation, Image Engine, social integrations, or the Action Kernel.
- No Scheduler recommendation or Director proposal grants approval or execution authority.

## Why mission admission remains separate

The current canonical workspace strategic-plan path has two distinct approval scopes: strategic-plan approval and mission-admission approval. That is an existing contract for that path; it is **not** a universal rule that every Director mission, scheduled content slot, or external action must receive two human approvals.

The scheduled-content path must preserve the existing Brand Scheduler's pre-authorised routine publishing behaviour. It must not inherit the strategic-plan approval gates merely because its work is represented as a Director mission. Admission must evaluate the operation against tenant policy and existing granted authority: routine, bounded, reversible work may be admitted automatically when explicitly covered by policy; actions outside that authority are escalated for the approval level required by their risk. Single- and dual-human approval remain available for operations whose policy requires them. No approval is inferred from a proposal or from a scheduler event.

The current proposal processor is intentionally non-executing. Before it can become an execution path, the next increment must define a tenant-scoped mission-plan/proposal conversion and a policy decision contract. The existing strategic-plan persistence model is platform-scoped, so it must not be reused as tenant storage. Any use of the existing `stage_director_mission_v2` path must respect its current approval contract; an appropriately governed automated-admission path must be added explicitly rather than weakening or bypassing that contract. A separate least-privilege Director workload identity is still required before automated worker-wave dispatch; a generic service token must never impersonate a signed human operator.

## Remaining work before full scheduled content delegation

1. Add a dedicated text-only content-drafting adapter with no image rendering, publishing, or content-history mutation. Register it explicitly with workspace scope and prove its output contract.
2. Persist workspace admission policies and admission receipts, then atomically convert an eligible tenant proposal into canonical workspace mission/task records. The pure policy evaluator and plan converter now exist; durable persistence, policy administration, and the transactional conversion RPC remain outstanding.
3. Establish a least-privilege signed Director workload identity for policy-authorised swarm assessment, agent spawn, and bounded worker-wave dispatch. Do not weaken the human workspace operator API routes.
4. Dispatch only tasks whose canonical dependencies are ready. Use the existing bounded concurrent worker-wave runner and durable mission journal.
5. Project proposal → approval → mission → task → worker-wave → evidence → review states into Mission Control.
6. Keep all external publication behind the existing Guardian/Governance/Action Kernel route with its independent authorisation and receipt checks.

## Rollout sequence

1. Review and merge the code with `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=false`.
2. Apply migrations in order:
   - `212_director_scheduled_mission_request_inbox.sql`
   - `213_director_scheduled_mission_proposals.sql`
   - `214_director_workspace_admission_policy.sql`
3. Verify RLS, service-role grants, claim/release lease behaviour, idempotent proposal persistence, and workspace isolation using a disposable database.
4. Confirm proposal intake with controlled non-publishing requests. Verify the exact proposal receipt and inspect it through the workspace-scoped read API.
5. Only after those checks, explicitly enable the Scheduler delegation flag for an approved limited rollout.
6. Do not enable external publication as part of proposal intake. No test post should be published.

A successful proposal intake means a durable `review_required` or `blocked` proposal exists for the correct workspace. It does not mean a mission was admitted, agents executed, or a post was published.


## Policy-based admission and tenant-scoped plan conversion (implemented foundation)

The admission contract is risk/policy based, not a universal human-approval gate:

- A missing, disabled, or malformed workspace policy fails closed.
- Automatic admission is possible only when the workspace explicitly pre-authorises the action, sets its approval mode to `none`, and the proposal stays within task, specialist, and token limits.
- A policy can require one or two human approvals for an action category. Those approvals remain distinct from mission planning.
- Content publishing, external communications, financial commitments, destructive changes, and privilege changes are never authorised by the mission-admission decision. They remain separate governed actions.
- The policy evaluator and deterministic workspace mission-plan converter are pure functions. They produce no database writes, canonical tasks, agent spawns, or execution authority. Durable workspace policy storage, owner-controlled policy administration, and atomic persistence of the workspace-owned plan/mission plus its admission receipt remain outstanding.
- The converted plan is bound to the authenticated workspace and source proposal. It is marked `admitted_pending_runtime_authority`; it is not executable until the separately designed Director workload identity and runtime authorization contract exist.

This increment is an implementation foundation, not a rollout: it does not alter the existing Brand Scheduler workflow, change feature flags, apply migrations, or authorize publishing.


## Durable workspace admission policy (implementation increment)

Migration `214_director_workspace_admission_policy.sql` adds one versioned policy per workspace and an append-only revision audit table. Writes use an optimistic revision check and a narrow service-role-only RPC; the API must derive the workspace and actor from the verified request context. Policy JSON is validated by the same pure evaluator contract before persistence. Missing policy remains fail-closed. The audit actor/reason are supplied only after the API verifies a human workspace owner/admin (or platform super-admin) identity; machine service credentials alone cannot administer policy.

The API exposes `GET /workspace/admission-policy` for the authenticated workspace and `PUT /workspace/admission-policy` for verified human owners/admins. Writes are revision-checked, carry a trusted actor ID and mandatory reason, and fail on stale revisions. Reads and writes are always bound to the workspace derived from the request context; clients cannot select another workspace. The migration is authored but **not applied**. This increment stores policy configuration only: it does not admit proposals, create missions/tasks, grant execution authority, or authorize publishing.


### Canonical conversion constraints found during implementation review

The existing canonical mission path cannot simply be called by the new policy evaluator:

- `director_missions.plan_id` is currently a non-null foreign key to the platform strategic-plan table. Workspace scheduled missions therefore need a real workspace-scoped plan record and a schema contract that does not misrepresent it as a platform plan.
- The existing `director_mission_admissions` insert trigger requires both `strategic_plan_approval` and `mission_admission` approvals. That is correct for its existing strategic-plan workflow and must not be weakened to make routine scheduled work pass.
- `stage_director_mission_v2` delegates to that approval-gated receipt path. Reusing it for policy auto-admission would either incorrectly require the two human approvals or tempt an unsafe trigger bypass.

The next migration must therefore add a separate, explicit workspace scheduled-mission plan/admission receipt contract. Its transaction must validate the persisted policy revision and proposal fingerprint, create workspace-owned plan/task/mission/event records, and write an admission receipt without granting runtime or external-action authority. The existing strategic-plan tables, trigger, and API approval flow remain unchanged. The runtime-facing mission state must remain non-executable until a separate workload-identity and dispatch authorization contract is implemented.


## Workspace-native mission persistence boundary (schema foundation)

Migration `215_director_workspace_mission_admission_contract.sql` adds tenant-scoped
workspace mission-plan and admission-receipt tables. These are separate from
`director_strategic_plans` and the legacy `director_mission_admissions`
receipt protected by the two-human strategic-plan approval trigger.

The mission aggregate now has mutually exclusive reference pairs:
- Legacy workspace strategic-plan missions continue to use `plan_id` and
  `admission_idempotency_key`.
- New workspace-native missions use `workspace_plan_id` and
  `workspace_admission_idempotency_key`.
- Platform recovery missions remain planless.

The migration preserves the old composite admission FK under an explicit
legacy constraint name and installs a new composite FK for workspace-native
receipts. Both new tables have RLS enabled and are inaccessible to browser
roles; the service role receives read access only. The plan payload check
requires advisory/non-executable state markers.

**This is a schema foundation, not the atomic conversion implementation.**
No RPC writes these tables yet, no canonical task rows are created, and no
mission is admitted by this migration. The transactional conversion remains
blocked until the runtime task-status contract is extended with a state that
means “mission admitted but not executable” without being interpreted as a
second human approval requirement or as a dispatch-ready task. Do not apply
migration 215 or enable Scheduler delegation yet.


## Atomic workspace-native mission admission (implementation increment)

Migrations `215` and `216` now provide the separate tenant-owned plan and
admission receipt path. The atomic RPC re-reads the persisted proposal and
current workspace policy under database locks, checks the policy revision,
pre-authorised action, approval mode, task/token limits, registered specialist
pairs, active brand ownership, and task dependency references.

Within one database transaction it writes the immutable workspace plan,
policy-provenance admission receipt, canonical `director_missions` aggregate,
canonical `director_tasks`, and initial `mission.admitted` journal event.
It then marks the proposal and source request admitted. Replays return the
existing receipt; policy revision changes fail closed.

Canonical task rows are created with status `planned`, not
`approval_required` and not `approved`. This preserves the distinction
between an automatically admitted advisory mission and a separately
authorised governed task action. The mission may be admitted without
granting direct execution authority, spawning agents, or authorising
external actions. The atomic RPC does not dispatch runtime workers.

The legacy `director_mission_admissions` table, its strategic-plan approval
trigger, and `stage_director_mission_v2` remain unchanged. Migration 216 makes
the legacy strategic-plan FK nullable only to permit the mutually exclusive
workspace-native plan/receipt reference pair introduced in migration 215;
existing strategic-plan references remain intact.

PostgreSQL integration coverage verifies the all-or-nothing receipt, task,
mission, and journal persistence, idempotent replay, stale-policy rejection,
and the fact that the legacy two-approval ledger is not used. These migrations
remain source-only and must not be applied to the live database until separately
authorised.


The proposal processor now invokes the admission store after durable proposal
persistence and also retries that check when an existing reviewable proposal
is encountered again. A missing/disabled policy or a policy requiring one or
two human approvals leaves the proposal review-required and creates no
mission. Only an explicit current policy revision that pre-authorises
`scheduled_content_research` with approval mode `none` can invoke migration
216's atomic RPC. A policy-revision race remains retryable. Invalid policy or
proposal data fails closed without mission creation.

This integration still does not spawn a worker wave. The created canonical
tasks remain `planned`; the advisory swarm path may later register read-only
specialists, while the governed `assign_task` path continues to require
`approval_required` and a separate approval transition. Thus policy-based
mission admission is not a substitute for task execution approval or
Action Kernel authority.
