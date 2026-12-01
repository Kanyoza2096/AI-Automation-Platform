-- Cover the run_id foreign key for parent-row restriction checks and scoped receipt lookups.
CREATE INDEX IF NOT EXISTS idx_director_collaboration_attempts_run_fk
    ON public.director_collaboration_attempt_receipts (run_id, workspace_id);
