-- V71.19 — dedicated least-privilege Agent Registry writer boundary.
--
-- This migration is additive: it does NOT revoke service_role privileges because
-- existing onboarding and hydration consumers still use the Supabase client.
-- Cutover/revocation is a later migration after every consumer has moved.
--
-- Provision a dedicated LOGIN role out-of-band, store its DSN only in the KDO
-- backend secret store as KDO_AGENT_REGISTRY_DATABASE_URL, and grant it
-- membership in kdo_agent_registry_writer. The LOGIN role must be NOBYPASSRLS
-- and INHERIT. The LOGIN role must not be a member of service_role or any
-- other privileged platform role. Never grant this membership to service_role
-- or an agent runtime. The repository checks both direct role attributes and
-- service_role membership before every operation.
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

-- Fail closed if a pre-existing role name has unsafe attributes.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_roles
     WHERE rolname = 'kdo_agent_registry_writer'
       AND (
         rolcanlogin OR rolsuper OR rolbypassrls OR NOT rolinherit
         OR rolcreatedb OR rolcreaterole OR rolreplication
       )
  ) THEN
    RAISE EXCEPTION 'kdo_agent_registry_writer must remain NOLOGIN, NOSUPERUSER, NOBYPASSRLS, INHERIT';
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role')
     AND pg_has_role('service_role', 'kdo_agent_registry_writer', 'member') THEN
    RAISE EXCEPTION 'service_role must not inherit kdo_agent_registry_writer';
  END IF;

  IF EXISTS (
    SELECT 1 FROM pg_auth_members
     WHERE member = (
       SELECT oid FROM pg_roles WHERE rolname = 'kdo_agent_registry_writer'
     )
  ) THEN
    RAISE EXCEPTION 'kdo_agent_registry_writer must not inherit any other role';
  END IF;
END
$$;

REVOKE ALL ON SCHEMA public FROM kdo_agent_registry_writer;
GRANT USAGE ON SCHEMA public TO kdo_agent_registry_writer;
REVOKE ALL ON TABLE public.agent_identities FROM kdo_agent_registry_writer;
REVOKE ALL ON TABLE public.agent_capability_permissions FROM kdo_agent_registry_writer;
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
