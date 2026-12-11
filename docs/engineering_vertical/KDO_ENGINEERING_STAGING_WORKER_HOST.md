# KDO Engineering Vertical — Staging Worker Host Integration

## What this change composes

The trusted worker entrypoint now has a concrete staging host factory at
`services.kdo_engineering_staging_host:build_host_arguments`. It composes:

- The existing KDO Supabase service-client singleton from application settings.
- The canonical KDO LLM Gateway.
- The canonical Action Kernel, explicitly configured with the same durable Supabase
  client and with in-memory execution disabled.
- The registered Engineering Worker Agent Registry identity and its Ed25519 DPoP workload client.
- The PostgreSQL build queue and task/workspace repositories supplied by the worker
  process.
- A PostgreSQL event adapter using the existing hash-chained
  `kdo_engineering_console_events` table from migration 142.

The factory only constructs dependencies. It does not enable the worker, poll the
queue, launch Docker, execute tasks, deploy code, or modify production.

## Authentication and scope

The worker authenticates as the registered machine agent, not as a human.
Its private Ed25519 seed is held only as a secret on the dedicated Render worker;
the Agent Registry stores the public JWK, key thumbprint, active session, and
explicit `engineering:execute_build` grant. The worker obtains short-lived
DPoP-bound credentials and rechecks the exact workspace/action authorization
through the backend. The legacy `kny_` API token is not a workload identity
and is no longer used by this authorizer. There is no fallback to that token.

The factory also requires both Supabase URL and PostgreSQL DSN to match the explicitly
configured `KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF`. For the current KDO
Testing project, that reference is `kkzshurcmcptleyqjgzo`. A production environment,
different Supabase URL, or mismatched pooler username is rejected.

## Required staging configuration

Populate the variables in `.env.staging` through the secure operator/secret channel.
Never commit real values or paste the worker token into chat:

- `KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF`
- `KDO_ENGINEERING_DATABASE_URL`
- `KDO_ENGINEERING_WORKER_ID`
- `KDO_ENGINEERING_TENANT_ID` and `KDO_ENGINEERING_WORKSPACE_ID`
- `KDO_ENGINEERING_AGENT_ID` (the registered Agent Registry agent ID)
- `KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64` (worker-held Ed25519 private seed; Render secret only)
- `KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN` (HTTPS backend origin; no path)
- `KDO_ENGINEERING_SOURCE_REPOSITORY_PATH`
- `KDO_ENGINEERING_MANAGED_WORKSPACE_ROOT`
- `KDO_ENGINEERING_WORKER_REPAIR_CAPABILITIES` (operator allowlist)
- `KDO_ENGINEERING_WORKER_IMAGE` (immutable digest-pinned image)

The Procfile worker remains disabled by default. Keep
`KDO_ENGINEERING_WORKER_ENABLED=false` until the native workload identity
nonce/token/DPoP authorization flow, Daytona isolation, hard cancellation,
resource limits, egress controls, and the full staging acceptance tests have
passed. See `ENGINEERING_WORKER_WORKLOAD_IDENTITY_RUNBOOK.md` for the key and
activation sequence.

## Live staging schema observation — 2026-11-04

Read-only inspection of the KDO Testing project confirmed these applied migrations:

- `kdo_engineering_shared_build_queue_140`
- `kdo_engineering_shared_metadata_141`
- `kdo_engineering_console_events_142`
- `kdo_engineering_plan_approval_task_scope_151`
- `kdo_engineering_job_reconciliation_audit_152`

The existing task, workspace, plan-review, build-job, reconciliation, and hash-chained
console-event tables are present. No new Supabase migration is required for this host
composition.

The disposable CI acceptance document currently describes a different migration set
that includes migration 150 and 153. Do not blindly apply migration 150 to the live
staging project: reconcile the CI and live migration histories first, then prove the
resulting schemas are equivalent. No migration was applied during this integration
work.

## Calculator task status

The approved calculator task
`8cdcab6d6fd7445d9b1f3568565b5e32` remains in `planned` state. No build job is
currently enqueued for it. No calculator code has been generated and no tests have
been run. The worker has not been enabled or deployed.

## Render staging service observation — 2026-11-04

The existing Render service is `kdo-engineering-staging` on the `staging`
branch, Free plan, one instance, Docker runtime, and auto-deploy disabled. Its
IP allowlist currently contains `0.0.0.0/0`, so the web service has public
ingress; it must not be described as a private service. This observation does
not establish that every route is exposed without authentication. Engineering
routes must continue to enforce canonical authentication and workspace scope.

The service configuration does not show a dedicated worker host or a configured
Docker daemon/socket. Docker CLI and daemon availability must be tested in the
actual runtime before worker activation. No Render settings were changed, no
deployment was triggered, and no additional paid service was created.
