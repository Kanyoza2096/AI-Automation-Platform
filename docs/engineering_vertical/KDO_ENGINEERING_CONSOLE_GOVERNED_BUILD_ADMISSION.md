# KDO Engineering Console — Governed Build Admission

**Status:** Implemented on a draft feature branch; not merged, deployed, or activated.

## Purpose

A task with an approved implementation plan is not itself a build admission. The admission path rechecks the immutable plan digest and durable reviewer record, asks Council for a fresh decision, invokes the high-risk Action Kernel contract, and verifies the terminal receipt against canonical durable records before marking the queued job claimable.

## API boundary

`POST /api/v1/engineering/console/tasks/{task_id}/build/admit`

The caller must be an authenticated workspace operator. Workspace and actor identity are derived from the trusted authenticated request/KCPG-signed context; the request body cannot supply tenant, workspace, actor, Council decision, intent, execution ID, or receipt.

The handler:
1. Revalidates the approved task and durable review ledger in the PostgreSQL task repository.
2. Requires the registered high-risk `kdo_engineering_build_enqueue` Action Kernel contract.
3. Obtains a fresh Council approval through the existing KDO governed-action bridge.
4. Enqueues idempotently in `kdo_engineering_build_jobs`.
5. Verifies Action Kernel outbox and execution-ledger records through the canonical receipt verifier, binding the task, workspace, plan digest and queue idempotency key.
6. Persists the verified admission receipt on the queued job.

The endpoint returns an admitted job identifier only after canonical receipt verification. It never claims the job, starts a build, runs tests, applies patches, merges, deploys, or grants release authority. Uncertain or unverified outcomes fail closed and are not automatically retried at this API layer.

## Feature gate

The composition is only constructed when `KDO_ENGINEERING_BUILD_ADMISSION_ENABLED=true` is explicitly set. The default is off. If the flag is enabled but the canonical service-role Supabase client, durable Action Kernel, queue, event store, or receipt verifier cannot be composed, the ordinary read-only console remains available while build admission remains unavailable. The capability response distinguishes disabled/unavailable from an initialization failure without returning secret material or exception text.

## Execution remains separate

Admission produces a durable, receipt-verified queue row only. A separately configured worker process must claim that job using its existing scope checks, lease fencing, admission-receipt re-verification, and sandbox/test-provider controls. Worker polling and the worker feature flag are not modified by this increment. Daytona test execution does not, by itself, provide an isolated build/patch executor.

## Verification and current limitations

Automated tests use fake Action Kernel, database, Council/receipt boundaries and PostgreSQL connection factories. They do not call live Council, create live jobs, execute a worker, or change any deployment configuration.

This change does not:
- enable the admission feature flag,
- call the new endpoint for any live task,
- create or admit a build job in KDO,
- enable Engineering Worker polling or Swarm Runtime,
- apply a migration, mutate a live DB, deploy, merge, or authorize release.

The existing live KDO task remains a persisted approved plan until an authorized operator explicitly requests admission after this code is separately reviewed, merged, deployed, and configured.