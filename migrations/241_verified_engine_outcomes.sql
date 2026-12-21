-- Durable, append-only attribution of independently verified engine outcomes.
--
-- Each row states that a signed, independent PASS verification for one
-- workspace/mission/task belongs to a specific engine + capability. The
-- engine/capability binding is read from committed canonical mission state
-- (task_results / task_assignments), never from worker-wave membership.
--
-- The ledger is written only by a dedicated kdo_verification_writer login bound
-- to exactly one workspace. service_role, anon, authenticated and the Director
-- backend are explicitly denied. The table is append-only: UPDATE and DELETE are
-- revoked and blocked by a trigger even for the table owner. Attribution is
-- advisory only; it grants no execution, verification or publication authority.
--
-- This migration is intentionally ordered after the native verification ledger
-- and is order-independent: it (re)creates the shared role and the workspace
-- bindings table it depends on if an earlier run has not created them yet.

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
       AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreatedb
            OR rolcreaterole OR rolreplication)
  ) THEN
    RAISE EXCEPTION 'kdo_verification_writer must remain NOLOGIN, NOSUPERUSER, NOBYPASSRLS';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role')
     AND pg_has_role('service_role', 'kdo_verification_writer', 'member') THEN
    RAISE EXCEPTION 'service_role must not inherit kdo_verification_writer';
  END IF;
END
$$;

-- Shared workspace bindings table. The native verification migration also
-- creates it; IF NOT EXISTS keeps ordering irrelevant.
CREATE TABLE IF NOT EXISTS public.kdo_verification_workspace_bindings (
    database_role_name TEXT PRIMARY KEY
      CHECK (length(btrim(database_role_name)) BETWEEN 1 AND 128),
    workspace_id TEXT NOT NULL UNIQUE
      CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.kdo_verified_engine_outcomes (
    verification_id TEXT PRIMARY KEY
      CHECK (length(btrim(verification_id)) BETWEEN 1 AND 160),
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(btrim(mission_id)) BETWEEN 1 AND 160),
    task_id TEXT NOT NULL CHECK (length(btrim(task_id)) BETWEEN 1 AND 160),
    engine_id TEXT NOT NULL CHECK (length(btrim(engine_id)) BETWEEN 1 AND 128),
    capability TEXT NOT NULL CHECK (length(btrim(capability)) BETWEEN 1 AND 160),
    producer_id TEXT NOT NULL CHECK (length(btrim(producer_id)) BETWEEN 1 AND 160),
    verifier_id TEXT NOT NULL CHECK (length(btrim(verifier_id)) BETWEEN 1 AND 160),
    signer_key_id TEXT NOT NULL CHECK (length(btrim(signer_key_id)) BETWEEN 1 AND 160),
    result TEXT NOT NULL CHECK (result = 'PASS'),
    evidence_hash TEXT NOT NULL CHECK (evidence_hash ~ '^[0-9a-f]{64}$'),
    binding_source TEXT NOT NULL CHECK (binding_source IN (
        'director_mission_state.task_results',
        'director_mission_state.task_assignments'
    )),
    retention_class TEXT NOT NULL DEFAULT 'durable' CHECK (retention_class = 'durable'),
    record_hash TEXT NOT NULL CHECK (record_hash ~ '^[0-9a-f]{64}$'),
    record_json JSONB NOT NULL CHECK (jsonb_typeof(record_json) = 'object'),
    verified_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT kdo_verified_engine_outcomes_scope_identity
      UNIQUE (workspace_id, mission_id, task_id, verification_id),
    CONSTRAINT kdo_verified_engine_outcomes_record_scope CHECK (
        record_json->>'verification_id' = verification_id
        AND record_json->>'workspace_id' = workspace_id
        AND record_json->>'mission_id' = mission_id
        AND record_json->>'task_id' = task_id
        AND record_json->>'engine_id' = engine_id
        AND record_json->>'capability' = capability
        AND record_json->>'result' = result
        AND record_json->>'binding_source' = binding_source
        AND (record_json->>'grants_execution_authority')::boolean IS FALSE
        AND (record_json->>'grants_publish_authority')::boolean IS FALSE
    )
);

CREATE INDEX IF NOT EXISTS kdo_verified_engine_outcomes_engine_timeline
  ON public.kdo_verified_engine_outcomes
  (workspace_id, engine_id, capability, created_at DESC);

-- Append-only: block mutation for every role, including the table owner.
CREATE OR REPLACE FUNCTION public.kdo_verified_engine_outcomes_forbid_mutation()
RETURNS trigger LANGUAGE plpgsql AS $forbid_mutation$
BEGIN
  RAISE EXCEPTION 'kdo_verified_engine_outcomes is append-only';
END;
$forbid_mutation$;

DROP TRIGGER IF EXISTS kdo_verified_engine_outcomes_append_only
  ON public.kdo_verified_engine_outcomes;
CREATE TRIGGER kdo_verified_engine_outcomes_append_only
  BEFORE UPDATE OR DELETE ON public.kdo_verified_engine_outcomes
  FOR EACH ROW
  EXECUTE FUNCTION public.kdo_verified_engine_outcomes_forbid_mutation();

-- Privileges: only the isolated verifier login may read or append.
ALTER TABLE public.kdo_verification_workspace_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verification_workspace_bindings FORCE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verified_engine_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verified_engine_outcomes FORCE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.kdo_verified_engine_outcomes FROM PUBLIC;
DO $$
DECLARE
  role_name TEXT;
BEGIN
  FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
      EXECUTE format(
        'REVOKE ALL ON TABLE public.kdo_verified_engine_outcomes FROM %I', role_name
      );
      EXECUTE format(
        'REVOKE ALL ON TABLE public.kdo_verification_workspace_bindings FROM %I', role_name
      );
    END IF;
  END LOOP;
END
$$;
REVOKE ALL ON TABLE public.kdo_verification_workspace_bindings FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO kdo_verification_writer;
GRANT SELECT ON TABLE public.kdo_verification_workspace_bindings
  TO kdo_verification_writer;
GRANT SELECT, INSERT ON TABLE public.kdo_verified_engine_outcomes
  TO kdo_verification_writer;

DROP POLICY IF EXISTS kdo_verification_writer_own_binding
  ON public.kdo_verification_workspace_bindings;
CREATE POLICY kdo_verification_writer_own_binding
  ON public.kdo_verification_workspace_bindings
  FOR SELECT TO kdo_verification_writer
  USING (database_role_name = session_user::text);

DROP POLICY IF EXISTS kdo_verification_writer_outcome_scope
  ON public.kdo_verified_engine_outcomes;
CREATE POLICY kdo_verification_writer_outcome_scope
  ON public.kdo_verified_engine_outcomes
  FOR ALL TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verified_engine_outcomes.workspace_id
         AND binding.enabled IS TRUE
    )
  )
  WITH CHECK (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verified_engine_outcomes.workspace_id
         AND binding.enabled IS TRUE
    )
  );

-- Reverse: rollback is intentionally destructive and must be reviewed.
--   DROP TRIGGER IF EXISTS kdo_verified_engine_outcomes_append_only ON public.kdo_verified_engine_outcomes;
--   DROP FUNCTION IF EXISTS public.kdo_verified_engine_outcomes_forbid_mutation();
--   DROP TABLE IF EXISTS public.kdo_verified_engine_outcomes;
