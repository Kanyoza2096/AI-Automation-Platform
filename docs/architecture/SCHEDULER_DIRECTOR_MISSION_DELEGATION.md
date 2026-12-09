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

The existing canonical workspace mission path creates `approval_required` tasks and is protected by the two distinct workspace approvals enforced by the durable admission trigger: strategic-plan approval and mission-admission approval. The existing strategic-plan persistence model is currently platform-scoped, so this processor does not repurpose it as a tenant plan or bypass the existing approval contract.

The next admission increment must define a tenant-scoped, human-reviewable plan/proposal conversion and preserve the existing distinct-requester/approver requirements. Only after valid approvals can the canonical `stage_director_mission_v2` path create workspace mission/task records. A separate authenticated Director workload identity is still required before automated worker-wave dispatch; a generic service token must never impersonate a signed human operator.

## Remaining work before full scheduled content delegation

1. Add a dedicated text-only content-drafting advisory adapter with no image rendering, publishing, or content-history mutation. Register it explicitly with workspace scope and prove its output contract.
2. Define a tenant-scoped plan approval surface that converts a reviewed proposal into the canonical Director plan/admission input. Preserve distinct human requester/approver and both approval scopes.
3. Establish a least-privilege signed Director workload identity for post-approval swarm assessment, agent spawn, and bounded worker-wave dispatch. Do not weaken the human workspace operator API routes.
4. Dispatch only tasks whose canonical dependencies are ready. Use the existing bounded concurrent worker-wave runner and durable mission journal.
5. Project proposal → approval → mission → task → worker-wave → evidence → review states into Mission Control.
6. Keep all external publication behind the existing Guardian/Governance/Action Kernel route with its independent authorisation and receipt checks.

## Rollout sequence

1. Review and merge the code with `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=false`.
2. Apply migrations in order:
   - `212_director_scheduled_mission_request_inbox.sql`
   - `213_director_scheduled_mission_proposals.sql`
3. Verify RLS, service-role grants, claim/release lease behaviour, idempotent proposal persistence, and workspace isolation using a disposable database.
4. Confirm proposal intake with controlled non-publishing requests. Verify the exact proposal receipt and inspect it through the workspace-scoped read API.
5. Only after those checks, explicitly enable the Scheduler delegation flag for an approved limited rollout.
6. Do not enable external publication as part of proposal intake. No test post should be published.

A successful proposal intake means a durable `review_required` or `blocked` proposal exists for the correct workspace. It does not mean a mission was admitted, agents executed, or a post was published.
