-- Durable tenant-scoped intake for scheduled Director mission requests.
-- This stores a request only: it does not create/admit a mission or grant execution authority.

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_scheduled_mission_requests (
    request_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    automation_job_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    automation_job_idempotency_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    correlation_id TEXT NOT NULL,
    payload JSONB NOT NULL
        CHECK (jsonb_typeof(payload) = 'object'),
    status TEXT NOT NULL DEFAULT 'received'
        CHECK (status IN ('received', 'admitted', 'blocked', 'failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT director_scheduled_mission_requests_scope_key
        UNIQUE (workspace_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_requests_workspace_status
    ON public.director_scheduled_mission_requests(workspace_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_requests_job
    ON public.director_scheduled_mission_requests(workspace_id, automation_job_id);

ALTER TABLE public.director_scheduled_mission_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_scheduled_mission_requests
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE
    ON TABLE public.director_scheduled_mission_requests TO service_role;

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

    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
        WHERE b.id::text = v_brand AND b.workspace_id::text = v_workspace
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'brand_workspace_mismatch');
    END IF;

    -- Bind the request to the canonical automation job row; do not trust
    -- Scheduler-supplied job/workspace identifiers independently.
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

    SELECT * INTO v_existing
    FROM public.director_scheduled_mission_requests
    WHERE workspace_id = v_workspace AND idempotency_key = v_idempotency_key
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_conflict');
    END IF;

    IF v_existing.request_id <> v_request_id
       OR v_existing.request_fingerprint <> v_fingerprint
       OR v_existing.brand_id <> v_brand
       OR v_existing.automation_job_id <> v_automation_job_id THEN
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

COMMENT ON TABLE public.director_scheduled_mission_requests IS
    'Tenant-scoped durable scheduler-to-Director request inbox. Received requests are not mission admission or execution authority.';

COMMIT;

       OR length(v_idempotency_key) > 190
       OR v_idempotency_key <> 'scheduled-content:' || v_automation_key THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_invalid');
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
        WHERE b.id::text = v_brand AND b.workspace_id::text = v_workspace
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'brand_workspace_mismatch');
    END IF;

    -- Bind the request to the canonical automation job row; do not trust
    -- Scheduler-supplied job/workspace identifiers independently.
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

    SELECT * INTO v_existing
    FROM public.director_scheduled_mission_requests
    WHERE workspace_id = v_workspace AND idempotency_key = v_idempotency_key
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_conflict');
    END IF;

    IF v_existing.request_id <> v_request_id
       OR v_existing.request_fingerprint <> v_fingerprint
       OR v_existing.brand_id <> v_brand
       OR v_existing.automation_job_id <> v_automation_job_id THEN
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

COMMENT ON TABLE public.director_scheduled_mission_requests IS
    'Tenant-scoped durable scheduler-to-Director request inbox. Received requests are not mission admission or execution authority.';

COMMIT;
