# Director worker-wave bounded reconciliation

**Status:** Draft implementation; audited route and migration validation pending  
**Migrations:** `192_director_worker_wave_reconciliation.sql` and `194_director_worker_wave_audited_reconciliation.sql`  
**Authority:** Advisory-only; no adapter retry, cancellation, task approval, verification, or external action.

## Claim lease barrier

Migration 192 hardens `claim_director_worker_wave_agent` with a lease check under the existing lock order (mission row, then wave row). A claim is rejected when the wave lease is NULL or expired. This prevents a delayed worker from beginning a new adapter invocation after the recovery lease has elapsed.

## Read-only recovery assessment

The workspace-scoped worker-wave index and detail APIs can assess expired leases without mutating the wave. A wave containing any `dispatching`, `running`, or `outcome_unknown` agent is classified `outcome_unknown`. Reserved-only agents are classified as not dispatched. Every projection reports `automatic_retry_permitted: false`.

## Audited operator reconciliation

Migration 194 adds `reconcile_director_worker_wave_audited`, a service-role-only RPC called by the gated operator endpoint:

`POST /missions/{mission_id}/orchestration/worker-waves/{wave_id}/reconcile`

The request requires the trusted signed workspace operator, a reason, idempotency key, and correlation ID. The runtime pins the operation to the mission's current version. The database function locks the mission, wave, and agent rows in the established order, checks lease expiry and expected version, then appends `worker_wave.reconciliation.requested` to the append-only Director mission journal in the same transaction as any wave changes.

- A live or unknown lease is not reconciled.
- If any agent is `dispatching`, `running`, or `outcome_unknown`, the wave remains `needs_reconciliation` and the active-wave lock is retained. The operator request is journaled, and explicit evidence review remains required.
- If all remaining agents are still `reserved`, they are changed to `not_started` and the expired wave closes as `partial`, `completed`, or `failed`.
- Replaying an identical idempotency key/fingerprint returns the durable prior decision; a reused key with different contents fails.
- A stale mission version returns a conflict without changing the wave.
- Every response explicitly forbids automatic retry and reports that execution authority did not change.

The separate feature flag `KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED` defaults off. Read-only observability has its own flag. No route automatically reconciles a wave in the background.

## Bounded stale-wave batch reconciliation

`POST /missions/{mission_id}/orchestration/worker-waves/reconcile-stale` lets an operator submit one audited request for up to 25 expired waves in the mission. It first reads the existing read-only stale-wave assessment, then calls the same audited per-wave runtime operation for each candidate with a derived idempotency key. Each wave keeps its own fingerprint and journal event; a failure on one wave does not skip the rest. Unknown outcomes remain held, unexpired leases are skipped, and the response separates `closed`, `held`, `skipped`, and `failed` counts. The route never invokes an adapter, retries work, or grants execution authority.

## Safety and release gates

Neither the read-only assessment nor the audited operator operation invokes an adapter, restarts a worker, retries work, cancels an in-flight provider, publishes content, approves or verifies a canonical task, or grants Action Kernel/KCPG authority. Possible adapter invocations remain held until an authoritative reconciliation path or further explicit operator review establishes what happened.

Migration 194 has **not** been applied to the live KDO database. The feature flag remains off. Release requires disposable PostgreSQL tests against migrations 191–194, API authorization tests, runtime/store tests, and the Director Swarm focused workflow. The migration and code are still on a draft feature branch; no production data has been read or changed by this implementation work.
