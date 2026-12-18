-- Allow separate verifier and registry-reader logins for the same workspace.
-- Each login remains uniquely bound to exactly one workspace; a workspace may
-- have multiple dedicated logins with different least-privilege role memberships.
ALTER TABLE public.kdo_verification_workspace_bindings
  DROP CONSTRAINT IF EXISTS kdo_verification_workspace_bindings_workspace_id_key;

CREATE INDEX IF NOT EXISTS kdo_verification_workspace_bindings_workspace_idx
  ON public.kdo_verification_workspace_bindings (workspace_id);

-- The initial registry-reader policies used a scalar subquery, which becomes
-- ambiguous when multiple distinct logins are bound to the same workspace.
-- EXISTS preserves the immutable session_user fence while supporting that model.
DROP POLICY IF EXISTS kdo_verification_registry_reader_identity_scope
  ON public.agent_identities;
CREATE POLICY kdo_verification_registry_reader_identity_scope
  ON public.agent_identities
  FOR SELECT TO kdo_agent_registry_reader
  USING (
    EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS b
       WHERE b.database_role_name = session_user::text
         AND b.enabled IS TRUE
         AND b.workspace_id = agent_identities.workspace_id
    )
  );

DROP POLICY IF EXISTS kdo_verification_registry_reader_permission_scope
  ON public.agent_capability_permissions;
CREATE POLICY kdo_verification_registry_reader_permission_scope
  ON public.agent_capability_permissions
  FOR SELECT TO kdo_agent_registry_reader
  USING (
    EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS b
       WHERE b.database_role_name = session_user::text
         AND b.enabled IS TRUE
         AND b.workspace_id = agent_capability_permissions.workspace_id
    )
  );

DROP POLICY IF EXISTS kdo_verification_registry_reader_key_scope
  ON public.agent_workload_key_bindings;
CREATE POLICY kdo_verification_registry_reader_key_scope
  ON public.agent_workload_key_bindings
  FOR SELECT TO kdo_agent_registry_reader
  USING (
    EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS b
       WHERE b.database_role_name = session_user::text
         AND b.enabled IS TRUE
         AND b.workspace_id = agent_workload_key_bindings.workspace_id
    )
  );

DROP POLICY IF EXISTS kdo_verification_registry_reader_session_scope
  ON public.agent_workload_sessions;
CREATE POLICY kdo_verification_registry_reader_session_scope
  ON public.agent_workload_sessions
  FOR SELECT TO kdo_agent_registry_reader
  USING (
    EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS b
       WHERE b.database_role_name = session_user::text
         AND b.enabled IS TRUE
         AND b.workspace_id = agent_workload_sessions.workspace_id
    )
  );

COMMENT ON TABLE public.kdo_verification_workspace_bindings IS
  'Privileged-admin-managed mapping from each dedicated verifier database login to exactly one workspace; multiple distinct logins may be bound to the same workspace.';
