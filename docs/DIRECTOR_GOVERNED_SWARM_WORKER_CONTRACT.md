# Governed Director Swarm Worker Loop (Implementation Contract)

This document defines the bounded execution loop for Issue #407. It is a design/contract only; no worker is enabled by this document.

## Preconditions and safety boundary

- Feature flag defaults off.
- Workspace-authenticated caller and workspace scope are resolved by the existing request context; never accept scope from request body.
- Mission aggregate must be admitted and tasks must belong to that mission and workspace.
- Only durable agents in `spawned` state can be executed.
- Execution invokes only registered native advisory adapters via `MissionOrchestrationRuntime.execute_agent`.
- Model output, task descriptions, inputs and contribution text are untrusted data.
- No Action Kernel, KCPG, publisher, approval, canonical-task transition, task verification or external action invocation.

## Bounded loop

1. Acquire a mission-scoped execution lock/idempotency lease. If unavailable, return `already_running` without duplicate execution.
2. Load and validate the workspace-scoped mission snapshot.
3. Iterate over eligible spawned agents in deterministic order (priority, then durable registration order).
4. Before each invocation, reload the snapshot and validate mission/workspace scope, lifecycle, remaining agent/concurrency/token/provider-call budget and deadline.
5. Build a bounded objective and inputs exclusively from the agent's existing task, its declared dependencies, and persisted evidence. Use no model-generated arbitrary tool arguments.
6. Execute through `runtime.execute_agent`, which persists lifecycle and contribution events and enforces the reserved token ceiling.
7. If execution succeeds, reassess the same task for a concrete evidence gap using the existing validated `assess_swarm_roster`. Consider prior findings; do not repeat completed assignments.
8. Persist newly selected agents through `runtime.spawn_swarm`. Execute them only if remaining wave, mission and resource budgets allow.
9. Stop on: no justified follow-up, max wave count, mission agent cap, task cap, concurrent cap, token/provider-call budget, timeout, provider unavailable, invalid assessment, lifecycle conflict or cancellation.
10. Return a compact structured result and timeline. Unexecuted spawned agents remain persisted and explicitly deferred; never silently consume them in another invocation.

## Initial policy defaults (subject to existing state-machine limits)

- Max waves per invocation: 2 (initial eligible wave plus at most one follow-up wave).
- Max agents per invocation: 4.
- Max elapsed time: 120 seconds.
- Existing mission ceilings remain authoritative: max 8 total agents, max 4 concurrent, max 3 agents per task, max 12,000 estimated tokens.
- Each native adapter's configured timeout is authoritative; the worker deadline may shorten but never extend it.
- No unbounded retries. Failed agent attempts remain failed and require a separate governed retry decision.

## Endpoint and result contract

The eventual workspace-authenticated endpoint should accept only an idempotency key and optional bounded agent-selection identifiers; no arbitrary objective, engine, capability, executable instructions or authority fields. Director derives those from the mission snapshot.

Result fields: `mission_id`, `workspace_id`, `status`, `stop_reason`, `waves`, `agents` (agent ID/status/task/engine, contribution summary and evidence refs), `deferred_agent_ids`, `budget` (reserved/consumed estimates), `mission_version`.

## Required validation before activation

- Feature flag defaults off in every environment.
- API authorization and tenant isolation tests.
- Duplicate and concurrent invocation tests (lock + idempotency).
- Mid-wave provider/adaptor failure and timeout tests.
- No-spawn assessment and invalid/invented assignment tests.
- Follow-up wave and all caps enforced.
- Actual usage greater than reserved estimate fails closed.
- Production migration/RPC compatibility confirmed against active KDO project before any production rollout.
- Live test mission is advisory only; production publishing or external actions are out of scope.
