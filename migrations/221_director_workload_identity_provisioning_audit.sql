-- V71.31 — durable, workspace-scoped audit for Director workload identity provisioning.
CREATE TABLE IF NOT EXISTS public.agent_workload_identity_audit (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    agent_id text NOT NULL,
    actor_id text NOT NULL,
    event_type text NOT NULL CHECK (event_type = 'director_identity_provisioned'),
    reason text NOT NULL CHECK (length(btrim(reason)) >= 8),
    details jsonb NOT NULL CHECK (jsonb_typeof(details) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_workload_identity_audit_workspace_created_idx
    ON public.agent_workload_identity_audit (workspace_id, created_at DESC);
ALTER TABLE public.agent_workload_identity_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_workload_identity_audit FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS agent_workload_identity_audit_writer_insert
    ON public.agent_workload_identity_audit;
CREATE POLICY agent_workload_identity_audit_writer_insert
    ON public.agent_workload_identity_audit
    FOR INSERT TO kdo_agent_registry_writer
    WITH CHECK (workspace_id = nullif(current_setting('app.workspace_id', true), ''));
REVOKE ALL ON public.agent_workload_identity_audit FROM PUBLIC, anon, authenticated, service_role;
GRANT INSERT ON public.agent_workload_identity_audit TO kdo_agent_registry_writer;
GRANT USAGE ON SEQUENCE public.agent_workload_identity_audit_audit_id_seq
    TO kdo_agent_registry_writer;
