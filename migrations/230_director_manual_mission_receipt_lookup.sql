-- Read-only service-role receipt lookup for autonomous manual Director publishing.
-- The handoff endpoint must verify the original authenticated intake record, not caller metadata.
BEGIN;

CREATE OR REPLACE FUNCTION public.get_director_manual_mission_request(
    p_workspace_id TEXT,
    p_request_id TEXT,
    p_brand_id TEXT,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT
)
RETURNS JSONB
LANGUAGE SQL
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
    SELECT jsonb_build_object(
        'request_id', r.request_id,
        'workspace_id', r.workspace_id,
        'brand_id', r.brand_id,
        'idempotency_key', r.idempotency_key,
        'request_fingerprint', r.request_fingerprint,
        'correlation_id', r.correlation_id,
        'trigger_source', r.trigger_source,
        'status', r.status,
        'payload', r.payload
    )
    FROM public.director_scheduled_mission_requests AS r
    WHERE r.workspace_id = p_workspace_id
      AND r.request_id = p_request_id
      AND r.brand_id = p_brand_id
      AND r.idempotency_key = p_idempotency_key
      AND r.request_fingerprint = p_request_fingerprint
      AND r.trigger_source = 'manual'
    LIMIT 1;
$function$;

REVOKE ALL ON FUNCTION public.get_director_manual_mission_request(TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_director_manual_mission_request(TEXT, TEXT, TEXT, TEXT, TEXT)
    TO service_role;

COMMENT ON FUNCTION public.get_director_manual_mission_request(TEXT, TEXT, TEXT, TEXT, TEXT) IS
    'Returns an exact, read-only, workspace/brand/idempotency/fingerprint-bound manual Director intake receipt to the trusted service role.';

COMMIT;
