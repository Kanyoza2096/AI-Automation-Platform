-- Migration 238: stale colony owners cannot mutate expired claims.
-- A claim's former owner may release only its still-active, unexpired lease.
-- Expiry is terminal for that claim; the owner must not rewrite it to released.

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
    IF v_claim.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_active');
    END IF;

    UPDATE public.director_colony_claims
       SET status = 'released', released_at = NOW(), updated_at = NOW()
     WHERE claim_id = p_claim_id
       AND status = 'active';

    RETURN jsonb_build_object('released', TRUE, 'status', 'released', 'replayed', FALSE);
END;
$function$;
