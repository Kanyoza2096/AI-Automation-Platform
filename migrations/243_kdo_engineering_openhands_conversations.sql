-- KDO AI Engineering Vertical: durable OpenHands Cloud conversation links.
-- One row per (tenant_id, workspace_id, task_id); the primary key is the KDO-side
-- idempotency key because the provider publishes no idempotency contract.
-- A stored link may never be rewritten to a different approved plan digest or
-- base revision: a changed plan requires explicit operator reconciliation, not a
-- silent second conversation.
--
-- Recorded values are provider identifiers and provenance only. No API key,
-- session credential, token, prompt body, provider transcript, or provider
-- output is stored here, and no column carries execution, verification,
-- approval, publish, merge, or deploy authority.
--
-- Apply after 151_kdo_engineering_plan_approval_task_scope.sql (task scope
-- uniqueness). Rollback is the two statements at the end of this file.

CREATE TABLE IF NOT EXISTS public.kdo_engineering_openhands_conversations (
    tenant_id TEXT NOT NULL CHECK (tenant_id <> ''),
    workspace_id TEXT NOT NULL CHECK (workspace_id <> ''),
    task_id TEXT NOT NULL CHECK (task_id <> ''),
    provider TEXT NOT NULL DEFAULT 'openhands_cloud'
        CHECK (provider = 'openhands_cloud'),
    task_revision BIGINT NOT NULL CHECK (task_revision >= 1),
    plan_digest TEXT NOT NULL CHECK (plan_digest ~ '^[0-9a-f]{64}$'),
    repository_full_name TEXT NOT NULL CHECK (repository_full_name <> ''),
    base_revision TEXT NOT NULL CHECK (base_revision ~ '^[0-9a-f]{40,64}$'),
    start_task_id TEXT NOT NULL CHECK (start_task_id <> ''),
    app_conversation_id TEXT,
    sandbox_id TEXT,
    agent_server_url TEXT CHECK (
        agent_server_url IS NULL OR char_length(agent_server_url) <= 2048
    ),
    start_task_status TEXT NOT NULL CHECK (start_task_status <> ''),
    correlation_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, workspace_id, task_id),
    CONSTRAINT kdo_eng_openhands_conversations_task_fk
      FOREIGN KEY (tenant_id, workspace_id, task_id)
      REFERENCES public.kdo_engineering_tasks (tenant_id, workspace_id, task_id)
      ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_kdo_eng_openhands_conversations_task_id
    ON public.kdo_engineering_openhands_conversations (task_id);

ALTER TABLE public.kdo_engineering_openhands_conversations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.kdo_engineering_openhands_conversations
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.kdo_engineering_openhands_conversations
    TO service_role;

COMMENT ON TABLE public.kdo_engineering_openhands_conversations IS
'Workspace-scoped association between one approved KDO engineering task revision and one OpenHands Cloud conversation. Provider output is untrusted evidence; this table grants no execution, verification, publish, merge or deploy authority.';

-- Rollback:
-- DROP TABLE IF EXISTS public.kdo_engineering_openhands_conversations;
