-- Dedicated read-only Agent Registry identity for the isolated verifier.
-- RLS derives the allowed workspace from session_user's enabled binding.
-- Create with restricted attributes up front: Supabase's migration executor
-- cannot ALTER role security attributes after creation.
DO $$
DECLARE
    reader_role pg_roles%ROWTYPE;
BEGIN
    SELECT * INTO reader_role
      FROM pg_roles
     WHERE rolname = 'kdo_agent_registry_reader';

    IF NOT FOUND THEN
        CREATE ROLE kdo_agent_registry_reader
            NOLOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    ELSIF reader_role.rolcanlogin
       OR NOT reader_role.rolinherit
       OR reader_role.rolsuper
       OR reader_role.rolcreatedb
       OR reader_role.rolcreaterole
       OR reader_role.rolreplication
       OR reader_role.rolbypassrls THEN
        RAISE EXCEPTION
            'Existing kdo_agent_registry_reader role has unsafe attributes; refusing to alter it';
    END IF;
END
$$;

REVOKE ALL ON TABLE
    public.agent_identities,
    public.agent_capability_permissions,
    public.agent_workload_key_bindings,
    public.agent_workload_sessions,
    public.kdo_verification_workspace_bindings
FROM kdo_agent_registry_reader;

GRANT SELECT ON TABLE
    public.agent_identities,
    public.agent_capability_permissions,
    public.agent_workload_key_bindings,
    public.agent_workload_sessions,
    public.kdo_verification_workspace_bindings
TO kdo_agent_registry_reader;

DROP POLICY IF EXISTS kdo_verification_registry_reader_own_binding
    ON public.kdo_verification_workspace_bindings;
CREATE POLICY kdo_verification_registry_reader_own_binding
    ON public.kdo_verification_workspace_bindings
    FOR SELECT TO kdo_agent_registry_reader
    USING (database_role_name = session_user::text AND enabled);

DROP POLICY IF EXISTS kdo_verification_registry_reader_identity_scope
    ON public.agent_identities;
CREATE POLICY kdo_verification_registry_reader_identity_scope
    ON public.agent_identities
    FOR SELECT TO kdo_agent_registry_reader
    USING (
        workspace_id = (
            SELECT b.workspace_id
              FROM public.kdo_verification_workspace_bindings AS b
             WHERE b.database_role_name = session_user::text
               AND b.enabled
        )
    );

DROP POLICY IF EXISTS kdo_verification_registry_reader_permission_scope
    ON public.agent_capability_permissions;
CREATE POLICY kdo_verification_registry_reader_permission_scope
    ON public.agent_capability_permissions
    FOR SELECT TO kdo_agent_registry_reader
    USING (
        workspace_id = (
            SELECT b.workspace_id
              FROM public.kdo_verification_workspace_bindings AS b
             WHERE b.database_role_name = session_user::text
               AND b.enabled
        )
    );

DROP POLICY IF EXISTS kdo_verification_registry_reader_key_scope
    ON public.agent_workload_key_bindings;
CREATE POLICY kdo_verification_registry_reader_key_scope
    ON public.agent_workload_key_bindings
    FOR SELECT TO kdo_agent_registry_reader
    USING (
        workspace_id = (
            SELECT b.workspace_id
              FROM public.kdo_verification_workspace_bindings AS b
             WHERE b.database_role_name = session_user::text
               AND b.enabled
        )
    );

DROP POLICY IF EXISTS kdo_verification_registry_reader_session_scope
    ON public.agent_workload_sessions;
CREATE POLICY kdo_verification_registry_reader_session_scope
    ON public.agent_workload_sessions
    FOR SELECT TO kdo_agent_registry_reader
    USING (
        workspace_id = (
            SELECT b.workspace_id
              FROM public.kdo_verification_workspace_bindings AS b
             WHERE b.database_role_name = session_user::text
               AND b.enabled
        )
    );

COMMENT ON ROLE kdo_agent_registry_reader IS
    'Read-only, RLS-fenced Agent Registry access for the isolated KDO verifier; grant to one workspace-bound login only.';
