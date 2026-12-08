-- WP outcome/OODA evidence contract.
-- Distinguish provider execution receipts from verified business outcomes.
-- Historical records are deliberately classified as legacy and unverified.
ALTER TABLE public.decision_outcomes
  ADD COLUMN IF NOT EXISTS verified BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS outcome_kind TEXT NOT NULL DEFAULT 'legacy',
  ADD COLUMN IF NOT EXISTS evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN IF NOT EXISTS provenance JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_outcome_kind_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_outcome_kind_check
      CHECK (outcome_kind IN ('legacy', 'decision_outcome', 'execution_receipt', 'business_outcome'));
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_evidence_refs_array_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_evidence_refs_array_check
      CHECK (jsonb_typeof(evidence_refs) = 'array');
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_provenance_object_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_provenance_object_check
      CHECK (jsonb_typeof(provenance) = 'object');
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_verified_evidence_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_verified_evidence_check
      CHECK (NOT verified OR jsonb_array_length(evidence_refs) > 0);
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_execution_receipt_scope_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_execution_receipt_scope_check
      CHECK (
        outcome_kind <> 'execution_receipt'
        OR (verified AND outcome = 'success' AND score IS NULL)
      );
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conrelid = 'public.decision_outcomes'::regclass
       AND conname = 'decision_outcomes_business_verifier_check'
  ) THEN
    ALTER TABLE public.decision_outcomes
      ADD CONSTRAINT decision_outcomes_business_verifier_check
      CHECK (
        outcome_kind <> 'business_outcome'
        OR (
          verified
          AND workspace_id IS NOT NULL
          AND workspace_id <> ''
          AND workspace_id <> 'platform'
          AND jsonb_array_length(evidence_refs) > 0
          AND provenance ->> 'verified_by' = 'server_business_outcome_verifier'
        )
      );
  END IF;
END
$$;

CREATE INDEX IF NOT EXISTS idx_decision_outcomes_verified_kind_workspace
  ON public.decision_outcomes(workspace_id, outcome_kind, created_at DESC)
  WHERE verified IS TRUE;

-- Keep client/browser roles read-only. Backend service_role remains the only
-- writer through the trusted server path; the migration does not grant client
-- INSERT, UPDATE, or DELETE access.
ALTER TABLE public.decision_outcomes ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS decision_outcomes_workspace_insert ON public.decision_outcomes;
DROP POLICY IF EXISTS decision_outcomes_workspace_update ON public.decision_outcomes;
DROP POLICY IF EXISTS decision_outcomes_workspace_delete ON public.decision_outcomes;

COMMENT ON COLUMN public.decision_outcomes.outcome_kind IS
  'Evidence class: execution_receipt is provider execution only, never business objective success.';
COMMENT ON COLUMN public.decision_outcomes.verified IS
  'True only when the server verifier has checked the referenced authoritative evidence.';
