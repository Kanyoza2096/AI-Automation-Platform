# KDO Engineering Worker — Local Honcho Orchestration

## Purpose

`Procfile.dev` is a local-development process file. The root `Procfile` remains the Render web-service command and is intentionally unchanged. Install local dependencies with `pip install -r requirements-dev.txt`, then run `honcho start -f Procfile.dev`.

Both worker entrypoints are fail-closed and disabled by default. `Procfile.dev` runs `scripts.run_kdo_engineering_worker`; when the flag is unset or false, it exits without connecting to PostgreSQL or claiming jobs. The Render root `Procfile` runs `services.kdo_engineering_worker_process`; when disabled, that Honcho-managed process waits for SIGTERM/SIGINT without polling, so the process slot remains supervised but inert.

## Explicit worker activation

To activate the local worker, configure the existing `ProductionWorkerConfig` variables in the worker process environment and set:

- `KDO_ENGINEERING_WORKER_ENABLED=true`
- For local `Procfile.dev`: `KDO_ENGINEERING_WORKER_FACTORY=package.module:build_worker_dependencies` (a trusted composition factory, not the composition function directly)
- For the Render root `Procfile`: `KDO_ENGINEERING_WORKER_HOST_FACTORY=package.module:build_host_arguments` (a trusted host factory returning the arguments for `build_trusted_gateway_worker_host`)
- `KDO_ENGINEERING_DATABASE_URL` to a non-production PostgreSQL database
- `KDO_ENGINEERING_WORKER_ID`, `KDO_ENGINEERING_TENANT_ID`, `KDO_ENGINEERING_WORKSPACE_ID`, and `KDO_ENGINEERING_AGENT_ID`. Production host authorization requires the Agent Registry workload key and DPoP client; the legacy API-token ID is not an autonomous agent identity.

The factory is operator-owned code and is called with `config` and a psycopg connection factory. It must construct the trusted Action Kernel-backed workflow and pipeline authorization callbacks, a task-aware agent registry, and a real build adapter, then call `services.kdo_engineering_worker_composition.build_worker_dependencies(...)`. That composition function wires the PostgreSQL queue, PostgreSQL task/workspace workflow, and digest-pinned Docker QA/repair executor. It returns a mapping containing a `PostgresEngineeringBuildQueue`, governed `workflow`, and bounded `executor`; optional `health_sink` and `cleanup` callbacks are supported. Do not pass the composition function directly as the environment factory: the policy and agent adapters must be supplied by trusted host code. No SQLite fallback is accepted. The entrypoint handles SIGTERM/SIGINT by setting the worker stop event, which prevents new claims and is forwarded as the executor cancellation event.

`KDO_ENGINEERING_WORKER_MAX_JOBS` can be set to a positive integer for a finite local smoke run. Omit it for continuous polling.

## Safety boundary

This is process orchestration, not a sandbox. Honcho does not isolate child processes, constrain resources, block network access, or guarantee hard cancellation. Do not point this worker at production. Do not enable generated-code execution until the injected executor runs inside the approved isolated-container design with digest pinning, hard timeout/cancellation, resource limits, no network, read-only root filesystem, non-root identity, dropped capabilities, task-scoped writable storage, and host-level supervision. The existing acceptance gate remains authoritative.

No Render service, Supabase project, production Procfile, or deployment setting is changed by this local setup.


## Existing KDO gateway adapters

The worker composition now has a concrete adapter path through KDO's existing
`LLMGateway.complete_structured` and versioned `EngineeringPromptAssembler`.
A trusted host factory can call
`build_gateway_worker_dependencies(...)` from
`services.kdo_engineering_worker_composition` instead of inventing a second
model-provider integration.

The gateway-backed builder receives the approved task contract, approved plan,
and a bounded text-only snapshot of the task worktree. It can propose one
unified diff. The host rejects unsafe paths and symlink targets, checks the
task-scoped workspace, and obtains the scoped Council/Action Kernel authorization
for `build_patch` before asking the digest-pinned Docker runner to apply the diff.
`git apply --check` and `git apply` execute inside the container, not in the
worker host process. The task worktree is the only writable bind mount; the
patch input is a short-lived read-only mount; networking is disabled; the root
filesystem is read-only; capabilities are dropped; and CPU, memory, PID and
wall-clock limits are bounded. The Docker daemon is queried after exit to
confirm the container was removed.

The same container patch boundary is used for autonomous QA repair diffs. A
timeout, cancellation, or transport failure after patch execution starts is
reported as `outcome_unknown` and bubbles to the claimed-job supervisor, which marks
the job uncertain without retry. The host does not fall back to local patching.

The dynamic QA registry installs task-aware debugging, backend repair, and
independent-review adapters from the existing role catalogue. The backend
adapter may propose a repair diff, but the quality loop still authorizes patch
application and executes tests only through the digest-pinned Docker runner.
The model reviewer cannot create a durable human review ID or authorize release.
It may provide an AI quality-verification result tied to the observed gateway
request ID after inspecting machine test evidence; this only allows the workflow
to hand the workspace to the separate human code-review stage. The human review
decision remains pending and must be recorded independently.

The adapter integration is covered by
`test_gateway_agents.py` and `test_gateway_build_executor.py`. A passing CI
run is still required before merge. No worker is enabled by this change, and
no live calculator build has been executed.


## Remaining authority integration blocker

The gateway adapter and worker composition intentionally accept host-owned
authorization callbacks, but the repository does not yet provide a verified
engineering-specific Action Kernel contract that maps plan approval, build
patching, test execution, repair application, and review handoff to canonical
decision IDs and durable receipts. The existing generic Action Kernel must not
be invoked through an unrelated business action or a fabricated decision ID.
Until those worker-side adapters are implemented and tested against the
canonical Council / DecisionGate / Action Kernel path, the worker must remain
disabled. The passing
focused CI suite proves adapter interfaces and unit behavior only; it does not
prove the live authority chain or authorize staging execution.


## Durable admission receipt enforcement

The shared build queue now stores the Council decision ID and the Action Kernel intent/execution receipt IDs for each admitted job. New queue rows default to unverified; SQLite and PostgreSQL claim queries only return rows whose admission receipt has been verified. The enqueue path records those identifiers only after the configured canonical receipt verifier confirms the matching tenant/workspace/task/action/decision/intent/execution scope. The worker independently calls the same host-supplied authoritative receipt read-back verifier again immediately before task execution; a missing verifier, false result, mismatched scope, or verifier error blocks execution. The trusted worker factory must return admission_receipt_verifier alongside queue, workflow, and executor. A boolean queue flag alone is not accepted as proof of authority.

## Render worker entrypoint contract

The deployed root `Procfile` uses `services.kdo_engineering_worker_process`, not the local `scripts.run_kdo_engineering_worker` entrypoint. The Render process requires `KDO_ENGINEERING_WORKER_HOST_FACTORY`; the local entrypoint uses the different `KDO_ENGINEERING_WORKER_FACTORY` variable. Do not copy the local variable name into the Render service.

When disabled, the Render process logs that the worker is disabled and waits for a termination signal. This is intentional: it does not connect to PostgreSQL, poll the queue, claim jobs, or launch Docker. When enabled, it resolves the trusted host factory, verifies Docker CLI/daemon reachability, constructs the trusted host, and only then enters the governed worker loop.

The current `services.kdo_engineering_staging_host` factory is explicitly staging/test-only. It checks both the application environment and the Supabase project reference against `KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF`. The checked-in staging example uses project ref `kkzshurcmcptleyqjgzo`; the live KDO project ref is different. Do not enable this staging factory against the live KDO project or weaken its project guard. A separate production-eligible host composition and its isolated synthetic-workspace acceptance evidence would be required before production testing.

The Engineering Vertical focused workflow must run `tests/engineering_vertical/test_worker_process.py` because that suite covers the actual Render process entrypoint. The local `test_worker_entrypoint.py` suite covers only the `Procfile.dev` entrypoint.
