# Scheduler-to-Director Mission Delegation

## Purpose

The Scheduler decides **when** a scheduled content slot is due. It publishes a bounded, tenant-scoped request for Director intake. Director is responsible for deciding what work is required and which specialists should be involved. Swarm Runtime is the execution substrate; the existing Governance and Action Kernel remain the only path to consequential external actions.

This change is deliberately a first integration slice. It introduces the durable request contract and inbox, but does **not** claim that a workspace mission is admitted, that agents have run, or that content has been published.

## Request flow in this slice

1. The brand scheduler obtains or reuses the existing durable `automation_jobs` row for the scheduled slot.
2. When `KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED=true`, and only for scheduled slot sources (`scheduled`, `queued_retry`, `dead_letter_retry`), it builds the deterministic `kdo.director.scheduled-content-mission-request.v1` envelope.
3. The event is published to the existing durable `events` event bus. The scheduler only acknowledges the slot after the event bus confirms persistence.
4. The EventConsumer validates the envelope and calls the service-role-only `record_director_scheduled_mission_request` RPC.
5. The RPC verifies the brand belongs to the request's exact workspace and writes a durable inbox receipt. Identical replay returns the original receipt; reuse of the same key with a different fingerprint is rejected.

The inbox status `received` means only that the request has been safely received for Director intake. It is not a Director mission, a worker-wave admission, or permission to execute a task.

## Safety and tenant boundaries

- The feature flag defaults to `false`; existing scheduler behaviour remains unchanged until an operator explicitly enables it.
- Manual jobs are not intercepted by this scheduled-slot path.
- Requests reject missing, synthetic, or mismatched workspace identity.
- Idempotency is derived from the existing automation-job slot key. The request ID and correlation ID are deterministic for that workspace/key.
- Payload fingerprints detect same-key request mutation.
- The inbox is workspace-scoped, has RLS enabled, and revokes direct access from `PUBLIC`, `anon`, and `authenticated`. Its admission RPC is executable only by `service_role`.
- No Scheduler recommendation grants mission admission or execution authority.
- `external_actions_authorized=false` is part of the request contract. Publication must use the existing governed Action Kernel path.
- No migration is applied, no feature flag is changed, and no live publication is triggered by this change.

## Remaining work before full delegation

The following are intentionally separate follow-on requirements, not implicit behaviour of this intake implementation:

1. Add a workspace-scoped Director request processor that loads the request and brand policy, produces a bounded plan/task graph, and records evidence in the canonical mission journal.
2. Resolve workspace strategic-plan and mission-admission approval requirements without weakening the current approval contract.
3. Establish a dedicated, least-privilege Director workload identity for scheduled mission processing and worker-wave admission. Do not impersonate a human operator or reuse the Scheduler's publishing identity.
4. Connect admitted workspace missions to Director's dynamic swarm assessment/spawn and bounded concurrent worker-wave runtime.
5. Project request, mission, task, worker-wave, review, and outcome states into Director Mission Control.
6. Add an independently governed transition to the existing Action Kernel for any requested external publication.

## Rollout sequence

1. Review and merge the code with the feature flag still off.
2. Apply migration `212_director_scheduled_mission_request_inbox.sql` through the approved database release process.
3. Verify table/RLS/function grants and run a rolled-back idempotency/tenant-isolation database test in the intended environment.
4. Confirm EventConsumer can persist a synthetic non-publishing request in a controlled test environment.
5. Only then, explicitly enable the Scheduler delegation flag for a limited approved rollout. Do not enable it while the inbox migration is absent.
6. Keep the publishing path disabled for this intake-only rollout; no test content should be published.

A successful first-slice verification must report the durable request receipt, not infer mission execution or publication from an event-emission log.
