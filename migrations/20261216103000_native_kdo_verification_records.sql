-- Native KDO Verification Engine: append-only signed verification ledger.
-- Provision one dedicated LOGIN role per workspace out-of-band. Each login
-- must inherit kdo_verification_writer only, and must be bound to exactly one
-- workspace in kdo_verification_workspace_bindings. Never reuse a verifier
-- database login across workspaces or grant it to service_role/Director.
-- app.workspace_id is only a transaction-local scope guard; session_user's
-- immutable login-to-workspace binding is the second, independent RLS check.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kdo_verification_writer') THEN
    CREATE ROLE kdo_verification_writer NOLOGIN NOBYPASSRLS INHERIT;
  END IF;
END
$$;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_roles
     WHERE rolname = 'kdo_verification_writer'
       AND (rolcanlogin OR rolsuper OR rolbypassrls OR NOT rolinherit
            OR rolcreatedb OR rolcreaterole OR rolreplication)
  ) THEN
    RAISE EXCEPTION 'kdo_verification_writer must remain NOLOGIN, NOSUPERUSER, NOBYPASSRLS, INHERIT';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role')
     AND pg_has_role('service_role', 'kdo_verification_writer', 'member') THEN
    RAISE EXCEPTION 'service_role must not inherit kdo_verification_writer';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_auth_members
     WHERE member = (SELECT oid FROM pg_roles WHERE rolname = 'kdo_verification_writer')
  ) THEN
    RAISE EXCEPTION 'kdo_verification_writer must not inherit any other role';
  END IF;
END
$$;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_roles
     WHERE rolname = 'service_role' AND NOT rolbypassrls
  ) THEN
    RAISE EXCEPTION 'service_role_must_bypass_rls_for_existing_backend_access';
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS public.kdo_verification_records (
    verification_id TEXT PRIMARY KEY CHECK (length(btrim(verification_id)) BETWEEN 1 AND 160),
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(btrim(mission_id)) BETWEEN 1 AND 160),
    task_id TEXT NOT NULL CHECK (length(btrim(task_id)) BETWEEN 1 AND 160),
    verifier_id TEXT NOT NULL CHECK (length(btrim(verifier_id)) BETWEEN 1 AND 160),
    producer_id TEXT NOT NULL CHECK (length(btrim(producer_id)) BETWEEN 1 AND 160),
    signer_key_id TEXT NOT NULL CHECK (length(btrim(signer_key_id)) BETWEEN 1 AND 160),
    result TEXT NOT NULL CHECK (result IN ('PASS', 'FAIL', 'UNCERTAIN', 'INSUFFICIENT_EVIDENCE')),
    record_hash TEXT NOT NULL CHECK (record_hash ~ '^[0-9a-f]{64}$'),
    record_json JSONB NOT NULL CHECK (jsonb_typeof(record_json) = 'object'),
    verified_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT kdo_verification_records_scope_identity
      UNIQUE (workspace_id, mission_id, task_id, verification_id),
    CONSTRAINT kdo_verification_records_record_scope CHECK (
      record_json->>'verification_id' = verification_id
      AND record_json->>'workspace_id' = workspace_id
      AND record_json->>'mission_id' = mission_id
      AND record_json->>'task_id' = task_id
      AND record_json->>'verifier_id' = verifier_id
      AND record_json->>'signer_key_id' = signer_key_id
      AND record_json->>'result' = result
    )
);

CREATE INDEX IF NOT EXISTS kdo_verification_records_task_timeline
  ON public.kdo_verification_records (workspace_id, mission_id, task_id, created_at DESC);

-- Administrators provision a distinct login per workspace and insert exactly
-- one immutable binding for that login. The verifier login receives SELECT
-- only; it cannot create, alter, or delete its own tenant binding.
CREATE TABLE IF NOT EXISTS public.kdo_verification_workspace_bindings (
    database_role_name TEXT PRIMARY KEY
      CHECK (length(btrim(database_role_name)) BETWEEN 1 AND 128),
    workspace_id TEXT NOT NULL UNIQUE
      CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

REVOKE ALL ON TABLE public.kdo_verification_workspace_bindings
  FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.kdo_verification_workspace_bindings
  TO kdo_verification_writer;

-- The verifier may read only the binding for its immutable session_user.
ALTER TABLE public.kdo_verification_workspace_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verification_workspace_bindings FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS kdo_verification_writer_own_binding
  ON public.kdo_verification_workspace_bindings;
CREATE POLICY kdo_verification_writer_own_binding
  ON public.kdo_verification_workspace_bindings
  FOR SELECT TO kdo_verification_writer
  USING (database_role_name = session_user::text);

-- Give the isolated verifier a read-only, one-workspace view of canonical
-- Director task state and the System Testing evidence source. The database
-- login binding and transaction-local workspace pin must both agree.
REVOKE ALL ON TABLE
  public.director_tasks,
  public.director_missions,
  public.director_mission_events,
  public.kdo_system_testing_evidence
  FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE
  public.director_tasks,
  public.director_missions,
  public.director_mission_events,
  public.kdo_system_testing_evidence
  TO kdo_verification_writer;

ALTER TABLE public.director_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_tasks FORCE ROW LEVEL SECURITY;
ALTER TABLE public.director_missions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_missions FORCE ROW LEVEL SECURITY;
ALTER TABLE public.director_mission_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_mission_events FORCE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_system_testing_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_system_testing_evidence FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.director_tasks;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.director_tasks
  FOR SELECT TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1 FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = director_tasks.workspace_id
         AND binding.enabled IS TRUE
    )
  );

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.director_missions;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.director_missions
  FOR SELECT TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1 FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = director_missions.workspace_id
         AND binding.enabled IS TRUE
    )
  );

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.director_mission_events;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.director_mission_events
  FOR SELECT TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1 FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = director_mission_events.workspace_id
         AND binding.enabled IS TRUE
    )
  );

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.kdo_system_testing_evidence;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.kdo_system_testing_evidence
  FOR SELECT TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1 FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_system_testing_evidence.workspace_id
         AND binding.enabled IS TRUE
    )
  );

ALTER TABLE public.kdo_verification_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verification_records FORCE ROW LEVEL SECURITY;

REVOKE ALL ON SCHEMA public FROM kdo_verification_writer;
GRANT USAGE ON SCHEMA public TO kdo_verification_writer;
REVOKE ALL ON TABLE public.kdo_verification_records
  FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON TABLE public.kdo_verification_records
  TO kdo_verification_writer;

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.kdo_verification_records;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.kdo_verification_records
  FOR ALL TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verification_records.workspace_id
         AND binding.enabled IS TRUE
    )
  )
  WITH CHECK (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verification_records.workspace_id
         AND binding.enabled IS TRUE
    )
  );

CREATE OR REPLACE FUNCTION public.reject_kdo_verification_record_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'kdo_verification_records_are_append_only';
END;
$$;

DROP TRIGGER IF EXISTS kdo_verification_records_append_only
  ON public.kdo_verification_records;
CREATE TRIGGER kdo_verification_records_append_only
  BEFORE UPDATE OR DELETE ON public.kdo_verification_records
  FOR EACH ROW EXECUTE FUNCTION public.reject_kdo_verification_record_mutation();

REVOKE ALL ON FUNCTION public.reject_kdo_verification_record_mutation()
  FROM PUBLIC, anon, authenticated, service_role;
COMMENT ON TABLE public.kdo_verification_records IS
  'Append-only signed independent verification ledger. No execution or publishing authority is conveyed by a record.';
COMMENT ON TABLE public.kdo_verification_workspace_bindings IS
  'Privileged-admin-managed immutable mapping from one dedicated verifier database login to exactly one workspace.';
COMMENT ON ROLE kdo_verification_writer IS
  'Least-privilege append/read role for the isolated KDO Verification Engine; never grant to Director or service_role.';
