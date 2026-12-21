-- Durable, append-only projection of independently verified task outcomes.
--
-- This is a *derived* ledger that lives beside kdo_verification_records inside
-- the isolated Verification Engine database. Each row is bound to exactly one
-- signed verification record by a foreign key and is written only by the
-- dedicated kdo_verification_writer login under forced workspace RLS.
--
-- Hard invariants:
--   * Director / service_role receive NO privilege on this table and never gain
--     access to the isolated verification ledger;
--   * a row can only exist for a persisted signed record (FK);
--   * engine_id must equal the signed producer_id (attribution is canonical,
--     never inferred from agent bindings);
--   * the verifier must differ from the producer (independent verification);
--   * only deterministic PASS/FAIL verdicts are projected;
--   * rows are immutable (UPDATE/DELETE are rejected by a trigger);
--   * per-workspace row caps and read-time retention are enforced by the store
--     and provider (application layer); this migration enforces scope/immutability.
--
-- This migration is provided for review only. It is NOT applied by this change.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kdo_verification_writer') THEN
    RAISE EXCEPTION 'kdo_verification_writer must be provisioned by the verification ledger migration';
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS public.kdo_verified_outcomes (
    verification_id TEXT PRIMARY KEY
      REFERENCES public.kdo_verification_records (verification_id),
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(btrim(mission_id)) BETWEEN 1 AND 160),
    task_id TEXT NOT NULL CHECK (length(btrim(task_id)) BETWEEN 1 AND 160),
    engine_id TEXT NOT NULL CHECK (length(btrim(engine_id)) BETWEEN 1 AND 100),
    capability TEXT NOT NULL CHECK (capability ~ '^[a-z][a-z0-9_.:-]{0,127}$'),
    producer_id TEXT NOT NULL CHECK (length(btrim(producer_id)) BETWEEN 1 AND 100),
    verifier_id TEXT NOT NULL CHECK (length(btrim(verifier_id)) BETWEEN 1 AND 128),
    result TEXT NOT NULL CHECK (result IN ('PASS', 'FAIL')),
    record_hash TEXT NOT NULL CHECK (record_hash ~ '^[0-9a-f]{64}$'),
    verified_at TIMESTAMPTZ NOT NULL,
    outcome_hash TEXT NOT NULL CHECK (outcome_hash ~ '^[0-9a-f]{64}$'),
    outcome_json JSONB NOT NULL CHECK (jsonb_typeof(outcome_json) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT kdo_verified_outcomes_engine_is_producer
      CHECK (engine_id = producer_id),
    CONSTRAINT kdo_verified_outcomes_independent_verifier
      CHECK (verifier_id <> producer_id),
    CONSTRAINT kdo_verified_outcomes_signed_row CHECK (
      outcome_json->>'signature' LIKE 'ed25519:%'
      AND outcome_json->>'signer_key_id' = verifier_id
    ),
    CONSTRAINT kdo_verified_outcomes_scope_identity CHECK (
      outcome_json->>'verification_id' = verification_id
      AND outcome_json->>'workspace_id' = workspace_id
      AND outcome_json->>'mission_id' = mission_id
      AND outcome_json->>'task_id' = task_id
      AND outcome_json->>'engine_id' = engine_id
      AND outcome_json->>'capability' = capability
      AND outcome_json->>'producer_id' = producer_id
      AND outcome_json->>'verifier_id' = verifier_id
      AND outcome_json->>'result' = result
      AND outcome_json->>'record_hash' = record_hash
    )
);

CREATE INDEX IF NOT EXISTS kdo_verified_outcomes_engine_timeline
  ON public.kdo_verified_outcomes
     (workspace_id, engine_id, capability, verified_at DESC);

ALTER TABLE public.kdo_verified_outcomes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.kdo_verified_outcomes FORCE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.kdo_verified_outcomes
  FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON TABLE public.kdo_verified_outcomes
  TO kdo_verification_writer;

DROP POLICY IF EXISTS kdo_verification_writer_workspace_scope
  ON public.kdo_verified_outcomes;
CREATE POLICY kdo_verification_writer_workspace_scope
  ON public.kdo_verified_outcomes
  FOR ALL TO kdo_verification_writer
  USING (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verified_outcomes.workspace_id
         AND binding.enabled IS TRUE
    )
  )
  WITH CHECK (
    workspace_id = current_setting('app.workspace_id', true)
    AND EXISTS (
      SELECT 1
        FROM public.kdo_verification_workspace_bindings AS binding
       WHERE binding.database_role_name = session_user::text
         AND binding.workspace_id = kdo_verified_outcomes.workspace_id
         AND binding.enabled IS TRUE
    )
  );

CREATE OR REPLACE FUNCTION public.reject_kdo_verified_outcome_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION 'kdo_verified_outcomes_are_append_only';
END;
$$;

DROP TRIGGER IF EXISTS kdo_verified_outcomes_append_only
  ON public.kdo_verified_outcomes;
CREATE TRIGGER kdo_verified_outcomes_append_only
  BEFORE UPDATE OR DELETE ON public.kdo_verified_outcomes
  FOR EACH ROW EXECUTE FUNCTION public.reject_kdo_verified_outcome_mutation();

REVOKE ALL ON FUNCTION public.reject_kdo_verified_outcome_mutation()
  FROM PUBLIC, anon, authenticated, service_role;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role')
     AND has_table_privilege('service_role', 'public.kdo_verified_outcomes', 'SELECT') THEN
    RAISE EXCEPTION 'service_role must not read the isolated verified-outcome projection';
  END IF;
END
$$;

COMMENT ON TABLE public.kdo_verified_outcomes IS
  'Append-only, workspace-RLS projection of independently verified PASS/FAIL outcomes bound to a signed verification record. Conveys no execution or publish authority.';
COMMENT ON COLUMN public.kdo_verified_outcomes.engine_id IS
  'Canonical producer engine; constrained to equal producer_id. Never inferred from agent bindings.';
