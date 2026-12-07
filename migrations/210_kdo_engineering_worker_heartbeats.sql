-- Durable, workspace-scoped Engineering Worker liveness and isolated runtime readiness.
-- This table reports process/runtime observations only. It does not grant build authority.

CREATE TABLE IF NOT EXISTS public.kdo_engineering_worker_heartbeats (
    tenant_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    worker_status TEXT NOT NULL CHECK (
        worker_status IN ('starting', 'running', 'stopped', 'failed')
    ),
    runtime_provider TEXT NOT NULL CHECK (
        runtime_provider IN ('daytona', 'docker', 'unknown')
    ),
    runtime_status TEXT NOT NULL CHECK (
        runtime_status IN ('ready', 'unavailable', 'disabled')
    ),
    execution_mode TEXT NOT NULL CHECK (
        execution_mode IN ('remote', 'docker', 'unknown')
    ),
    runtime_checked_at TIMESTAMPTZ,
    last_heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    stopped_at TIMESTAMPTZ,
    last_job_id TEXT,
    last_job_result_at TIMESTAMPTZ,
    last_error_code TEXT,
    runtime_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (tenant_id, workspace_id, worker_id),
    CHECK (tenant_id <> ''),
    CHECK (workspace_id <> ''),
    CHECK (worker_id <> ''),
    CHECK (jsonb_typeof(runtime_metadata) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_kdo_engineering_worker_heartbeats_scope_seen
    ON public.kdo_engineering_worker_heartbeats
       (tenant_id, workspace_id, last_heartbeat_at DESC);

ALTER TABLE public.kdo_engineering_worker_heartbeats ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.kdo_engineering_worker_heartbeats FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_engineering_worker_heartbeats TO service_role;

COMMENT ON TABLE public.kdo_engineering_worker_heartbeats IS
'Trusted worker process/runtime observations. A fresh running row plus a recent successful isolated-runtime probe may inform read-only capability reporting. It never authorizes a build, queue claim, repair, merge, or release.';
