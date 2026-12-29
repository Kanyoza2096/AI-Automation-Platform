BEGIN;

-- ============================================================
-- Director leadership election (single-leader coordination)
-- ============================================================
--
-- Problem: every Director instance runs _main_loop() +
-- _event_drain_loop() concurrently. Without leadership election,
-- multiple instances can dispatch the same mission/worker wave,
-- race on capacity leases, and produce duplicate executions.
--
-- Solution: a single advisory lock row keyed by a workspace-scoped
-- lock_key. Instances compete for the lock via
-- pg_try_advisory_xact_lock(hashtext(p_lock_key)). The holder is
-- "leader" for the duration of one transaction. Non-leaders skip
-- dispatch.
--
-- This is additive: no existing table is altered.

CREATE TABLE IF NOT EXISTS public.director_leader_lock (
    lock_key text PRIMARY KEY,
    holder_id text NOT NULL,
    acquired_at timestamptz NOT NULL DEFAULT now(),
    renewed_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS director_leader_lock_holder_idx
    ON public.director_leader_lock (holder_id);

ALTER TABLE public.director_leader_lock ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_leader_lock FROM PUBLIC, anon, authenticated, service_role;

-- Acquire an advisory leadership lock for a workspace-scoped lock key.
-- pg_try_advisory_xact_lock returns TRUE iff this transaction is the
-- sole holder; the lock is released automatically at commit or rollback,
-- so a crashed leader never holds it past its transaction boundary.
CREATE OR REPLACE FUNCTION public.try_acquire_director_leadership(
    p_lock_key text,
    p_holder_id text,
    p_ttl_seconds integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_lock_key IS NULL OR btrim(p_lock_key) = ''
       OR p_holder_id IS NULL OR btrim(p_holder_id) = ''
       OR p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 86400 THEN
        RAISE EXCEPTION 'director_leadership_request_invalid';
    END IF;

    IF pg_try_advisory_xact_lock(hashtext(p_lock_key)) THEN
        INSERT INTO public.director_leader_lock (lock_key, holder_id, acquired_at, renewed_at)
        VALUES (p_lock_key, p_holder_id, now(), now())
        ON CONFLICT (lock_key) DO UPDATE
          SET holder_id = EXCLUDED.holder_id,
              renewed_at = now();
        RETURN TRUE;
    END IF;

    RETURN FALSE;
END;
$function$;

-- Renew an existing advisory leadership lock. Re-acquires the transaction-level
-- advisory lock and refreshes the row timestamp. Returns TRUE iff this holder
-- still holds (or re-acquired) the lock for the given lock key.
CREATE OR REPLACE FUNCTION public.try_renew_director_leadership(
    p_lock_key text,
    p_holder_id text,
    p_ttl_seconds integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_lock_key IS NULL OR btrim(p_lock_key) = ''
       OR p_holder_id IS NULL OR btrim(p_holder_id) = ''
       OR p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 86400 THEN
        RAISE EXCEPTION 'director_leadership_renew_invalid';
    END IF;

    IF pg_try_advisory_xact_lock(hashtext(p_lock_key)) THEN
        INSERT INTO public.director_leader_lock (lock_key, holder_id, acquired_at, renewed_at)
        VALUES (p_lock_key, p_holder_id, now(), now())
        ON CONFLICT (lock_key) DO UPDATE
          SET holder_id = EXCLUDED.holder_id,
              renewed_at = now();
        RETURN TRUE;
    END IF;

    RETURN FALSE;
END;
$function$;

-- Release an advisory leadership lock held by this holder for this lock key.
CREATE OR REPLACE FUNCTION public.release_director_leadership(
    p_lock_key text,
    p_holder_id text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF p_lock_key IS NULL OR btrim(p_lock_key) = ''
       OR p_holder_id IS NULL OR btrim(p_holder_id) = '' THEN
        RAISE EXCEPTION 'director_leadership_release_identity_invalid';
    END IF;

    DELETE FROM public.director_leader_lock
     WHERE lock_key = p_lock_key
       AND holder_id = p_holder_id;

    RETURN jsonb_build_object('released', TRUE);
END;
$function$;

REVOKE ALL ON FUNCTION public.try_acquire_director_leadership(text, text, integer)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.try_renew_director_leadership(text, text, integer)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_director_leadership(text, text)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.try_acquire_director_leadership(text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.try_renew_director_leadership(text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_director_leadership(text, text) TO service_role;

COMMIT;
