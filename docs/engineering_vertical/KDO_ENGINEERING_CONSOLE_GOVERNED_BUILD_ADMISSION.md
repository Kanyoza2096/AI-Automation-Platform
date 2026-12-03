# KDO Engineering Console — Governed Build Admission

**Status:** Draft implementation on a feature branch; not merged, deployed, or activated.

## Purpose

An approved engineering plan is not a build admission. This path rechecks the immutable plan digest and durable reviewer record, requests a fresh Council decision, invokes the high-risk Action Kernel contract, and verifies the terminal receipt against canonical durable records before a queued job becomes claimable.

## API boundary

`POST /api/v1/engineering/console/tasks/{task_id}/build/admit`

The caller must be an authenticated workspace operator. Workspace and actor identity are derived from the authenticated request and, where present, the KCPG-signed context. The request body cannot supply tenant, workspace, actor, Council decision, intent, execution ID, or receipt.

The handler revalidates the approved task and durable review record, requires the registered high-risk `kdo_engineering_build_enqueue` contract, obtains a fresh Council decision, idempotently enqueues in `kdo_engineering_build_jobs`, and verifies the Action Kernel outbox and execution ledger before returning the admitted job identifier.

The endpoint only admits. It does not claim the job, start a build, run tests, apply patches, merge, deploy, or grant release authority. Ambiguous or unverified Action Kernel outcomes fail closed; this API does not automatically retry them.

## Feature gate and composition

`KDO_ENGINEERING_BUILD_ADMISSION_ENABLED` must be explicitly true. The default is off. Composition requires the canonical Supabase service-role client, durable Action Kernel, PostgreSQL queue, event store, and receipt verifier. A failed dependency composition preserves read-only console capability but leaves admission unavailable.

## Separation from Swarm Runtime

Swarm specialist agents remain advisory-only and use the existing mission adapter registry. They must not call the engineering build executor or create a build job merely because an agent recommends a code change.

Engineering work follows a separate path:

1. An authenticated workspace operator requests build admission for an approved plan.
2. Council and the canonical Action Kernel decide and record the high-risk enqueue action.
3. The canonical receipt verifier binds the queued job to task, workspace, plan digest and idempotency identity.
4. Only a separately configured Engineering Worker may claim the receipt-verified job using its scoped queue lease and fenced worker runtime.
5. The worker's build executor remains a separate trusted-host capability with isolated workspace, pinned image, resource limits and governed authorisation.

There is no automatic transition from an advisory contribution to a build admission. A Director recommendation may prepare an operator-facing proposal, but approval and admission remain distinct governed actions.

## Verification and limitations

Tests use fake Action Kernel, Council, database and receipt boundaries. They do not call live Council, create live jobs, dispatch a worker or execute a build. No feature flag or live database state is changed by this implementation.

The refreshed pull request must pass Engineering Vertical Focused Tests and the relevant gateway contract tests before merge. The runtime build executor remains subject to its separate sandbox isolation, workspace packaging, resource enforcement, cancellation and cleanup acceptance gates.
