# KDO Engineering Worker — Production Host Composition

## Purpose

`services.kdo_engineering_production_host:build_host_arguments` provides a
separate, explicitly allowlisted composition entrypoint for the live KDO
Supabase project. It reuses the same canonical KDO service client, durable
Action Kernel, Council-backed worker authorizer, admission-receipt verifier,
PostgreSQL queue, hash-chained event store, LLM Gateway, and digest-pinned
container executor composition as the staging host.

This is a code-level composition capability, not an activation or readiness
claim. It does not enable the worker, poll the queue, create jobs, execute
tasks, publish content, or grant external-action authority.

## Independent fail-closed guards

All of these must hold before composition succeeds:

- `ENVIRONMENT=production`.
- `SUPABASE_URL=https://kfgutijhrywnxpsjjacd.supabase.co`.
- `KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF=kfgutijhrywnxpsjjacd`.
- The PostgreSQL DSN host and pooler username must match that exact project.
- `KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER=true` is a separate explicit
  composition opt-in; it does not replace `KDO_ENGINEERING_WORKER_ENABLED`.
- `KDO_ENGINEERING_WORKER_ENABLED=true` is required by the worker process
  before it invokes this factory, but must remain false until all acceptance
  evidence below is reviewed.
- A dedicated persisted `kny_` worker token must match the configured actor
  record, workspace, tenant, permission, expiry, and revocation checks.
- The Action Kernel must use the canonical durable Supabase client; in-memory
  execution is rejected.
- The admission-receipt verifier must confirm the full Council decision,
  Action Kernel intent, and execution receipt scope before any job executes.
- Source repository, managed workspace, repair capabilities, and immutable
  worker image digest must be explicitly configured.

The production project reference is hard-coded as an allowlist in the host
module. Supplying a different project reference is rejected. The staging host
continues to reject production environments and remains unchanged in its
purpose.

## Required runtime isolation evidence before enabling

A successful composition check is not enough. Before any worker activation,
prove in the actual Render worker topology:

- Digest-pinned executor image, rootless Docker or user-namespace remapping.
- No network egress from task containers, read-only root filesystem, non-root
  user, dropped capabilities, task-scoped writable workspace.
- Enforced CPU, memory, PID, disk, output, and wall-clock limits.
- Hard cancellation and verified cleanup of timed-out/abandoned containers.
- No production service-role key or unrelated application secrets passed to
  task containers.
- Live Council decision, durable Action Kernel receipt, and canonical receipt
  read-back for a disposable synthetic task in an isolated workspace.
- Crash/restart, concurrent claim, fencing, lease expiry, duplicate request,
  unknown outcome, and cross-workspace denial tests.
- Independent operator approval and retained immutable evidence.

The worker must remain disabled if any item is unknown, missing, or failed.
Do not point the staging factory at production, weaken its guard, or use
publishing/customer workflows as worker test fixtures.

## Operator configuration contract

Populate secrets only through the Render secret manager/operator interface;
never commit or paste real secrets into source control or chat.

- `ENVIRONMENT=production`
- `SUPABASE_URL=https://kfgutijhrywnxpsjjacd.supabase.co`
- `KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF=kfgutijhrywnxpsjjacd`
- `KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER=false` until separately approved
- `KDO_ENGINEERING_WORKER_ENABLED=false` until all live acceptance evidence passes
- `KDO_ENGINEERING_WORKER_HOST_FACTORY=services.kdo_engineering_production_host:build_host_arguments`
- `KDO_ENGINEERING_DATABASE_URL` for the matching KDO production pooler DSN
- Dedicated `KDO_ENGINEERING_WORKER_API_TOKEN` and matching persisted actor ID
- A dedicated synthetic engineering tenant/workspace, not a publishing brand
- `KDO_ENGINEERING_WORKER_IMAGE` set to an immutable SHA-256 image digest
- Source repository and managed workspace paths, bounded capability allowlist,
  Docker limits, and test timeout settings

No Render environment variables, database rows, migrations, deployment settings,
or worker flags were changed as part of this implementation.


## Current Render execution-host blocker — observed 2026-12-01

The currently connected Render service `AI-Automation-Platform` is a Free
single-instance web service on the `staging` branch. Its deployed Dockerfile
uses `python:3.12-slim`, installs application/system libraries but does not
install the Docker CLI or a Docker daemon, and switches to the unprivileged
`botuser`. No Docker socket or remote Docker endpoint was present in the
inspected service configuration. The worker's `validate_docker_runtime`
preflight therefore has no proven executor endpoint and will fail closed.

Installing only the Docker CLI would not solve this: a reachable, separately
managed daemon with authenticated transport and independently verified
rootless/user-namespace, egress, disk, and hard-cancellation controls is also
required. Do not mount an untrusted host socket into the web service or run a
privileged Docker daemon beside the public web process.

Consequently, the production host factory can be composed in code, but this
Render service is not yet an acceptable execution host. A separately isolated
sandbox/runner endpoint and a dedicated worker process topology must be
provided and verified before the process-enable flag can be considered.
