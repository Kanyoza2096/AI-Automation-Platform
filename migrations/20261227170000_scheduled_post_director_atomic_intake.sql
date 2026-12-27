-- C7.4: workspace/brand-bound scheduled_posts claim and atomic Director inbox handoff.
-- This migration adds primitives only. The scheduler remains held until its caller,
-- deterministic automation-job creation, publish handoff propagation, and finalizer
-- are wired and verified end-to-end.

ALTER TABLE public.scheduled_posts
    ADD COLUMN IF NOT EXISTS director_request_id TEXT,
    ADD COLUMN IF NOT EXISTS director_automation_job_id TEXT;

-- Expand the durable intake-hold constraint for the scheduled-post failure
-- classes introduced below. Keep the pre-existing reason codes intact.
ALTER TABLE public.director_scheduled_mission_intake_holds
    DROP CONSTRAINT IF EXISTS director_scheduled_mission_intake_holds_reason_code_check;
ALTER TABLE public.director_scheduled_mission_intake_holds
    ADD CONSTRAINT director_scheduled_mission_intake_holds_reason_code_check
    CHECK (reason_code IN (
        'idempotency_fingerprint_conflict',
        'automation_job_scope_or_state_mismatch',
        'brand_workspace_mismatch',
        'request_identity_conflict',
        'request_identity_invalid',
        'request_schema_invalid',
        'scheduled_post_source_or_lease_invalid',
        'scheduled_post_source_identity_invalid',
        'scheduled_post_source_timestamp_invalid',
        'scheduled_post_request_identity_invalid',
        'scheduled_post_source_row_missing',
        'scheduled_post_source_identity_conflict',
        'scheduled_post_replay_identity_conflict',
        'scheduled_post_automation_job_not_reusable'
    ));

CREATE UNIQUE INDEX IF NOT EXISTS uq_scheduled_posts_director_request
    ON public.scheduled_posts(director_request_id)
    WHERE director_request_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.claim_scheduled_post_for_director(
    p_id TEXT,
    p_worker TEXT,
    p_workspace_id TEXT,
    p_brand_id TEXT,
    p_lease_seconds INTEGER DEFAULT 300
) RETURNS SETOF public.scheduled_posts
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_worker TEXT := NULLIF(btrim(p_worker), '');
    v_workspace TEXT := NULLIF(btrim(p_workspace_id), '');
    v_brand TEXT := NULLIF(btrim(p_brand_id), '');
    v_token TEXT := encode(gen_random_bytes(16), 'hex');
BEGIN
    IF NULLIF(btrim(p_id), '') IS NULL
       OR v_worker IS NULL OR length(v_worker) > 128
       OR v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL THEN
        RETURN;
    END IF;

    RETURN QUERY
    UPDATE public.scheduled_posts AS s
       SET status = 'processing',
           started_at = COALESCE(s.started_at, now()),
           lease_token = v_token,
           lease_owner = v_worker,
           lease_expires_at = now() + make_interval(secs => GREATEST(30, LEAST(COALESCE(p_lease_seconds, 300), 900))),
           attempts = COALESCE(s.attempts, 0) + 1
      FROM public.brands AS b
     WHERE s.id = p_id
       AND s.workspace_id = v_workspace
       AND s.brand_id = v_brand
       AND s.status = 'queued'
       AND s.outbox_id IS NULL
       AND NULLIF(btrim(s.caption), '') IS NOT NULL
       AND s.scheduled_for IS NOT NULL
       AND s.scheduled_for <= now()
       AND b.id::text = s.brand_id
       AND b.workspace_id::text = s.workspace_id
       AND lower(COALESCE(b.status::text, '')) = 'active'
    RETURNING s.*;
END;
$function$;

CREATE OR REPLACE FUNCTION public.record_director_scheduled_post_mission_request(
    p_request JSONB,
    p_lease_token TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_source JSONB;
    v_source_id TEXT;
    v_workspace TEXT;
    v_brand TEXT;
    v_request_id TEXT;
    v_automation_job_id TEXT;
    v_caption TEXT;
    v_scheduled_for TIMESTAMPTZ;
    v_receipt JSONB;
    v_post public.scheduled_posts%ROWTYPE;
BEGIN
    IF jsonb_typeof(p_request) IS DISTINCT FROM 'object'
       OR jsonb_typeof(p_request->'source_record') IS DISTINCT FROM 'object'
       OR NULLIF(btrim(p_lease_token), '') IS NULL THEN
        RETURN jsonb_build_object('received', false, 'error', 'scheduled_post_source_or_lease_invalid');
    END IF;

    v_source := p_request->'source_record';
    IF v_source->>'type' IS DISTINCT FROM 'scheduled_post'
       OR NULLIF(btrim(v_source->>'id'), '') IS NULL
       OR jsonb_typeof(v_source->'caption') IS DISTINCT FROM 'string'
       OR NULLIF(btrim(v_source->>'caption'), '') IS NULL
       OR NULLIF(btrim(v_source->>'scheduled_for'), '') IS NULL THEN
        RETURN jsonb_build_object('received', false, 'error', 'scheduled_post_source_identity_invalid');
    END IF;

    BEGIN
        v_scheduled_for := (v_source->>'scheduled_for')::timestamptz;
    EXCEPTION WHEN OTHERS THEN
        RETURN jsonb_build_object('received', false, 'error', 'scheduled_post_source_timestamp_invalid');
    END;

    v_source_id := v_source->>'id';
    v_caption := v_source->>'caption';
    v_workspace := NULLIF(btrim(p_request->>'workspace_id'), '');
    v_brand := NULLIF(btrim(p_request->>'brand_id'), '');
    v_request_id := NULLIF(btrim(p_request->>'request_id'), '');
    v_automation_job_id := NULLIF(btrim(p_request->>'automation_job_id'), '');

    IF v_workspace IS NULL OR v_brand IS NULL OR v_request_id IS NULL
       OR v_automation_job_id IS NULL THEN
        RETURN jsonb_build_object('received', false, 'error', 'scheduled_post_request_identity_invalid');
    END IF;

    -- The existing archive-aware inbox function validates workspace/brand,
    -- automation-job identity, idempotency, and the durable Scheduler event.
    -- Its insert and the source-row transition below share this transaction.
    v_receipt := public.record_director_scheduled_mission_request(p_request);
    IF COALESCE((v_receipt->>'received')::boolean, false) IS NOT TRUE THEN
        RETURN v_receipt;
    END IF;

    SELECT * INTO v_post
      FROM public.scheduled_posts
     WHERE id = v_source_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'scheduled_post_source_row_missing';
    END IF;

    -- A redelivery after a committed handoff is acknowledged only when every
    -- durable identity field still matches the original inbox receipt.
    IF v_post.status = 'director_pending' THEN
        IF v_post.workspace_id <> v_workspace
           OR v_post.brand_id <> v_brand
           OR v_post.caption IS DISTINCT FROM v_caption
           OR v_post.scheduled_for IS DISTINCT FROM v_scheduled_for
           OR v_post.director_request_id IS DISTINCT FROM v_request_id
           OR v_post.director_automation_job_id IS DISTINCT FROM v_automation_job_id THEN
            RAISE EXCEPTION 'scheduled_post_replay_identity_conflict';
        END IF;
        RETURN v_receipt || jsonb_build_object('source_row_status', 'director_pending');
    END IF;

    IF v_post.status <> 'processing'
       OR v_post.lease_token IS DISTINCT FROM p_lease_token
       OR v_post.lease_expires_at IS NULL
       OR v_post.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'scheduled_post_claim_lease_invalid';
    END IF;

    IF v_post.workspace_id <> v_workspace
       OR v_post.brand_id <> v_brand
       OR v_post.caption IS DISTINCT FROM v_caption
       OR v_post.scheduled_for IS DISTINCT FROM v_scheduled_for THEN
        RAISE EXCEPTION 'scheduled_post_source_identity_conflict';
    END IF;

    UPDATE public.scheduled_posts
       SET status = 'director_pending',
           director_request_id = v_request_id,
           director_automation_job_id = v_automation_job_id,
           lease_token = NULL,
           lease_owner = NULL,
           lease_expires_at = NULL
     WHERE id = v_source_id;

    RETURN v_receipt || jsonb_build_object('source_row_status', 'director_pending');
END;
$function$;

REVOKE ALL ON FUNCTION public.claim_scheduled_post_for_director(TEXT, TEXT, TEXT, TEXT, INTEGER)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.record_director_scheduled_post_mission_request(JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_scheduled_post_for_director(TEXT, TEXT, TEXT, TEXT, INTEGER)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.record_director_scheduled_post_mission_request(JSONB, TEXT)
    TO service_role;

COMMENT ON FUNCTION public.claim_scheduled_post_for_director(TEXT, TEXT, TEXT, TEXT, INTEGER)
    IS 'Atomically claims one due scheduled_posts row only for its exact active workspace/brand scope.';
COMMENT ON FUNCTION public.record_director_scheduled_post_mission_request(JSONB, TEXT)
    IS 'Atomically persists the existing archive-aware Director inbox receipt and transitions the exact leased scheduled_posts source row to director_pending.';


-- Extend the existing durable conflict quarantine with the source-row failures
-- introduced by this migration. The EventConsumer acknowledges a permanent
-- conflict only after this hold receipt is durably recorded.
ALTER TABLE public.director_scheduled_mission_intake_holds
    DROP CONSTRAINT IF EXISTS director_scheduled_mission_intake_holds_reason_code_check;
ALTER TABLE public.director_scheduled_mission_intake_holds
    ADD CONSTRAINT director_scheduled_mission_intake_holds_reason_code_check
    CHECK (reason_code IN (
        'idempotency_fingerprint_conflict',
        'automation_job_scope_or_state_mismatch',
        'brand_workspace_mismatch',
        'request_identity_conflict',
        'request_identity_invalid',
        'request_schema_invalid',
        'scheduled_post_source_or_lease_invalid',
        'scheduled_post_source_identity_invalid',
        'scheduled_post_source_timestamp_invalid',
        'scheduled_post_request_identity_invalid',
        'scheduled_post_source_row_missing',
        'scheduled_post_source_identity_conflict',
        'scheduled_post_replay_identity_conflict',
        'scheduled_post_automation_job_not_reusable'
    ));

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
           'request_schema_invalid',
           'scheduled_post_source_or_lease_invalid',
           'scheduled_post_source_identity_invalid',
           'scheduled_post_source_timestamp_invalid',
           'scheduled_post_request_identity_invalid',
           'scheduled_post_source_row_missing',
           'scheduled_post_source_identity_conflict',
           'scheduled_post_replay_identity_conflict',
           'scheduled_post_automation_job_not_reusable'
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

    -- Quarantine the exact source row as well as the request. This prevents a
    -- permanent identity conflict from being requeued and retried forever.
    IF jsonb_typeof(p_request->'source_record') = 'object'
       AND (p_request->'source_record'->>'type') = 'scheduled_post'
       AND NULLIF(btrim(p_request->'source_record'->>'id'), '') IS NOT NULL THEN
        UPDATE public.scheduled_posts AS s
           SET status = 'held_for_reconciliation',
               error = p_reason_code,
               lease_token = NULL,
               lease_owner = NULL,
               lease_expires_at = NULL
          FROM public.brands AS b
         WHERE s.id = (p_request->'source_record'->>'id')
           AND s.workspace_id = v_workspace
           AND s.brand_id = v_brand
           AND b.id::text = s.brand_id
           AND b.workspace_id::text = s.workspace_id
           AND s.status IN ('queued', 'processing', 'director_pending')
           AND s.outbox_id IS NULL;
    END IF;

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


CREATE OR REPLACE FUNCTION public.recover_scheduled_post_director_claims(
    p_workspace_id TEXT,
    p_brand_id TEXT,
    p_limit INTEGER DEFAULT 10
) RETURNS TABLE(id TEXT, new_status TEXT)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_workspace TEXT := NULLIF(btrim(p_workspace_id), '');
    v_brand TEXT := NULLIF(btrim(p_brand_id), '');
BEGIN
    IF v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL THEN
        RETURN;
    END IF;

    RETURN QUERY
    WITH candidates AS (
        SELECT s.id
          FROM public.scheduled_posts AS s
          JOIN public.brands AS b
            ON b.id::text = s.brand_id
           AND b.workspace_id::text = s.workspace_id
         WHERE s.workspace_id = v_workspace
           AND s.brand_id = v_brand
           AND lower(COALESCE(b.status::text, '')) = 'active'
           AND s.status = 'processing'
           AND s.lease_expires_at IS NOT NULL
           AND s.lease_expires_at < now()
         ORDER BY s.lease_expires_at
         LIMIT GREATEST(1, LEAST(COALESCE(p_limit, 10), 100))
         FOR UPDATE OF s SKIP LOCKED
    )
    UPDATE public.scheduled_posts AS s
       SET status = CASE
               WHEN s.outbox_id IS NOT NULL THEN 'outbox_pending'
               ELSE 'queued'
           END,
           started_at = CASE WHEN s.outbox_id IS NOT NULL THEN s.started_at ELSE NULL END,
           lease_token = NULL,
           lease_owner = NULL,
           lease_expires_at = NULL
      FROM candidates AS c
     WHERE s.id = c.id
       AND s.workspace_id = v_workspace
       AND s.brand_id = v_brand
    RETURNING s.id, s.status;
END;
$function$;

REVOKE ALL ON FUNCTION public.recover_scheduled_post_director_claims(TEXT, TEXT, INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.recover_scheduled_post_director_claims(TEXT, TEXT, INTEGER)
    TO service_role;

COMMENT ON FUNCTION public.recover_scheduled_post_director_claims(TEXT, TEXT, INTEGER)
    IS 'Recovers only expired scheduled-post claims within the exact active workspace/brand scope; linked outbox work remains outbox-owned.';


CREATE OR REPLACE FUNCTION public.list_due_scheduled_posts_for_director(
    p_workspace_id TEXT,
    p_brand_id TEXT,
    p_limit INTEGER DEFAULT 5
 ) RETURNS TABLE(
    id TEXT,
    caption TEXT,
    workspace_id TEXT,
    brand_id TEXT,
    scheduled_for TIMESTAMPTZ
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_workspace TEXT := NULLIF(btrim(p_workspace_id), '');
    v_brand TEXT := NULLIF(btrim(p_brand_id), '');
BEGIN
    IF v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL THEN
        RETURN;
    END IF;

    -- Fold lease recovery into the bounded candidate read so the scheduler
    -- performs one scoped RPC per brand cycle rather than two.
    PERFORM public.recover_scheduled_post_director_claims(v_workspace, v_brand, 5);

    RETURN QUERY
    SELECT s.id::text, s.caption, s.workspace_id::text, s.brand_id::text, s.scheduled_for
      FROM public.scheduled_posts AS s
      JOIN public.brands AS b
        ON b.id::text = s.brand_id::text
       AND b.workspace_id::text = s.workspace_id::text
     WHERE s.workspace_id::text = v_workspace
       AND s.brand_id::text = v_brand
       AND lower(COALESCE(b.status::text, '')) = 'active'
       AND s.status = 'queued'
       AND s.outbox_id IS NULL
       AND NULLIF(btrim(s.caption), '') IS NOT NULL
       AND s.scheduled_for IS NOT NULL
       AND s.scheduled_for <= now()
     ORDER BY s.scheduled_for
     LIMIT GREATEST(1, LEAST(COALESCE(p_limit, 5), 50));
END;
$function$;

REVOKE ALL ON FUNCTION public.list_due_scheduled_posts_for_director(TEXT, TEXT, INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.list_due_scheduled_posts_for_director(TEXT, TEXT, INTEGER)
    TO service_role;

COMMENT ON FUNCTION public.list_due_scheduled_posts_for_director(TEXT, TEXT, INTEGER)
    IS 'Recovers expired claims and returns due, non-empty candidates for one exact active workspace/brand scope in one bounded RPC.';
