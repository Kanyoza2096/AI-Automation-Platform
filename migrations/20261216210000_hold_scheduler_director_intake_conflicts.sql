-- Durable quarantine for deterministic Scheduler-to-Director intake conflicts.
-- A conflict is held for operator reconciliation, never silently rewritten or replayed.

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_scheduled_mission_intake_holds (
    hold_id BIGSERIAL PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    reason_code TEXT NOT NULL CHECK (reason_code IN (
        'idempotency_fingerprint_conflict',
        'automation_job_scope_or_state_mismatch',
        'brand_workspace_mismatch',
        'request_identity_conflict',
        'request_identity_invalid',
        'request_schema_invalid'
    )),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    status TEXT NOT NULL DEFAULT 'held_for_reconciliation'
        CHECK (status = 'held_for_reconciliation'),
    occurrence_count INTEGER NOT NULL DEFAULT 1 CHECK (occurrence_count > 0),
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT director_scheduled_mission_intake_holds_identity_key
        UNIQUE (workspace_id, request_id, request_fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_intake_holds_status
    ON public.director_scheduled_mission_intake_holds(workspace_id, status, last_seen_at DESC);

ALTER TABLE public.director_scheduled_mission_intake_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_scheduled_mission_intake_holds FORCE ROW LEVEL SECURITY;
CREATE POLICY director_scheduled_mission_intake_holds_service_role
    ON public.director_scheduled_mission_intake_holds
    FOR ALL TO service_role USING (true) WITH CHECK (true);
REVOKE ALL ON TABLE public.director_scheduled_mission_intake_holds
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.director_scheduled_mission_intake_holds
    TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.director_scheduled_mission_intake_holds_hold_id_seq
    TO service_role;

CREATE OR REPLACE FUNCTION public.record_director_scheduled_mission_intake_hold(
    p_request JSONB,
    p_reason_code TEXT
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
    v_idempotency_key TEXT;
    v_fingerprint TEXT;
    v_hold_id BIGINT;
BEGIN
    IF jsonb_typeof(p_request) IS DISTINCT FROM 'object' THEN
        RETURN jsonb_build_object('held', false, 'error', 'request_payload_invalid');
    END IF;

    v_workspace := NULLIF(btrim(p_request->>'workspace_id'), '');
    v_brand := NULLIF(btrim(p_request->>'brand_id'), '');
    v_request_id := NULLIF(btrim(p_request->>'request_id'), '');
    v_idempotency_key := NULLIF(btrim(p_request->>'idempotency_key'), '');
    v_fingerprint := NULLIF(btrim(p_request->>'request_fingerprint'), '');

    IF v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL OR v_request_id IS NULL OR v_idempotency_key IS NULL
       OR v_fingerprint IS NULL OR v_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_reason_code NOT IN (
           'idempotency_fingerprint_conflict',
           'automation_job_scope_or_state_mismatch',
           'brand_workspace_mismatch',
           'request_identity_conflict',
           'request_identity_invalid',
           'request_schema_invalid'
       ) THEN
        RETURN jsonb_build_object('held', false, 'error', 'hold_identity_invalid');
    END IF;

    INSERT INTO public.director_scheduled_mission_intake_holds (
        workspace_id, brand_id, request_id, idempotency_key,
        request_fingerprint, reason_code, payload
    ) VALUES (
        v_workspace, v_brand, v_request_id, v_idempotency_key,
        v_fingerprint, p_reason_code, p_request
    )
    ON CONFLICT (workspace_id, request_id, request_fingerprint)
    DO UPDATE SET
        reason_code = EXCLUDED.reason_code,
        payload = EXCLUDED.payload,
        occurrence_count = public.director_scheduled_mission_intake_holds.occurrence_count + 1,
        last_seen_at = now()
    RETURNING hold_id INTO v_hold_id;

    RETURN jsonb_build_object(
        'held', true,
        'status', 'held_for_reconciliation',
        'hold_id', v_hold_id,
        'request_id', v_request_id,
        'reason_code', p_reason_code
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_scheduled_mission_intake_hold(JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_director_scheduled_mission_intake_hold(JSONB, TEXT)
    TO service_role;

COMMENT ON TABLE public.director_scheduled_mission_intake_holds IS
'Durable quarantine for deterministic Scheduler-to-Director identity or scope conflicts. Held rows require reconciliation and are never auto-replayed.';

COMMIT;
