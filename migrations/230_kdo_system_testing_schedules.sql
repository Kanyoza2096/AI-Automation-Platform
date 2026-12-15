-- Durable recurring schedules for the KDO System Testing Engine.
-- Schedules are workspace-scoped and only dispatch through the same durable
-- run queue and read-only/staging isolation used by manual runs.

CREATE TABLE IF NOT EXISTS public.kdo_system_testing_schedules (
    schedule_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    suite TEXT NOT NULL CHECK (suite IN ('local_contract', 'whole_kdo')),
    mode TEXT NOT NULL CHECK (mode IN ('read_only', 'staging_mutation')),
    test_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds >= 60),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    next_run_at DOUBLE PRECISION NOT NULL,
    last_run_at DOUBLE PRECISION,
    last_run_id TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kdo_st_schedules_due
    ON public.kdo_system_testing_schedules (tenant_id, workspace_id, enabled, next_run_at);

ALTER TABLE public.kdo_system_testing_schedules ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL ON TABLE public.kdo_system_testing_schedules FROM %I',
                role_name
            );
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.kdo_system_testing_schedules TO service_role;
    END IF;
END;
$$;

COMMENT ON TABLE public.kdo_system_testing_schedules IS
'Durable recurring KDO testing schedules. Workers claim due rows with FOR UPDATE SKIP LOCKED and advance next_run_at atomically.';
