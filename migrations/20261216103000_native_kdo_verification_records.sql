-- Native KDO Verification Engine: append-only signed verification ledger.
-- Provision a dedicated LOGIN role out-of-band and store its DSN only as
-- KDO_VERIFICATION_DATABASE_URL. Grant that login membership in
-- kdo_verification_writer only. Never grant it to service_role or Director.
-- app.workspace_id is a transaction-local scope guard, not independent
-- authentication against a compromised process holding this shared DSN.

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

ALTER TABLE public.kdo_verification_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verification_records FORCE ROW LEVEL SECURITY;

REVOKE ALL ON SCHEMA public FROM kdo_verification_writer;
GRANT USAGE ON SCHEMA public TO kdo_verification_writer;
REVOKE ALL ON TABLE public.kdo_verification_records FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON TABLE public.kdo_verification_records TO kdo_verification_writer;

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope ON public.kdo_verification_records;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.kdo_verification_records
  FOR ALL TO kdo_verification_writer
  USING (workspace_id = current_setting('app.workspace_id', true))
  WITH CHECK (workspace_id = current_setting('app.workspace_id', true));

CREATE OR REPLACE FUNCTION public.reject_kdo_verification_record_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'kdo_verification_records_are_append_only';
END;
$$;

DROP TRIGGER IF EXISTS kdo_verification_records_append_only ON public.kdo_verification_records;
CREATE TRIGGER kdo_verification_records_append_only
  BEFORE UPDATE OR DELETE ON public.kdo_verification_records
  FOR EACH ROW EXECUTE FUNCTION public.reject_kdo_verification_record_mutation();

REVOKE ALL ON FUNCTION public.reject_kdo_verification_record_mutation() FROM PUBLIC, anon, authenticated, service_role;
COMMENT ON TABLE public.kdo_verification_records IS
  'Append-only signed independent verification ledger. No execution or publishing authority is conveyed by a record.';
COMMENT ON ROLE kdo_verification_writer IS
  'Least-privilege append/read role for the isolated KDO Verification Engine; never grant to Director or service_role.';
