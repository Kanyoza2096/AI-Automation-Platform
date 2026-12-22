-- Migration 241: workspace-scope the id-only OODA SECURITY DEFINER getters.
--
-- Migration 240 exposed two SECURITY DEFINER helpers to service_role that were
-- keyed only by object id:
--   get_director_ooda_learning_signal(TEXT)   -- any workspace's signal by id
--   get_director_ooda_policy_proposal(TEXT)   -- any workspace's proposal by id
-- Because the tables are REVOKEd from service_role and only these definer RPCs
-- can read them, a caller holding EXECUTE could read a foreign workspace's
-- payload by supplying its id. This migration replaces both helpers with
-- workspace-scoped variants and drops the id-only overloads.
--
-- No rows are read, written or deleted; this is a function-definition change
-- only. The workspace filter is defence-in-depth: the application must still
-- pass a trusted workspace id.
--
-- Rollback (re-create the 1-arg variants from migration 240):
--   DROP FUNCTION IF EXISTS public.get_director_ooda_learning_signal(TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.get_director_ooda_policy_proposal(TEXT,TEXT);
--   -- then re-apply the two CREATE FUNCTION blocks from 240.

BEGIN;

DROP FUNCTION IF EXISTS public.get_director_ooda_learning_signal(TEXT);
DROP FUNCTION IF EXISTS public.get_director_ooda_policy_proposal(TEXT);

CREATE OR REPLACE FUNCTION public.get_director_ooda_learning_signal(
    p_workspace_id TEXT,
    p_signal_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_payload JSONB;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_signal_id IS NULL OR length(p_signal_id) NOT BETWEEN 1 AND 160 THEN
        RAISE EXCEPTION 'director_ooda_signal_lookup_invalid';
    END IF;
    SELECT payload INTO v_payload
      FROM public.director_ooda_learning_signals
     WHERE signal_id = p_signal_id
       AND workspace_id = p_workspace_id;
    RETURN v_payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.get_director_ooda_policy_proposal(
    p_workspace_id TEXT,
    p_proposal_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_payload JSONB;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_proposal_id IS NULL OR length(p_proposal_id) NOT BETWEEN 1 AND 160 THEN
        RAISE EXCEPTION 'director_ooda_proposal_lookup_invalid';
    END IF;
    SELECT payload INTO v_payload
      FROM public.director_ooda_policy_proposals
     WHERE proposal_id = p_proposal_id
       AND workspace_id = p_workspace_id;
    RETURN v_payload;
END;
$function$;

REVOKE ALL ON FUNCTION public.get_director_ooda_learning_signal(TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_director_ooda_policy_proposal(TEXT, TEXT) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.get_director_ooda_learning_signal(TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_director_ooda_policy_proposal(TEXT, TEXT) TO service_role;

COMMIT;
