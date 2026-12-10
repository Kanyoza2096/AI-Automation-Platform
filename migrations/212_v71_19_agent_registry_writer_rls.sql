-- V71.19 — dedicated least-privilege Agent Registry writer boundary.
--
-- This migration is additive: it does NOT revoke service_role privileges because
-- existing onboarding and hydration consumers still use the Supabase client.
-- Cutover/revocation is a later migration after every consumer has moved.
--
-- Provision a dedicated LOGIN role out-of-band, store its DSN only in the KDO
-- backend secret store as KDO_AGENT_REGISTRY_DATABASE_URL, and grant it
-- membership in kdo_agent_registry_writer. The LOGIN role must be NOBYPASSRLS
-- and INHERIT. Never grant this membership to service_role or an agent runtime.
--
-- SECURITY LIMITATION: app.workspace_id is supplied by the backend process.
-- These policies defend against accidental unscoped queries but do not
-- independently authenticate a tenant against a compromised process holding
-- this shared login. Do not treat this as a complete cross-tenant isolation
-- boundary until per-workspace credentials or a trusted workspace-binding
-- broker is implemented.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kdo_agent_registry_writer') THEN
    CREATE ROLE kdo_agent_registry_writer NOLOGIN NOBYPASSRLS INHERIT;
  END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO kdo_agent_registry_writer;
GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_identities TO kdo_agent_registry_writer;
GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_capability_permissions TO kdo_agent_registry_writer;

ALTER TABLE public.agent_identities ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_identities FORCE ROW LEVEL SECURITY;
ALTER TABLE public.agent_capability_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_capability_permissions FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS kdo_registry_writer_workspace_identity ON public.agent_identities;
CREATE POLICY kdo_registry_writer_workspace_identity
  ON public.agent_identities
  FOR ALL
  TO kdo_agent_registry_writer
  USING (workspace_id = current_setting('app.workspace_id', true))
  WITH CHECK (workspace_id = current_setting('app.workspace_id', true));

DROP POLICY IF EXISTS kdo_registry_writer_workspace_permissions ON public.agent_capability_permissions;
CREATE POLICY kdo_registry_writer_workspace_permissions
  ON public.agent_capability_permissions
  FOR ALL
  TO kdo_agent_registry_writer
  USING (workspace_id = current_setting('app.workspace_id', true))
  WITH CHECK (workspace_id = current_setting('app.workspace_id', true));

COMMENT ON ROLE kdo_agent_registry_writer IS
  'Least-privilege V71 Agent Registry table role; transaction-local workspace guard is defense-in-depth, not independent tenant authentication.';
