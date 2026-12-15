-- Represent the durable scheduler-to-Director handoff explicitly.
-- A delegated job is no longer queued for the publishing scheduler and is not
-- falsely marked PUBLISHED. Director mission completion must later reconcile
-- this row to PUBLISHED/FAILED through the existing job lifecycle boundary.

BEGIN;

ALTER TABLE public.automation_jobs
    DROP CONSTRAINT IF EXISTS automation_jobs_status_check;

ALTER TABLE public.automation_jobs
    ADD CONSTRAINT automation_jobs_status_check
    CHECK (status IN (
        'CREATED', 'QUEUED', 'RUNNING', 'DELEGATED',
        'GENERATING', 'VALIDATING', 'RENDERING',
        'READY', 'PUBLISHING', 'PUBLISHED',
        'FAILED', 'CANCELLED', 'RETRY_PENDING', 'STALE'
    ));

COMMENT ON COLUMN public.automation_jobs.status IS
'Job lifecycle includes DELEGATED: the scheduler durably handed a scheduled slot to Director and awaits mission outcome. DELEGATED is not PUBLISHED and is excluded from queued/stale worker processing.';

COMMIT;
