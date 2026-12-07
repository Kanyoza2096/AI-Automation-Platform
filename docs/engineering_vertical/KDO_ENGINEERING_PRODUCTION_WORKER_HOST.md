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


## Runtime topology and historical local-Docker blocker — updated 2026-12-07

The original 2026-12-01 observation remains true for **local Docker mode**:
the Render service does not install a Docker CLI/daemon or expose a Docker
socket. The worker must not try to run untrusted task code inside the web
container or mount a host Docker socket.

That local-Docker blocker is superseded for remote mode by the hosted Daytona
acceptance run recorded in `DAYTONA_ADAPTER.md`. The deployed image includes
the Daytona 2.8.0 v0 SDK dependency, a public digest-pinned worker image is
configured, and the trusted provider now has live evidence for image pull,
private/network-blocked sandbox creation, remote patch verification, local
workspace mirroring, allowlisted pytest, cancellation, and deletion checks.
In remote mode, `KDO_ENGINEERING_TEST_EXECUTION_MODE=remote` together with
`KDO_ENGINEERING_REMOTE_TESTS_ENABLED=true` bypasses the local Docker preflight
and routes both patch verification and tests through Daytona.

The existing Render Dockerfile runs Honcho with separate `web` and
`worker` Procfile processes. The worker process currently waits inertly and
does not poll the queue. This is a sibling process in the same single-instance
Render web service, not a separately provisioned Render background-worker
service. No queue-polling flag has been enabled.

The remaining activation blockers are the dedicated worker identity and scoped
credential, exact production host configuration, tenant/workspace-bound task
and admission receipts, plus end-to-end queue lease/fencing, failure/restart
reconciliation, and review-ready lifecycle evidence. Daytona adapter success
does not certify those KDO governance and worker-process gates. Keep
`KDO_ENGINEERING_WORKER_ENABLED=false` until they have been proven.



## Repository identity and persistent workspace gate — 2026-12-07

The build workflow now performs a read-only Git preflight before moving a task
from `PLANNED` to `QUEUED`:

- A task with `repository_ref` must name a GitHub owner/repository using an
  accepted HTTPS or SSH form.
- The configured source checkout's literal `remote.origin.url` must resolve
  to the same GitHub repository. Embedded credentials and non-GitHub hosts
  are rejected.
- The requested base revision must resolve to a commit in that checkout.
- A missing Git checkout, missing origin, unsupported reference, mismatched
  repository, or unavailable base commit fails before the task state changes
  and before an executor is called.

The trusted host now also requires the source checkout and managed worktree
root to be separate directories beneath an actual mountpoint listed in
`/proc/self/mounts`. It checks that the source is a real Git checkout before
composing the worker. This prevents an ordinary ephemeral application directory
from being mistaken for durable workspace storage.

The active Render `AI-Automation-Platform` service was observed on the Free
web-service plan with no persistent mount surfaced by the service detail or
recent disk-event inventory. Render documents that Free web services cannot
attach persistent disks, and their filesystem is ephemeral across restarts,
redeploys, and spin-down. Therefore this service cannot currently satisfy this
worker's required repository/worktree durability contract. Do not configure
`/app` or `/tmp` as a substitute and do not enable queue polling.

The remaining infrastructure decision is to provide a paid Render service with
a persistent disk (for example, a dedicated worker service) or implement and
verify a durable external repository/workspace artifact store. No paid service,
disk, or worker activation was created as part of this work.
