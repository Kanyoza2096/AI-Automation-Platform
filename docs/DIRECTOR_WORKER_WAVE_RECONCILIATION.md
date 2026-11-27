# Director worker-wave bounded reconciliation

**Status:** Draft implementation contract; database validation required  
**Migration:** `192_director_worker_wave_reconciliation.sql`  
**Authority:** Advisory-only; no adapter retry or external action.

## Claim lease barrier

The migration replaces `claim_director_worker_wave_agent` with a lease check under the existing lock order (mission row, then wave row). A claim is rejected when the wave lease is NULL or expired. This prevents a delayed worker from beginning a new adapter invocation after the recovery lease has elapsed.

## Reconciliation RPC

`reconcile_director_worker_wave(workspace_id, mission_id, wave_id)` is service-role-only and transactionally locks the mission, wave, and agent rows in that order.

- Terminal wave replay returns the existing terminal status without mutation.
- A live lease is not reconciled.
- If any agent is `dispatching`, `running`, or `outcome_unknown`, the wave remains `needs_reconciliation`. No agent is retried and no active-wave lock is released.
- If remaining agents are only `reserved`, those rows become `not_started`; the wave closes as `partial` when at least one agent completed, `completed` when all agents completed, otherwise `failed`.
- Cancellation requests do not imply adapter cancellation. A cancelled wave is only closed automatically when all remaining agents are still reserved.
- Repeated reconciliation of terminal waves is idempotent.

## Safety and release gates

The RPC never invokes adapters, retries work, publishes content, approves tasks, verifies tasks, or grants Action Kernel/KCPG authority. Uncertain invocation outcomes remain held for explicit review.

Migration 192 has not been applied to production or a disposable database. SQL syntax, transaction behavior, concurrency, and crash-window behavior remain unverified. A disposable PostgreSQL/Supabase-compatible test is required before rollout. The feature remains disabled and the PR remains draft until that validation is complete.
