-- Make scheduled Director inbox replay independent of mutable source-job state.
-- Existing request identity/fingerprint is authoritative once durably recorded.
-- New requests still require a live, correctly scoped, eligible automation job.

BEGIN;

CREATE OR REPLACE FUNCTION public.record_director_scheduled_mission_request(
    p_request JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_workspace TEXT;
    v_brand TEXT;
    v_request_id TEXT;
    v_automation_job_id TEXT;
    v_job_id TEXT;
    v_automation_key TEXT;
    v_idempotency_key TEXT;
    v_fingerprint TEXT;
    v_correlation TEXT;
    v_existing public.director_scheduled_mission_requests%ROWTYPE;
    v_inserted public.director_scheduled_mission_requests%ROWTYPE;
BEGIN
    IF jsonb_typeof(p_request) IS DISTINCT FROM 'object'
       OR p_request->>'schema_version' IS DISTINCT FROM
            'kdo.director.scheduled-content-mission-request.v1' THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_schema_invalid');
    END IF;

    v_workspace := NULLIF(btrim(p_request->>'workspace_id'), '');
    v_brand := NULLIF(btrim(p_request->>'brand_id'), '');
    v_request_id := NULLIF(btrim(p_request->>'request_id'), '');
    v_automation_job_id := NULLIF(btrim(p_request->>'automation_job_id'), '');
    v_job_id := NULLIF(btrim(p_request->>'job_id'), '');
    v_automation_key := NULLIF(btrim(p_request->>'automation_job_idempotency_key'), '');
    v_idempotency_key := NULLIF(btrim(p_request->>'idempotency_key'), '');
    v_fingerprint := NULLIF(btrim(p_request->>'request_fingerprint'), '');
    v_correlation := NULLIF(btrim(p_request->>'correlation_id'), '');

    IF v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL OR v_request_id IS NULL
       OR v_automation_job_id IS NULL OR v_job_id IS NULL
       OR v_automation_key IS NULL OR v_idempotency_key IS NULL
       OR v_correlation IS NULL OR v_fingerprint IS NULL
       OR v_fingerprint !~ '^[0-9a-f]{64}$'
       OR length(v_idempotency_key) > 190
       OR v_idempotency_key <> 'scheduled-content:' || v_automation_key THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_invalid');
    END IF;

    -- Resolve both uniqueness dimensions before consulting mutable source rows.
    -- request_id is globally unique; the idempotency key is workspace-scoped.
    SELECT * INTO v_existing
    FROM public.director_scheduled_mission_requests
    WHERE request_id = v_request_id
    FOR UPDATE;

    IF NOT FOUND THEN
        SELECT * INTO v_existing
        FROM public.director_scheduled_mission_requests
        WHERE workspace_id = v_workspace
          AND idempotency_key = v_idempotency_key
        FOR UPDATE;
    END IF;

    IF FOUND THEN
        IF v_existing.request_id <> v_request_id
           OR v_existing.workspace_id <> v_workspace
           OR v_existing.brand_id <> v_brand
           OR v_existing.automation_job_id <> v_automation_job_id
           OR v_existing.job_id <> v_job_id
           OR v_existing.automation_job_idempotency_key <> v_automation_key
           OR v_existing.idempotency_key <> v_idempotency_key
           OR v_existing.request_fingerprint <> v_fingerprint
           OR v_existing.correlation_id <> v_correlation THEN
            RETURN jsonb_build_object(
                'received', false, 'error', 'idempotency_fingerprint_conflict'
            );
        END IF;

        RETURN jsonb_build_object(
            'received', true, 'replayed', true,
            'request_id', v_existing.request_id, 'status', v_existing.status
        );
    END IF;

    -- Mutable eligibility checks apply only to first-time insertion.
    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
        WHERE b.id::text = v_brand AND b.workspace_id::text = v_workspace
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'brand_workspace_mismatch');
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.automation_jobs j
        WHERE j.id::text = v_automation_job_id
          AND j.workspace_id::text = v_workspace
          AND j.brand_id::text = v_brand
          AND j.job_id::text = v_job_id
          AND j.idempotency_key::text = v_automation_key
          AND upper(j.status::text) NOT IN ('PUBLISHED', 'FAILED', 'CANCELLED')
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'automation_job_scope_or_state_mismatch');
    END IF;

    INSERT INTO public.director_scheduled_mission_requests (
        request_id, workspace_id, brand_id, automation_job_id, job_id,
        automation_job_idempotency_key, idempotency_key,
        request_fingerprint, correlation_id, payload, status
    ) VALUES (
        v_request_id, v_workspace, v_brand, v_automation_job_id, v_job_id,
        v_automation_key, v_idempotency_key,
        v_fingerprint, v_correlation, p_request, 'received'
    )
    ON CONFLICT DO NOTHING
    RETURNING * INTO v_inserted;

    IF FOUND THEN
        RETURN jsonb_build_object(
            'received', true, 'replayed', false,
            'request_id', v_inserted.request_id, 'status', v_inserted.status
        );
    END IF;

    -- A concurrent transaction may have inserted either uniqueness key after
    -- our initial lookup. Re-read both dimensions and validate the full identity.
    SELECT * INTO v_existing
    FROM public.director_scheduled_mission_requests
    WHERE request_id = v_request_id
    FOR UPDATE;

    IF NOT FOUND THEN
        SELECT * INTO v_existing
        FROM public.director_scheduled_mission_requests
        WHERE workspace_id = v_workspace
          AND idempotency_key = v_idempotency_key
        FOR UPDATE;
    END IF;

    IF NOT FOUND
       OR v_existing.request_id <> v_request_id
       OR v_existing.workspace_id <> v_workspace
       OR v_existing.brand_id <> v_brand
       OR v_existing.automation_job_id <> v_automation_job_id
       OR v_existing.job_id <> v_job_id
       OR v_existing.automation_job_idempotency_key <> v_automation_key
       OR v_existing.idempotency_key <> v_idempotency_key
       OR v_existing.request_fingerprint <> v_fingerprint
       OR v_existing.correlation_id <> v_correlation THEN
        RETURN jsonb_build_object('received', false, 'error', 'idempotency_fingerprint_conflict');
    END IF;

    RETURN jsonb_build_object(
        'received', true, 'replayed', true,
        'request_id', v_existing.request_id, 'status', v_existing.status
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_scheduled_mission_request(JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_director_scheduled_mission_request(JSONB)
    TO service_role;

COMMENT ON FUNCTION public.record_director_scheduled_mission_request(JSONB) IS
    'Tenant-scoped scheduled Director inbox. Exact durable replays validate immutable identity and fingerprint before mutable source-job eligibility checks; new inserts remain source-job scoped.';

COMMIT;
