-- Phase 16.14: durable, workspace-scoped follow-up messages for engineering tasks.
-- Apply with the normal migration runner after 142_kdo_engineering_console_events.sql.
-- A follow-up is an operator note only: this table grants no approval, build,
-- execution, release, or credential authority.
CREATE TABLE IF NOT EXISTS public.kdo_engineering_task_messages (
    message_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 4000),
    body_digest TEXT NOT NULL CHECK (body_digest ~ '^[0-9a-f]{64}$'),
    delivery_state TEXT NOT NULL
      CHECK (delivery_state IN ('pending_consumer','dispatched','dispatch_failed')),
    delivery_consumer TEXT,
    correlation_id TEXT NOT NULL,
    dispatch_attempts INTEGER NOT NULL DEFAULT 0 CHECK (dispatch_attempts >= 0),
    last_dispatch_error TEXT,
    event_sequence_no BIGINT CHECK (event_sequence_no IS NULL OR event_sequence_no >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT kdo_eng_task_messages_idempotency_uq
      UNIQUE (tenant_id, workspace_id, task_id, idempotency_key),
    CONSTRAINT kdo_eng_task_messages_task_fk FOREIGN KEY (tenant_id, workspace_id, task_id)
      REFERENCES public.kdo_engineering_tasks(tenant_id, workspace_id, task_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_kdo_eng_task_messages_scope
  ON public.kdo_engineering_task_messages(tenant_id, workspace_id, task_id, created_at);
ALTER TABLE public.kdo_engineering_task_messages ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.kdo_engineering_task_messages FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_engineering_task_messages TO service_role;
COMMENT ON TABLE public.kdo_engineering_task_messages IS
  'Durable workspace-scoped engineering follow-up messages. A recorded follow-up never approves a plan, starts a build, or executes code; delivery_state reports whether a real task-agent consumer accepted it.';
