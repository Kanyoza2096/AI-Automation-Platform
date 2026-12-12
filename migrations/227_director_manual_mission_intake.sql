-- Extend the existing Director inbox with a separately validated manual source.
-- Manual intake is not an automation job and cannot enter the legacy publishing queue.
BEGIN;

ALTER TABLE public.director_scheduled_mission_requests
    ALTER COLUMN automation_job_id DROP NOT NULL,
    ALTER COLUMN job_id DROP NOT NULL,
    ALTER COLUMN automation_job_idempotency_key DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS trigger_source TEXT NOT NULL DEFAULT 'scheduled';

ALTER TABLE public.director_scheduled_mission_requests
    DROP CONSTRAINT IF EXISTS director_mission_request_source_check;
ALTER TABLE public.director_scheduled_mission_requests
    ADD CONSTRAINT director_mission_request_source_check
    CHECK (trigger_source IN ('scheduled', 'manual'));

CREATE INDEX IF NOT EXISTS idx_director_mission_requests_source
    ON public.director_scheduled_mission_requests(workspace_id, trigger_source, created_at DESC);

CREATE OR REPLACE FUNCTION public.record_director_manual_mission_request(p_request JSONB)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_workspace TEXT;
    v_brand TEXT;
    v_request_id TEXT;
    v_idempotency_key TEXT;
    v_correlation TEXT;
    v_fingerprint TEXT;
    v_existing public.director_scheduled_mission_requests%ROWTYPE;
    v_inserted public.director_scheduled_mission_requests%ROWTYPE;
BEGIN
    IF jsonb_typeof(p_request) IS DISTINCT FROM 'object'
       OR p_request->>'schema_version' IS DISTINCT FROM
            'kdo.director.scheduled-content-mission-request.v1'
       OR p_request->>'trigger_source' IS DISTINCT FROM 'manual'
       OR p_request ? 'automation_job_id'
       OR p_request ? 'job_id'
       OR p_request ? 'automation_job_idempotency_key'
       OR p_request ? 'scheduled_slot' THEN
        RETURN jsonb_build_object('received', false, 'error', 'manual_request_schema_invalid');
    END IF;

    v_workspace := NULLIF(btrim(p_request->>'workspace_id'), '');
    v_brand := NULLIF(btrim(p_request->>'brand_id'), '');
    v_request_id := NULLIF(btrim(p_request->>'request_id'), '');
    v_idempotency_key := NULLIF(btrim(p_request->>'idempotency_key'), '');
    v_correlation := NULLIF(btrim(p_request->>'correlation_id'), '');
    v_fingerprint := NULLIF(btrim(p_request->>'request_fingerprint'), '');

    IF v_workspace IS NULL OR length(v_workspace) > 128
       OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL OR length(v_brand) > 128
       OR v_request_id IS NULL OR length(v_request_id) > 128
       OR v_idempotency_key IS DISTINCT FROM 'manual-content:' || v_request_id
       OR v_correlation IS NULL OR length(v_correlation) > 128
       OR v_fingerprint IS NULL OR v_fingerprint !~ '^[0-9a-f]{64}$'
       OR NULLIF(btrim(p_request->>'platform'), '') IS NULL
       OR length(p_request->>'platform') > 40
       OR NULLIF(btrim(p_request->>'objective'), '') IS NULL
       OR length(p_request->>'objective') > 4000
       OR NULLIF(btrim(p_request->>'expected_outcome'), '') IS NULL
       OR length(p_request->>'expected_outcome') > 4000
       OR p_request->'governance' IS DISTINCT FROM
          '{"advisory_only":true,"mission_admission_required":true,"external_actions_authorized":false,"publishing_must_use_existing_action_kernel":true}'::jsonb THEN
        RETURN jsonb_build_object('received', false, 'error', 'manual_request_identity_invalid');
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
        WHERE b.id::text = v_brand AND b.workspace_id::text = v_workspace
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'brand_workspace_mismatch');
    END IF;

    INSERT INTO public.director_scheduled_mission_requests (
        request_id, workspace_id, brand_id, automation_job_id, job_id,
        automation_job_idempotency_key, idempotency_key, request_fingerprint,
        correlation_id, payload, status, trigger_source
    ) VALUES (
        v_request_id, v_workspace, v_brand, NULL, NULL, NULL,
        v_idempotency_key, v_fingerprint, v_correlation, p_request,
        'received', 'manual'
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

    IF NOT FOUND OR v_existing.request_id <> v_request_id
       OR v_existing.request_fingerprint <> v_fingerprint
       OR v_existing.brand_id <> v_brand
       OR v_existing.trigger_source <> 'manual' THEN
        RETURN jsonb_build_object('received', false, 'error', 'manual_request_idempotency_conflict');
    END IF;

    RETURN jsonb_build_object(
        'received', true, 'replayed', true,
        'request_id', v_existing.request_id, 'status', v_existing.status
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_manual_mission_request(JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_director_manual_mission_request(JSONB)
    TO service_role;

COMMENT ON FUNCTION public.record_director_manual_mission_request(JSONB) IS
    'Durably records an operator-requested Director proposal without creating an automation job or granting execution authority.';

COMMIT;
