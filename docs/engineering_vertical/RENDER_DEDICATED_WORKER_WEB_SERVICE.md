# Dedicated Engineering Worker on Render Web Service

## Purpose

Run the existing KDO Engineering Worker in a separate Render **Web Service**
without starting the KDO API application. This is a deployment option for the
separate Render account named Primary. It is not a Render Background Worker:
Render does not offer that service type on the Free plan.

## Service configuration

- Repository: `Kanyoza2096/AI-Automation-Platform`
- Branch: `staging` (or the reviewed feature branch until merged)
- Runtime: Docker
- Dockerfile path: `./Dockerfile.engineering-worker`
- Plan: Free
- Region: Oregon (align with the existing KDO backend)
- Health check path: `/health/live`
- Port: supplied by Render through `PORT`
- Persistent disk: none; durable state must remain in PostgreSQL and private
  Supabase Storage. Local `/tmp` workspaces and health evidence are disposable.

## Health semantics

- `GET /health/live`: HTTP 200 means only that the wrapper and worker child
  process are alive. It does not mean the worker is authorised or ready.
- `GET /health/ready`: HTTP 200 only when the worker is explicitly enabled,
  the child is alive, and fresh private worker health evidence reports a ready
  isolated runtime. Otherwise it returns HTTP 503 with a generic response.
- Responses contain no tenant/workspace IDs, job IDs, database metadata,
  credentials or exception details.

UptimeRobot should monitor `/health/live`, not `/health/ready`. Regular
inbound checks may prevent inactivity-based spin-down, but do not guarantee
continuous availability, prevent platform restarts, or expand free instance
hours. Confirm current Render free-tier limits and account-level usage before
operating two services continuously.

## Environment configuration

The image defaults `KDO_ENGINEERING_WORKER_ENABLED=false`. Keep it false during
initial deployment and health-check verification.

The worker's existing governed composition requires the following settings
when separately approved for activation. Configure values manually in Render's
secret environment interface; never copy credentials into this document or
Git. Use only the required keys from the existing worker deployment after
reviewing their exact purpose:

- `KDO_ENGINEERING_WORKER_ENABLED`
- `KDO_ENGINEERING_DATABASE_URL`
- `KDO_ENGINEERING_WORKER_ID`
- `KDO_ENGINEERING_TENANT_ID`
- `KDO_ENGINEERING_WORKSPACE_ID`
- `KDO_ENGINEERING_AGENT_ID` (registered Agent Registry identity)
- `KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64` (private seed stored only as a Render secret)
- `KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN` (HTTPS backend origin)
- `KDO_ENGINEERING_WORKER_HOST_FACTORY`
- `KDO_ENGINEERING_TEST_EXECUTION_MODE`
- `KDO_ENGINEERING_REMOTE_TESTS_ENABLED`
- Daytona credentials/image/version settings only if remote execution is
  explicitly selected and approved.
- Additional composition secrets required by
  `services/kdo_engineering_staging_host.py`, after a separate least-privilege
  review.

Do not copy the existing service's entire environment blindly. In particular,
do not reuse broad service-role credentials where a restricted credential is
available. Do not enable the worker as part of creating or deploying this
service. The old `KDO_ENGINEERING_WORKER_ACTOR_ID` and
`KDO_ENGINEERING_WORKER_API_TOKEN` values are legacy and are no longer used
for workload authentication. See
`ENGINEERING_WORKER_WORKLOAD_IDENTITY_RUNBOOK.md` for the explicit key
registration and activation flow.

## Safety and operations

The wrapper supervises the existing
`services.kdo_engineering_worker_process` entry point. When disabled, that
entry point waits inertly without polling. When enabled, the existing bootstrap,
PostgreSQL queue, trusted host factory, admission receipt verification and
isolated-runtime readiness gate remain in force.

SIGTERM/SIGINT are forwarded through graceful child termination. A failed or
stale worker health signal causes readiness to fail closed. The service has no
persistent disk; recovery must use existing durable PostgreSQL/Storage state.

## Verification boundary

Unit tests for the wrapper must mock subprocesses and health evidence. They
must not connect to production PostgreSQL, Daytona, Render or external
services. A successful image build and health endpoint check do not prove
end-to-end job execution. Do not activate real jobs until the separate
workload-identity, admission, authorization and execution safety gates pass.
