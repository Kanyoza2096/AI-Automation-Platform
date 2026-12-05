-- Add explicit ownership boundaries to durable Director cognition.
--
-- Existing cognition rows predate reliable ownership metadata. They are
-- intentionally classified as legacy_unclassified rather than platform so
-- they cannot silently become shared learning evidence after this migration.
-- New platform and workspace records must carry an explicit scope.

ALTER TABLE public.director_decision_traces
    ADD COLUMN IF NOT EXISTS scope_type TEXT NOT NULL DEFAULT 'legacy_unclassified',
    ADD COLUMN IF NOT EXISTS workspace_id TEXT;

ALTER TABLE public.director_decision_memory
    ADD COLUMN IF NOT EXISTS scope_type TEXT NOT NULL DEFAULT 'legacy_unclassified',
    ADD COLUMN IF NOT EXISTS workspace_id TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'director_decision_traces_scope_check'
          AND conrelid = 'public.director_decision_traces'::regclass
    ) THEN
        ALTER TABLE public.director_decision_traces
            ADD CONSTRAINT director_decision_traces_scope_check
            CHECK (
                (scope_type = 'workspace'
                    AND workspace_id IS NOT NULL
                    AND length(btrim(workspace_id)) > 0)
                OR
                (scope_type IN ('platform', 'legacy_unclassified')
                    AND workspace_id IS NULL)
            ) NOT VALID;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'director_decision_memory_scope_check'
          AND conrelid = 'public.director_decision_memory'::regclass
    ) THEN
        ALTER TABLE public.director_decision_memory
            ADD CONSTRAINT director_decision_memory_scope_check
            CHECK (
                (scope_type = 'workspace'
                    AND workspace_id IS NOT NULL
                    AND length(btrim(workspace_id)) > 0)
                OR
                (scope_type IN ('platform', 'legacy_unclassified')
                    AND workspace_id IS NULL)
            ) NOT VALID;
    END IF;
END $$;

ALTER TABLE public.director_decision_traces
    VALIDATE CONSTRAINT director_decision_traces_scope_check;
ALTER TABLE public.director_decision_memory
    VALIDATE CONSTRAINT director_decision_memory_scope_check;

CREATE INDEX IF NOT EXISTS idx_director_decision_traces_scope_timestamp
    ON public.director_decision_traces (scope_type, workspace_id, timestamp DESC);

CREATE INDEX IF NOT EXISTS idx_director_decision_memory_scope_timestamp
    ON public.director_decision_memory (scope_type, workspace_id, timestamp DESC);

-- These tables remain backend-only. Workspace filtering is enforced in the
-- trusted service layer; browser-facing roles receive no direct table access.
ALTER TABLE public.director_decision_traces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_decision_memory ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_decision_traces FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_decision_memory FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_decision_traces TO service_role;
GRANT ALL ON TABLE public.director_decision_memory TO service_role;
