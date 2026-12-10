-- Durable workspace admission policy with append-only revision history.
-- Policy configuration never grants runtime or external-action authority.

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_workspace_admission_policies (
    workspace_id TEXT PRIMARY KEY,
    policy JSONB NOT NULL CHECK (jsonb_typeof(policy) = 'object'),
    revision BIGINT NOT NULL DEFAULT 1 CHECK (revision > 0),
    updated_by TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT director_workspace_admission_policy_schema_check
      CHECK (policy->>'schema_version' = 'kdo.director.mission-admission-policy.v1')
);

CREATE TABLE IF NOT EXISTS public.director_workspace_admission_policy_audit (
    audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    revision BIGINT NOT NULL,
    policy JSONB NOT NULL CHECK (jsonb_typeof(policy) = 'object'),
    actor_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (workspace_id, revision)
);

CREATE INDEX IF NOT EXISTS idx_director_workspace_admission_policy_audit
 ON public.director_workspace_admission_policy_audit(workspace_id, revision DESC);

ALTER TABLE public.director_workspace_admission_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_workspace_admission_policy_audit ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.director_workspace_admission_policies FROM PUBLIC, anon, authenticated;
REVOKE ALL ON public.director_workspace_admission_policy_audit FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.director_workspace_admission_policies TO service_role;
GRANT SELECT ON public.director_workspace_admission_policy_audit TO service_role;

CREATE OR REPLACE FUNCTION public.reject_director_workspace_admission_policy_audit_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $function$
BEGIN
  RAISE EXCEPTION 'director_workspace_admission_policy_audit_append_only';
END;
$function$;

DROP TRIGGER IF EXISTS director_workspace_admission_policy_audit_append_only_guard
 ON public.director_workspace_admission_policy_audit;
CREATE TRIGGER director_workspace_admission_policy_audit_append_only_guard
 BEFORE UPDATE OR DELETE ON public.director_workspace_admission_policy_audit
 FOR EACH ROW EXECUTE FUNCTION public.reject_director_workspace_admission_policy_audit_mutation();

CREATE OR REPLACE FUNCTION public.get_director_workspace_admission_policy(p_workspace_id TEXT)
RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE v_row public.director_workspace_admission_policies%ROWTYPE;
BEGIN
  IF p_workspace_id IS NULL OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
     OR lower(btrim(p_workspace_id)) IN ('default','unbound','platform') THEN
    RETURN jsonb_build_object('found', false, 'error', 'workspace_id_invalid');
  END IF;
  SELECT * INTO v_row FROM public.director_workspace_admission_policies
   WHERE workspace_id = p_workspace_id;
  IF NOT FOUND THEN RETURN jsonb_build_object('found', false); END IF;
  RETURN jsonb_build_object('found', true, 'workspace_id', v_row.workspace_id,
    'policy', v_row.policy, 'revision', v_row.revision,
    'updated_by', v_row.updated_by, 'updated_at', v_row.updated_at);
END;
$function$;

CREATE OR REPLACE FUNCTION public.save_director_workspace_admission_policy(
 p_workspace_id TEXT, p_policy JSONB, p_actor_id TEXT, p_reason TEXT, p_expected_revision BIGINT
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE v_current BIGINT; v_next BIGINT;
BEGIN
 IF p_workspace_id IS NULL OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
    OR lower(btrim(p_workspace_id)) IN ('default','unbound','platform')
    OR jsonb_typeof(p_policy) IS DISTINCT FROM 'object'
    OR p_policy->>'schema_version' IS DISTINCT FROM 'kdo.director.mission-admission-policy.v1'
    OR p_actor_id IS NULL OR length(btrim(p_actor_id)) NOT BETWEEN 1 AND 128
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 500
    OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
   RETURN jsonb_build_object('saved', false, 'error', 'policy_input_invalid');
 END IF;

 SELECT revision INTO v_current FROM public.director_workspace_admission_policies
  WHERE workspace_id = p_workspace_id FOR UPDATE;
 IF NOT FOUND THEN
   v_current := 0;
 END IF;
 IF v_current <> p_expected_revision THEN
   RETURN jsonb_build_object('saved', false, 'error', 'policy_revision_conflict',
     'current_revision', v_current);
 END IF;
 v_next := v_current + 1;

 INSERT INTO public.director_workspace_admission_policies
   (workspace_id, policy, revision, updated_by, updated_at)
 VALUES (p_workspace_id, p_policy, v_next, p_actor_id, clock_timestamp())
 ON CONFLICT (workspace_id) DO UPDATE SET
   policy = EXCLUDED.policy, revision = EXCLUDED.revision,
   updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at;

 INSERT INTO public.director_workspace_admission_policy_audit
   (workspace_id, revision, policy, actor_id, reason)
 VALUES (p_workspace_id, v_next, p_policy, p_actor_id, btrim(p_reason));

 RETURN jsonb_build_object('saved', true, 'workspace_id', p_workspace_id,
   'revision', v_next, 'updated_by', p_actor_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.get_director_workspace_admission_policy(TEXT)
 FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.save_director_workspace_admission_policy(TEXT, JSONB, TEXT, TEXT, BIGINT)
 FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_director_workspace_admission_policy(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.save_director_workspace_admission_policy(TEXT, JSONB, TEXT, TEXT, BIGINT) TO service_role;

COMMENT ON TABLE public.director_workspace_admission_policies IS
 'Workspace-owned admission policy. A policy decision does not grant runtime or external-action authority.';
COMMENT ON TABLE public.director_workspace_admission_policy_audit IS
 'Append-only revision history for workspace admission policy changes.';

COMMIT;
