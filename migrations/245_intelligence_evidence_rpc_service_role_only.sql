-- Supabase grants EXECUTE on newly-created public functions to anon and
-- authenticated by default. The evidence snapshot RPC is SECURITY DEFINER and
-- must remain callable only by the trusted backend service role.
REVOKE ALL ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) FROM anon;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) FROM authenticated;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT EXECUTE ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) TO service_role;
    END IF;
END;
$$;
