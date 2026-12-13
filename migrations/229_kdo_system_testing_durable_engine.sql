-- KDO System Testing Engine: shared durable persistence.
--
-- The engine previously used a local SQLite file. A local file is not durable
-- across container replacement and is not shared between instances, so queued
-- execution, unattended workers and certification failed closed outside a
-- single long-lived process. These tables give the same contracts a shared
-- PostgreSQL/Supabase home without adding a new paid service.
--
-- The evidence table is append-only. Triggers reject UPDATE and DELETE even for
-- the service role. Runs, worker control and notifications are mutable state.

CREATE TABLE IF NOT EXISTS public.kdo_system_testing_evidence (
    evidence_id     TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    scope_seq       INTEGER NOT NULL CHECK (scope_seq >= 1),
    event_type      TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    payload_sha256  CHAR(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    previous_hash   CHAR(64) NOT NULL CHECK (previous_hash ~ '^[0-9a-f]{64}$'),
    record_hash     CHAR(64) NOT NULL CHECK (record_hash ~ '^[0-9a-f]{64}$'),
    created_at      TEXT NOT NULL,
    UNIQUE (tenant_id, workspace_id, scope_seq)
);

CREATE INDEX IF NOT EXISTS idx_kdo_st_evidence_scope
    ON public.kdo_system_testing_evidence (tenant_id, workspace_id, scope_seq);
CREATE INDEX IF NOT EXISTS idx_kdo_st_evidence_run
    ON public.kdo_system_testing_evidence (tenant_id, workspace_id, run_id, scope_seq);

CREATE OR REPLACE FUNCTION public.kdo_system_testing_evidence_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'evidence_immutable';
END;
$$;

DROP TRIGGER IF EXISTS trg_kdo_st_evidence_no_update ON public.kdo_system_testing_evidence;
CREATE TRIGGER trg_kdo_st_evidence_no_update
    BEFORE UPDATE ON public.kdo_system_testing_evidence
    FOR EACH ROW EXECUTE FUNCTION public.kdo_system_testing_evidence_immutable();

DROP TRIGGER IF EXISTS trg_kdo_st_evidence_no_delete ON public.kdo_system_testing_evidence;
CREATE TRIGGER trg_kdo_st_evidence_no_delete
    BEFORE DELETE ON public.kdo_system_testing_evidence
    FOR EACH ROW EXECUTE FUNCTION public.kdo_system_testing_evidence_immutable();

CREATE TABLE IF NOT EXISTS public.kdo_system_testing_runs (
    run_id          TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('read_only', 'staging_mutation')),
    status          TEXT NOT NULL CHECK (status IN (
        'pending', 'running', 'retry_due', 'succeeded', 'failed', 'cancelled', 'dead_letter'
    )),
    idempotency_key TEXT NOT NULL,
    request_json    TEXT NOT NULL,
    result_json     TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts    INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    lease_owner     TEXT,
    lease_expires_at DOUBLE PRECISION,
    next_attempt_at DOUBLE PRECISION NOT NULL,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    terminal_at     TEXT,
    UNIQUE (tenant_id, workspace_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_kdo_st_runs_claim
    ON public.kdo_system_testing_runs (tenant_id, workspace_id, status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_kdo_st_runs_lease
    ON public.kdo_system_testing_runs (status, lease_expires_at);

CREATE TABLE IF NOT EXISTS public.kdo_system_testing_worker_control (
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    paused       BOOLEAN NOT NULL DEFAULT FALSE,
    paused_by    TEXT,
    paused_at    TEXT,
    reason       TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (tenant_id, workspace_id)
);

CREATE TABLE IF NOT EXISTS public.kdo_system_testing_notifications (
    notification_id TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    run_id          TEXT,
    event_type      TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message         TEXT NOT NULL,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    delivered_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_kdo_st_notifications_scope
    ON public.kdo_system_testing_notifications (tenant_id, workspace_id, created_at DESC);

ALTER TABLE public.kdo_system_testing_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_system_testing_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_system_testing_worker_control ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_system_testing_notifications ENABLE ROW LEVEL SECURITY;

-- Supabase-specific roles are absent in plain PostgreSQL (local bootstrap and
-- CI). Apply the same least-privilege grants only where the roles exist.
DO $$
DECLARE
    role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL ON TABLE public.kdo_system_testing_evidence, '
                'public.kdo_system_testing_runs, '
                'public.kdo_system_testing_worker_control, '
                'public.kdo_system_testing_notifications FROM %I',
                role_name
            );
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT, INSERT ON TABLE public.kdo_system_testing_evidence TO service_role;
        GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_system_testing_runs TO service_role;
        GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_system_testing_worker_control TO service_role;
        GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_system_testing_notifications TO service_role;
    END IF;
END;
$$;

COMMENT ON TABLE public.kdo_system_testing_evidence IS
'Append-only per-tenant/workspace SHA-256 evidence chain for the KDO System Testing Engine. UPDATE and DELETE are rejected by trigger.';
COMMENT ON TABLE public.kdo_system_testing_runs IS
'Durable leased run queue for the KDO System Testing Engine. Claim uses FOR UPDATE SKIP LOCKED.';
COMMENT ON TABLE public.kdo_system_testing_worker_control IS
'Authorized, audited pause/resume state for unattended KDO System Testing workers.';
COMMENT ON TABLE public.kdo_system_testing_notifications IS
'Durable operator notification outbox for unattended KDO System Testing runs.';
