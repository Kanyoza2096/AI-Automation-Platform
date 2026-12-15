-- Targeted lookup used by JobService.archive_abandoned_unstarted_job.
-- The action_type predicate is partial so unrelated action intents do not
-- occupy the index; the JSON expression matches PostgREST's
-- parameters->>automation_job_id equality filter.
CREATE INDEX IF NOT EXISTS idx_action_outbox_workspace_publish_job
  ON public.action_outbox (workspace_id, (parameters ->> 'automation_job_id'))
  WHERE action_type = 'publish_content';
