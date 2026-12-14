-- Persistent workflow checkpoints for the existing automation-job lifecycle.
--
-- A checkpoint is a durable resume cursor for one automation job. It records
-- the ordered step identity, the last completed step, the next step, bounded
-- continuation context, a compare-and-set version, and the external-action
-- state. It is deliberately not a second orchestration engine.
--
-- Safety invariants enforced by the application:
--   * completed steps are never replayed;
--   * a missing/corrupt/mismatched checkpoint holds instead of starting at 1;
--   * an external-action step is only repeated when the checkpoint and the
--     existing execution ledger/outbox prove it was not handed off;
--   * two workers cannot advance the same checkpoint because every write is a
--     single-row UPDATE guarded by the version column.
--
-- Rollout is opt-in (KDO_WORKFLOW_CHECKPOINTS_ENABLED); legacy jobs keep
-- running unchanged until an operator enables checkpointing.

CREATE TABLE IF NOT EXISTS public.workflow_checkpoints (
    checkpoint_id          TEXT PRIMARY KEY,

    -- Automation job identity. automation_job_id matches the workflow context
    -- job_id (pub_*), which is also the identifier used by publish_outbox and
    -- the execution ledger. automation_job_pk preserves the automation_jobs.id
    -- primary key for direct joins.
    automation_job_id      TEXT NOT NULL,
    automation_job_pk      TEXT,
    workspace_id           TEXT NOT NULL,
    brand_id               TEXT NOT NULL,
    workflow_name          TEXT NOT NULL,
    workflow_fingerprint   TEXT NOT NULL,
    execution_id           TEXT NOT NULL DEFAULT '',
    idempotency_key        TEXT,

    -- Schema and compare-and-set version. version is incremented by every
    -- successful conditional update.
    checkpoint_version     INTEGER NOT NULL DEFAULT 1 CHECK (checkpoint_version >= 1),
    version                BIGINT NOT NULL DEFAULT 1 CHECK (version >= 1),
    status                 TEXT NOT NULL DEFAULT 'in_progress'
                           CHECK (status IN ('in_progress', 'completed', 'held')),
    attempt_count          INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),

    -- Ordered step identity and cursor.
    step_order             JSONB NOT NULL DEFAULT '[]'::jsonb,
    completed_steps        JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_completed_step    TEXT,
    last_completed_index   INTEGER NOT NULL DEFAULT -1 CHECK (last_completed_index >= -1),
    next_step              TEXT,
    next_step_index        INTEGER NOT NULL DEFAULT 0 CHECK (next_step_index >= 0),
    current_step_state     TEXT NOT NULL DEFAULT 'pending'
                           CHECK (current_step_state IN (
                               'pending', 'running', 'completed', 'failed', 'skipped'
                           )),

    -- Bounded continuation state. Application serialization excludes secrets
    -- and raw media bytes; this table does not attempt to redact content.
    step_outputs           JSONB NOT NULL DEFAULT '{}'::jsonb,
    external_action_state  JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- Hold diagnostics are bounded operational text, never content payloads.
    hold_reason            TEXT,
    hold_code              TEXT,
    last_error             TEXT,
    last_error_code        TEXT,

    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    checkpointed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (workspace_id, automation_job_id, workflow_name)
);

CREATE INDEX IF NOT EXISTS idx_workflow_checkpoints_job
    ON public.workflow_checkpoints (workspace_id, automation_job_id);

CREATE INDEX IF NOT EXISTS idx_workflow_checkpoints_held
    ON public.workflow_checkpoints (workspace_id, updated_at DESC)
    WHERE status = 'held';

CREATE OR REPLACE FUNCTION public.update_workflow_checkpoints_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    NEW.checkpointed_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_workflow_checkpoints_updated_at
    ON public.workflow_checkpoints;
CREATE TRIGGER trg_workflow_checkpoints_updated_at
    BEFORE UPDATE ON public.workflow_checkpoints
    FOR EACH ROW
    EXECUTE FUNCTION public.update_workflow_checkpoints_updated_at();

ALTER TABLE public.workflow_checkpoints ENABLE ROW LEVEL SECURITY;

-- Supabase-specific roles are absent in plain PostgreSQL (local bootstrap and
-- CI). Apply least-privilege grants only where the roles exist.
DO $$
DECLARE
    role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL ON TABLE public.workflow_checkpoints FROM %I',
                role_name
            );
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT, INSERT, UPDATE ON TABLE public.workflow_checkpoints TO service_role;
    END IF;
END;
$$;

COMMENT ON TABLE public.workflow_checkpoints IS
'Durable per-automation-job workflow resume cursor. Application writes are version-guarded; completed steps are never replayed.';
COMMENT ON COLUMN public.workflow_checkpoints.automation_job_id IS
'Workflow context job_id (pub_*). Matches publish_outbox.automation_job_id and the execution ledger lineage.';
COMMENT ON COLUMN public.workflow_checkpoints.version IS
'Compare-and-set version. Every successful UPDATE increments it; a stale writer must hold, not retry from step 1.';
COMMENT ON COLUMN public.workflow_checkpoints.step_outputs IS
'Bounded, secret-minimized continuation context. Raw media bytes are never persisted.';
COMMENT ON COLUMN public.workflow_checkpoints.external_action_state IS
'Per-step durable side-effect state: none/starting/handed_off/confirmed/uncertain/failed_not_executed.';
