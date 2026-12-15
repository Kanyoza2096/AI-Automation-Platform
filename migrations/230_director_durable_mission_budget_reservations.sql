-- Durable workspace-scoped reservation for Director specialist dispatch.
-- This is an estimated-token concurrency envelope, not financial-cost accounting
-- and never grants execution or external-action authority.
BEGIN;

CREATE TABLE IF NOT EXISTS public.director_workspace_mission_budget_reservations (
    reservation_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    mission_id TEXT NOT NULL,
    estimated_tokens BIGINT NOT NULL CHECK (estimated_tokens > 0),
    status TEXT NOT NULL DEFAULT 'reserved'
      CHECK (status IN ('reserved', 'completed', 'released', 'uncertain')),
    claim_token TEXT NOT NULL,
    lease_until TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (workspace_id, mission_id)
);

CREATE INDEX IF NOT EXISTS idx_director_mission_budget_reservations_active
 ON public.director_workspace_mission_budget_reservations(workspace_id, status, lease_until);

ALTER TABLE public.director_workspace_mission_budget_reservations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.director_workspace_mission_budget_reservations FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.director_workspace_mission_budget_reservations TO service_role;

CREATE OR REPLACE FUNCTION public.reserve_director_mission_budget(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_estimated_tokens BIGINT,
    p_claim_token TEXT,
    p_lease_seconds INTEGER DEFAULT 300
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_policy public.director_workspace_admission_policies%ROWTYPE;
    v_existing public.director_workspace_mission_budget_reservations%ROWTYPE;
    v_limit BIGINT;
    v_reserved BIGINT;
    v_has_existing BOOLEAN := FALSE;
    v_id TEXT := 'dmb_' || md5(p_workspace_id || '|' || p_mission_id);
BEGIN
    IF p_workspace_id IS NULL OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR lower(btrim(p_workspace_id)) IN ('default', 'unbound', 'platform')
       OR p_mission_id IS NULL OR length(btrim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_estimated_tokens IS NULL OR p_estimated_tokens < 1
       OR p_claim_token IS NULL OR length(btrim(p_claim_token)) NOT BETWEEN 32 AND 256 THEN
        RETURN jsonb_build_object('reserved', false, 'error', 'director_mission_budget_input_invalid');
    END IF;

    -- Serialize reservations against the workspace's canonical admission policy.
    SELECT * INTO v_policy
      FROM public.director_workspace_admission_policies
     WHERE workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND OR v_policy.policy->>'enabled' IS DISTINCT FROM 'true' THEN
        RETURN jsonb_build_object('reserved', false, 'error', 'director_mission_budget_policy_unavailable');
    END IF;
    v_limit := NULLIF(v_policy.policy->>'max_estimated_tokens', '')::BIGINT;
    IF v_limit IS NULL OR v_limit < 1 OR p_estimated_tokens > v_limit THEN
        RETURN jsonb_build_object('reserved', false, 'error', 'director_mission_budget_limit_invalid_or_exceeded');
    END IF;

    SELECT * INTO v_existing
      FROM public.director_workspace_mission_budget_reservations
     WHERE workspace_id = p_workspace_id AND mission_id = p_mission_id
     FOR UPDATE;
    v_has_existing := FOUND;
    IF v_has_existing THEN
        IF v_existing.status IN ('reserved', 'completed', 'uncertain') THEN
            IF v_existing.estimated_tokens <> p_estimated_tokens THEN
                RETURN jsonb_build_object(
                    'reserved', false, 'status', v_existing.status,
                    'error', 'director_mission_budget_replay_mismatch'
                );
            END IF;
            RETURN jsonb_build_object(
                'reserved', v_existing.status = 'reserved',
                'replayed', true, 'status', v_existing.status,
                'reservation_id', v_existing.reservation_id,
                'estimated_tokens', v_existing.estimated_tokens,
                'claim_token', v_existing.claim_token
            );
        END IF;
    END IF;

    SELECT COALESCE(SUM(estimated_tokens), 0) INTO v_reserved
      FROM public.director_workspace_mission_budget_reservations
     WHERE workspace_id = p_workspace_id AND status IN ('reserved', 'uncertain');
    IF v_reserved + p_estimated_tokens > v_limit THEN
        RETURN jsonb_build_object('reserved', false, 'error', 'director_mission_budget_capacity_exceeded');
    END IF;

    IF v_has_existing THEN
        UPDATE public.director_workspace_mission_budget_reservations
           SET estimated_tokens = p_estimated_tokens, status = 'reserved',
               claim_token = p_claim_token,
               lease_until = clock_timestamp() + make_interval(secs => GREATEST(COALESCE(p_lease_seconds, 300), 1)),
               updated_at = clock_timestamp()
         WHERE reservation_id = v_existing.reservation_id
         RETURNING * INTO v_existing;
    ELSE
        INSERT INTO public.director_workspace_mission_budget_reservations(
            reservation_id, workspace_id, mission_id, estimated_tokens,
            status, claim_token, lease_until
        ) VALUES (
            v_id, p_workspace_id, p_mission_id, p_estimated_tokens,
            'reserved', p_claim_token,
            clock_timestamp() + make_interval(secs => GREATEST(COALESCE(p_lease_seconds, 300), 1))
        ) RETURNING * INTO v_existing;
    END IF;

    RETURN jsonb_build_object(
        'reserved', true, 'replayed', false, 'status', v_existing.status,
        'reservation_id', v_existing.reservation_id,
        'estimated_tokens', v_existing.estimated_tokens,
        'claim_token', v_existing.claim_token
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.finalize_director_mission_budget(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_claim_token TEXT,
    p_outcome TEXT
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE v_row public.director_workspace_mission_budget_reservations%ROWTYPE;
BEGIN
    IF p_outcome IS NULL OR p_outcome NOT IN ('completed', 'released') THEN
        RETURN jsonb_build_object('finalized', false, 'error', 'director_mission_budget_outcome_invalid');
    END IF;
    SELECT * INTO v_row
      FROM public.director_workspace_mission_budget_reservations
     WHERE workspace_id = p_workspace_id AND mission_id = p_mission_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('finalized', false, 'error', 'director_mission_budget_reservation_not_found');
    END IF;
    IF v_row.status NOT IN ('reserved', 'uncertain') OR v_row.claim_token <> p_claim_token THEN
        RETURN jsonb_build_object('finalized', false, 'status', v_row.status,
                                  'error', 'director_mission_budget_claim_mismatch');
    END IF;
    UPDATE public.director_workspace_mission_budget_reservations
       SET status = p_outcome, updated_at = clock_timestamp()
     WHERE reservation_id = v_row.reservation_id;
    RETURN jsonb_build_object('finalized', true, 'status', p_outcome,
                              'reservation_id', v_row.reservation_id);
END;
$function$;

CREATE OR REPLACE FUNCTION public.recover_director_mission_budget_reservations(p_limit INTEGER DEFAULT 100)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE v_count INTEGER;
BEGIN
    WITH expired AS (
        SELECT reservation_id
          FROM public.director_workspace_mission_budget_reservations
         WHERE status = 'reserved' AND lease_until < clock_timestamp()
         ORDER BY lease_until
         LIMIT GREATEST(COALESCE(p_limit, 100), 1)
         FOR UPDATE SKIP LOCKED
    )
    UPDATE public.director_workspace_mission_budget_reservations r
       SET status = 'uncertain', updated_at = clock_timestamp()
      FROM expired e
     WHERE r.reservation_id = e.reservation_id;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END;
$function$;

REVOKE ALL ON FUNCTION public.reserve_director_mission_budget(TEXT, TEXT, BIGINT, TEXT, INTEGER)
 FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.finalize_director_mission_budget(TEXT, TEXT, TEXT, TEXT)
 FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.recover_director_mission_budget_reservations(INTEGER)
 FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reserve_director_mission_budget(TEXT, TEXT, BIGINT, TEXT, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.finalize_director_mission_budget(TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.recover_director_mission_budget_reservations(INTEGER) TO service_role;

COMMENT ON TABLE public.director_workspace_mission_budget_reservations IS
 'Concurrent estimated-token reservations for admitted Director specialist dispatch. Not financial cost or execution authority.';

COMMIT;
