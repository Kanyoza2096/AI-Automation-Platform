# Scheduler-to-Director Mission Delegation

> **Route status:** This document specifies the optional Director mission route. Routine scheduled and manual posts now use the BrandScheduler workflow by default. Select this mission route with `KDO_CONTENT_PUBLISHING_ROUTE=director`; the shared kill switch is `KDO_CONTENT_PUBLISHING_ENABLED=false`. The legacy Director routing flag remains a backward-compatible global hold when the new shared publishing flag is unset; explicitly set `KDO_CONTENT_PUBLISHING_ENABLED=true` to override that legacy hold for routine BrandScheduler mode.

## Architecture boundary

The Scheduler decides **when** a scheduled content slot is due. It creates a durable, tenant-scoped request and does not own content generation, images, quality checks, or publishing. Director decides what proposal is justified and which registered advisory specialists may contribute. Swarm Runtime remains the bounded execution substrate after a separate, valid mission admission. Governance and the Action Kernel remain the only path to consequential external actions.

The implemented path now includes durable request intake, workspace-scoped planning, explicit policy-based mission admission, and a separate gated Director workload dispatch. Admission creates canonical planned tasks but does not itself execute them. After admission, the processor may pass the persisted specialist roster to the signed Director workload, which assesses and runs bounded advisory worker waves. KB-grounded content missions may request a separate publish handoff after successful finalization; that handoff has its own grant and backend checks, and providers remain reachable only through the Action Kernel/outbox.

## Request and proposal flow

1. The brand scheduler obtains or reuses the existing durable `automation_jobs` row for the scheduled slot.
2. For every active brand in its owning workspace, and for scheduled slot sources (`scheduled`, `queued_retry`, `dead_letter_retry`), it creates the deterministic `kdo.director.scheduled-content-mission-request.v1` envelope. No brand-ID allowlist is consulted.
3. The request event is persisted in the existing durable `events` table before the Scheduler acknowledges the slot. This sequence applies only when `KDO_CONTENT_PUBLISHING_ROUTE=director`. The Director-route flag `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=false` disables this mission route. For backward compatibility, while `KDO_CONTENT_PUBLISHING_ENABLED` is unset it also preserves the former global safe hold. Setting the new shared flag to `true` explicitly enables the selected routine route; setting it to `false` holds both routes.
4. EventConsumer validates the request and calls the service-role-only `record_director_scheduled_mission_request` RPC. This receipt is not mission admission.
5. Director claims the received request with a bounded processing lease. A second consumer cannot process the same live claim concurrently; failed processing releases the lease, and abandoned claims become available after expiry.
6. Director reads the brand through the exact `workspace_id + brand_id` scope and projects only approved editorial fields. Credentials, social-account tokens, and unrelated metadata are not passed to the planner.
7. Director constructs a bounded plan using only registered **workspace-scoped** advisory adapter/capability pairs. The registry includes the brand Knowledge Base retrieval adapter and text-only content drafting adapter, plus the permitted Condition Engine capability. Content Intelligence/internet research is filtered out of this scheduled content planner. Platform-wide Meta Engine is excluded from workspace proposals. No unregistered creative, image, publishing, or action capability is invented.
8. Director assesses a candidate specialist roster against each task's exact allowed engine/capability pair. `plan_swarm` bounds the preview by the existing eight-agent, four-parallel-agent, three-per-task, and 12,000 estimated-token limits.
9. A tenant-scoped proposal is persisted in `director_scheduled_mission_proposals`. It remains `review_required` or `blocked` unless the current workspace policy explicitly pre-authorises `scheduled_content_research` with approval mode `none`. In that case, the processor atomically creates a workspace plan, admission receipt, canonical mission, planned tasks, and initial journal event. Admission itself still leaves task execution and external actions false.

**Policy-key compatibility note:** `scheduled_content_research` is the existing persisted admission action identifier retained for backwards compatibility; it does not mean the internet-research engine is allowed. The scheduled brand-content planner removes `content_intelligence` / `research.analyze` from its adapter catalogue and independently rejects those task types. The production workspace policy currently allows only `knowledge_base.knowledge.retrieve_brand_material` and `content_drafting.content.draft_text`, which is the intended KB-only content path.
10. For admitted content missions, the processor maps proposal task IDs to canonical mission task IDs and verifies the persisted specialist roster. Dispatch additionally requires the global workload-dispatch flag, an active brand resolved inside the request's workspace, and a fresh signed Director workload identity with live registry grants. The retired `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS` variable is ignored. The workload performs bounded swarm assessment and worker waves in dependency order; missing specialists or grants fail closed and remain visible for reconciliation.
11. After successful advisory finalization, an eligible mission with both the exact Knowledge Base retrieval and text-drafting tasks may request the separate `director:publish_handoff` capability. The backend independently validates the durable trigger receipt, task manifest, KB evidence, draft, brand settings, schedule limits, and Action Kernel/outbox path. A missing handoff grant holds publication without blocking mission execution.
12. Authenticated workspace users can read their proposals through:
   - `GET /scheduled-mission-proposals`
   - `GET /scheduled-mission-proposals/{proposal_id}`

The `proposal_scope_id` used during roster assessment is an ephemeral correlation label only. It is not written to `director_missions` and is not a canonical mission identifier.

## Tenant, replay, and governance controls

- The optional Director mission route is available for every eligible active brand in its owning workspace; no per-brand allowlist is consulted. `KDO_CONTENT_PUBLISHING_ROUTE=director` selects this path. The separate Director flag controls only this route; the global `KDO_CONTENT_PUBLISHING_ENABLED=false` flag holds all publishing. The default `brand_scheduler` route uses the durable BrandScheduler workflow and its governed Action Kernel publish step.
- The inbox is idempotent per workspace and existing automation-job slot key. Request fingerprints detect request mutation.
- Proposal creation uses a separate service-role-only claim/save/release RPC contract and a durable lease. A duplicate event returns the already persisted proposal instead of regenerating it.
- Brand identity is rechecked against the exact workspace when a reviewable proposal is committed. A missing or inactive brand creates a blocked record where the request can still be safely archived.
- The proposal read API always derives workspace scope from the authenticated request context and filters every query by that workspace. It does not accept a workspace ID from the caller's query or body.
- The persisted candidate roster contains assignments only; it does not grant execution authority. The separate workload client is the only dispatch path, and it rechecks the workspace-scoped active brand, live workload grant, task scope, budget, and dependency constraints before running worker waves.
- Specialist execution is advisory and text/KB scoped. The planner excludes internet research; the text-drafting adapter does not render images, mutate publishing history, or call social providers. Any publication handoff is separately authorised and must pass the backend's Guardian/Governance/Action Kernel/outbox checks.
- No Scheduler recommendation or Director proposal grants approval or execution authority.

## Kill-switch safe-hold semantics

`KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=false` disables the optional Director mission route only. It is not the global publishing kill switch. The global safe hold is `KDO_CONTENT_PUBLISHING_ENABLED=false`. When the Director route is selected but disabled:

- Director-mode `BrandScheduler._trigger_workflow` refuses direct workflow execution; scheduled requests use the durable Director inbox, and manual requests must enter through the authenticated Director intake.
- Director mode does not claim or execute routine BrandScheduler slots; it holds or delegates through the Director intake contract.
- Director mode keeps legacy manual-job execution fenced; manual requests enter through the durable Director mission-intake endpoint.
- The manual API endpoints use the durable Director inbox only when Director mode is selected; otherwise they use the container-owned BrandSchedulerManager and durable manual job queue.
- The legacy `PostScheduler` publish entry points (`run_content_now`, `force_post`, `_publish_content`) return a held result.

The retired PostScheduler/PluginRegistry and publish_worker paths remain fenced. The BrandScheduler routine path is not a provider bypass: it enters the existing PostPublishWorkflow/PublishStep, which requires a DecisionGate decision and executes through Action Kernel and the canonical publisher. Director-mode safe holds are observable and never grant publish authority.

## Why mission admission remains separate

The current canonical workspace strategic-plan path has two distinct approval scopes: strategic-plan approval and mission-admission approval. That is an existing contract for that path; it is **not** a universal rule that every Director mission, scheduled content slot, or external action must receive two human approvals.

The scheduled-content path must preserve the existing Brand Scheduler's pre-authorised routine publishing behaviour. It must not inherit the strategic-plan approval gates merely because its work is represented as a Director mission. Admission must evaluate the operation against tenant policy and existing granted authority: routine, bounded, reversible work may be admitted automatically when explicitly covered by policy; actions outside that authority are escalated for the approval level required by their risk. Single- and dual-human approval remain available for operations whose policy requires them. No approval is inferred from a proposal or from a scheduler event.

The proposal processor performs the explicit policy-based admission described below. The workspace plan and admission receipt are separate from the platform strategic-plan path; the legacy two-approval trigger and `stage_director_mission_v2` contract remain unchanged. Automated dispatch uses the separately signed Director workload identity and live registry grants; a generic service token must never impersonate a signed human operator.

## Remaining work before full scheduled content delegation

1. Complete Mission Control visibility for request → proposal → admission decision → workspace plan → mission → task → specialist → worker wave → evidence → review → governed publish handoff. The UI must read real persisted endpoints and must not substitute static status or raw JSON dashboards.
2. Prove the live production intake and dispatch path using a controlled, non-publishing run. The current observed blocker is a durable Scheduler event whose unstarted source job was archived before inbox intake; the inbox migration now needs the archive-aware fix and staging validation before rollout.
3. Verify exact workspace/task/agent scope, workspace-scoped active brand, workload grants, budgets, dependency readiness, idempotency, and reconciliation against a disposable/staging environment. Do not replay the live production event as part of this code change.
4. Keep all external publication behind the separate publish-handoff grant and existing Guardian/Governance/Action Kernel/outbox route with its independent receipt checks.

## Rollout sequence

1. Review and merge the code. The optional Director route is selected with `KDO_CONTENT_PUBLISHING_ROUTE=director`; the default routine route is `brand_scheduler`. Keep `KDO_CONTENT_PUBLISHING_ENABLED=false` as the shared **safe-hold** rollback for every scheduled, queued, manual, retry and API publishing entry point.
2. If separately authorised, apply migrations in order:
   - `212_director_scheduled_mission_request_inbox.sql`
   - `213_director_scheduled_mission_proposals.sql`
   - `20261216143500_preserve_scheduler_director_intake_after_job_archive.sql` (archive-aware intake replay/receipt fix)
   - `214_director_workspace_admission_policy.sql`
   - `215_director_workspace_mission_admission_contract.sql`
   - `216_director_atomic_workspace_mission_admission.sql`
3. Verify RLS, service-role grants, claim/release lease behaviour, idempotent proposal persistence, and workspace isolation using a disposable database.
4. Confirm proposal intake with controlled non-publishing requests. Verify the exact proposal receipt and inspect it through the workspace-scoped read API.
5. After those checks, confirm that the active brand registry contains only brands intended to run. Eligibility is workspace-scoped active-brand discovery; there is no per-brand allowlist to edit.
6. Do not enable external publication as part of proposal intake. No test post should be published.

A successful intake may produce a durable `review_required`, `blocked`, or policy-admitted proposal for the correct workspace. A policy-admitted mission still has canonical tasks in `planned` state; only the subsequent signed workload dispatch can spawn advisory specialists and execute bounded worker waves. A publish handoff is a further, independently authorised step and is not implied by mission admission or swarm completion.


## Policy-based admission and tenant-scoped plan conversion (implemented foundation)

The admission contract is risk/policy based, not a universal human-approval gate:

- A missing, disabled, or malformed workspace policy fails closed.
- Automatic admission is possible only when the workspace explicitly pre-authorises the action, sets its approval mode to `none`, and the proposal stays within task, specialist, and token limits.
- A policy can require one or two human approvals for an action category. Those approvals remain distinct from mission planning.
- Content publishing, external communications, financial commitments, destructive changes, and privilege changes are never authorised by the mission-admission decision. They remain separate governed actions.
- The pure evaluator and plan converter are paired with durable workspace policy storage, owner-controlled policy administration, and an atomic workspace plan/admission/mission/task/journal persistence RPC.
- The converted plan is bound to the authenticated workspace and source proposal. The canonical tasks remain `planned`; mission admission does not itself spawn agents, dispatch worker waves, or grant external-action authority. The subsequent workload dispatch is a distinct, signed and grant-checked phase.

This increment is an implementation foundation, not a rollout: it does not alter the existing Brand Scheduler workflow, change feature flags, apply migrations, or authorize publishing.


## Durable workspace admission policy (implementation increment)

Migration `214_director_workspace_admission_policy.sql` adds one versioned policy per workspace and an append-only revision audit table. Writes use an optimistic revision check and a narrow service-role-only RPC; the API must derive the workspace and actor from the verified request context. Policy JSON is validated by the same pure evaluator contract before persistence. Missing policy remains fail-closed. The audit actor/reason are supplied only after the API verifies a human workspace owner/admin (or platform super-admin) identity; machine service credentials alone cannot administer policy.

The API exposes `GET /workspace/admission-policy` for the authenticated workspace and `PUT /workspace/admission-policy` for verified human owners/admins. Writes are revision-checked, carry a trusted actor ID and mandatory reason, and fail on stale revisions. Reads and writes are always bound to the workspace derived from the request context; clients cannot select another workspace. Migrations remain authored but **not applied**. Policy storage alone does not admit proposals, create missions/tasks, grant execution authority, or authorize publishing; those steps are performed only by the separately described atomic admission path.


### Canonical conversion constraints found during implementation review

The existing canonical mission path cannot simply be called by the new policy evaluator:

- `director_missions.plan_id` is currently a non-null foreign key to the platform strategic-plan table. Workspace scheduled missions therefore need a real workspace-scoped plan record and a schema contract that does not misrepresent it as a platform plan.
- The existing `director_mission_admissions` insert trigger requires both `strategic_plan_approval` and `mission_admission` approvals. That is correct for its existing strategic-plan workflow and must not be weakened to make routine scheduled work pass.
- `stage_director_mission_v2` delegates to that approval-gated receipt path. Reusing it for policy auto-admission would either incorrectly require the two human approvals or tempt an unsafe trigger bypass.

Migrations 215-216 now implement the separate workspace plan/admission receipt contract and its atomic persistence transaction. They validate the persisted policy revision and proposal fingerprint, create workspace-owned plan/task/mission/event records, and write an admission receipt without granting runtime or external-action authority. The existing strategic-plan tables, trigger, and API approval flow remain unchanged. Automated agent dispatch uses the separate workload-identity and dispatch authorization contract; the production intake/dispatch path still requires controlled end-to-end evidence.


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

Migration 215 is the schema foundation; migration 216 adds the atomic conversion RPC. Together they are covered by isolated PostgreSQL integration tests. They remain source-only and must not be applied until separately authorised. The resulting task state is `planned`: admitted but not executable through governed task assignment.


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


## First content-drafting capability increment

The native registry now includes `content_drafting` / `content.draft_text` as a workspace-scoped advisory adapter. It calls the existing structured AI Gateway with a bounded editorial brief and returns a text contribution to the Director mission journal. It does not call the legacy PostWorkflow or Content Engine's multimodal generation method; it does not render images, mutate content history, create scheduled posts, or publish.

The capability is merely registered. A workspace policy must explicitly include this exact engine/capability pair before a task may be planned for it. Registration does not auto-expand existing workspace policy, admit missions, spawn agents, or authorize dispatch. The adapter's output remains an unapproved draft contribution; downstream editorial validation and the existing Guardian/Governance/Action Kernel publishing path remain separate.

This increment does not change the existing scheduler intake or plan schema, apply migrations, enroll workload keys, alter workspace admission policy, enable feature flags, or dispatch agents. The remaining workload identity, durable grant, bounded dispatch, and Mission Control integration work is still required.


## Advisory dependency handoff for content drafting

The text-only `content_drafting` / `content.draft_text` adapter may consume up to three canonical workspace task dependencies after each dependency has produced a completed, registered advisory contribution. The runtime checks the same mission/workspace task rows, the dependency's persisted `allowed_specialists` pair, the completed agent lifecycle, and the contribution's `authority=none` / `side_effect_class=advisory_only` provenance.

This is a data-readiness rule for the text-only draft adapter, not canonical task completion. It does not change either task's `planned` / `approval_required` status, approve a task, verify a task, or authorize an external action. All other capabilities retain the strict canonical prerequisite rule: dependencies must be `completed` or `verified`. Failed, blocked, cancelled, incomplete, unregistered, cross-workspace, or cross-mission dependencies remain held.

The bounded advisory summaries and provenance references are persisted with the draft contribution's request fingerprint so retries replay the same context without re-invoking specialists. They are explicitly labeled as advisory summaries, not raw source documents or independent verification. The draft must remain cautious where source text is unavailable.


## Shared Director pipeline across brands

All brands use the same Director orchestration pipeline, adapter registry, and bounded Swarm Runtime. A brand does not receive a separate Director instance, brand-specific orchestration implementation, or duplicate pipeline configuration. The selected `workspace_id` and `brand_id` are request context passed through the shared pipeline; the registered Knowledge Base adapter resolves the brand only inside that workspace and retrieves only that brand's eligible entries.

Brand-specific configuration remains data, not a separate pipeline: editorial identity, tone, audience, topic/theme allowlists, Knowledge Base contents, schedule, and publishing destination remain scoped to the brand. The shared pipeline applies the same governance and authorization boundaries to every brand. Workspace and brand scoping must be enforced at each retrieval and handoff boundary; no adapter may fall back to another brand's material.

Knowledge Base entry eligibility is independent of evidence-review or promotion state, as documented above. This does not grant publishing authority. The cross-brand regression diagnostic reuses one adapter instance for multiple brand contexts and verifies that each result contains only its own brand's source evidence. It is test-only/read-only: it does not create mission records, dispatch workers, alter Knowledge Base rows, or publish content.


## Universal brand discovery and all-entry-point routing

Every active brand in the authoritative workspace-scoped brand registry uses
the same Scheduler -> Director -> Swarm content pipeline. The Scheduler no
longer reads `brands` with a global `find_all()`. It enumerates concrete
workspace roots (`WorkspaceRepository.find_all`, or a metadata-only projection
of distinct `brands.workspace_id` values) and queries each workspace separately
through `BrandRepository.find_by_workspace`. A row whose `workspace_id` does not
match the workspace it was queried for is dropped and logged.

The following content entry points converge on the shared Director intake:

| Entry point | Route |
| --- | --- |
| Scheduled time-slot generation | `BrandScheduler._trigger_workflow("scheduled", today, hour)` |
| Existing `scheduled_posts` queue | `BrandScheduler._check_scheduled_posts` derives the brand-local `(date, hour)` from `scheduled_for` and delegates |
| Queued retry | `queued_retry` with a concrete slot |
| Dead-letter retry | `dead_letter_retry` with a concrete slot; manual-source entries remain held |
| Manual post request | `POST /workflow/trigger` and `POST /bot/post` submit a durable manual Director request |
| Scheduled news | Explicit safe hold (`scheduled_news_safe_hold`); no legacy direct news publisher is invoked |

Fail-closed rules:

- Director unavailable, a rejected durable receipt, an invalid brand, a
  non-active brand, a workspace mismatch, or a missing slot context produces an
  observable hold/rejection. No path falls back to legacy direct publishing.
- The scheduler's final legacy execution block is guarded: when content routing
  is enabled it refuses to run even if a future call path reaches it.
- Manual legacy jobs are not created while content routing is enabled;
  `trigger_manual` returns `manual_requires_director_intake`.

Routing decisions are logged as structured, secret-free
`content.route.eligible` / `content.route.held` records with a reason code,
workspace id, brand id, brand status, entry point, and phase. The contract name
is `kdo.director.universal-content-routing.v1`.

Discovery and eligibility are **not** publishing authority. Director admission,
workspace policy, the Action Kernel, approval semantics, idempotency, and the
governed publish handoff remain independent. The routing decision payload always
reports `publishing_authority: false`.
