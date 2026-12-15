-- Keep failed-job evidence probes index-backed. The checkpoint-safe sweep checks
-- action/publish ledgers before it may archive a FAILED row. These predicates
-- intentionally search by logical job identity or idempotency key without a
-- workspace filter, so workspace-prefixed composite indexes cannot serve them.
--
-- action_outbox is particularly wide (JSON payloads and TOASTed parameters); a
-- sequential scan for every failed job makes a small sweep batch exceed the
-- PostgREST statement timeout as the outbox grows.

CREATE INDEX IF NOT EXISTS idx_action_outbox_sweep_automation_job_id
    ON public.action_outbox ((parameters->>'automation_job_id'));

CREATE INDEX IF NOT EXISTS idx_action_outbox_sweep_idempotency_key
    ON public.action_outbox (idempotency_key);

CREATE INDEX IF NOT EXISTS idx_publish_outbox_sweep_idempotency_key
    ON public.publish_outbox (idempotency_key);

CREATE INDEX IF NOT EXISTS idx_external_execution_ledger_sweep_idempotency_key
    ON public.external_execution_ledger (idempotency_key);

COMMENT ON INDEX public.idx_action_outbox_sweep_automation_job_id IS
    'Supports exact failed-job external-action evidence checks without scanning wide action_outbox payload rows.';
COMMENT ON INDEX public.idx_action_outbox_sweep_idempotency_key IS
    'Supports exact failed-job idempotency evidence checks.';
COMMENT ON INDEX public.idx_publish_outbox_sweep_idempotency_key IS
    'Supports exact failed-job publish evidence checks.';
COMMENT ON INDEX public.idx_external_execution_ledger_sweep_idempotency_key IS
    'Supports exact failed-job execution-ledger evidence checks.';
