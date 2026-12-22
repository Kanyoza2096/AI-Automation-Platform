-- Migration 239: linearize colony claim release against lease expiry.
-- Uses one wall-clock instant after acquiring the row lock. A stale owner can
-- never turn an expired active claim into a successful release.

CREATE OR REPLACE FUNCTION public.release_director_colony_work(
    p_claim_id UUID,
    p_owner_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_claim public.director_colony_claims%ROWTYPE;
    v_now TIMESTAMPTZ;
BEGIN
    IF p_claim_id IS NULL
       OR p_owner_id IS NULL OR length(trim(p_owner_id)) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_colony_release_request_invalid';
    END IF;

    SELECT * INTO v_claim
      FROM public.director_colony_claims
     WHERE claim_id = p_claim_id
     FOR UPDATE;
    IF NOT FOUND OR v_claim.owner_id <> p_owner_id THEN
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_owned');
    END IF;
    IF v_claim.status = 'released' THEN
        RETURN jsonb_build_object('released', TRUE, 'status', 'released', 'replayed', TRUE);
    END IF;
    IF v_claim.status <> 'active' THEN
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_active');
    END IF;

    -- Take the decision timestamp only after the row lock is held. Using
    -- transaction-start NOW() can misclassify lease expiry in long transactions.
    v_now := clock_timestamp();
    IF v_claim.lease_expires_at <= v_now THEN
        -- Release is not the expiry sweeper: do not rewrite the persisted
        -- claim status when rejecting a stale owner.
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_active');
    END IF;

    UPDATE public.director_colony_claims
       SET status = 'released', released_at = v_now, updated_at = v_now
     WHERE claim_id = p_claim_id
       AND status = 'active'
       AND lease_expires_at > v_now;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_active');
    END IF;

    RETURN jsonb_build_object('released', TRUE, 'status', 'released', 'replayed', FALSE);
END;
$function$;
