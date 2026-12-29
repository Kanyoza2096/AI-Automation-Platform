BEGIN;

-- Director leadership is a durable, workspace-scoped lease.
-- PostgreSQL transaction-scoped advisory locks cannot represent leadership
-- across separate Supabase RPC transactions, so acquisition is serialized by
-- the unique lock_key row and its expiry timestamp instead.

CREATE TABLE IF NOT EXISTS public.director_leader_lock (
    lock_key text PRIMARY KEY,
    holder_id text NOT NULL,
    acquired_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    renewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL
);

-- Upgrade an already-created table safely. Existing leases expire immediately
-- rather than being granted an unbounded lifetime during migration.
ALTER TABLE public.director_leader_lock
    ADD COLUMN IF NOT EXISTS expires_at timestamptz;

UPDATE public.director_leader_lock
   SET expires_at = COALESCE(renewed_at, acquired_at, clock_timestamp())
 WHERE expires_at IS NULL;

ALTER TABLE public.director_leader_lock
    ALTER COLUMN expires_at SET NOT NULL;

CREATE INDEX IF NOT EXISTS director_leader_lock_holder_idx
    ON public.director_leader_lock (holder_id);
CREATE INDEX IF NOT EXISTS director_leader_lock_expires_idx
    ON public.director_leader_lock (expires_at);

ALTER TABLE public.director_leader_lock ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_leader_lock
    FROM PUBLIC, anon, authenticated, service_role;

-- Atomic insert-or-takeover. The unique-key conflict serializes contenders;
-- the WHERE clause allows takeover only after expiry or idempotent renewal by
-- the same holder. A successful return means this holder owns the live lease.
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
DECLARE
    v_acquired boolean;
BEGIN
    IF p_lock_key IS NULL OR btrim(p_lock_key) = ''
       OR p_holder_id IS NULL OR btrim(p_holder_id) = ''
       OR p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 86400 THEN
        RAISE EXCEPTION 'director_leadership_request_invalid';
    END IF;

    INSERT INTO public.director_leader_lock
        (lock_key, holder_id, acquired_at, renewed_at, expires_at)
    VALUES
        (p_lock_key, p_holder_id, clock_timestamp(), clock_timestamp(),
         clock_timestamp() + make_interval(secs => p_ttl_seconds))
    ON CONFLICT (lock_key) DO UPDATE
       SET holder_id = EXCLUDED.holder_id,
           acquired_at = CASE
               WHEN public.director_leader_lock.holder_id = EXCLUDED.holder_id
               THEN public.director_leader_lock.acquired_at
               ELSE clock_timestamp()
           END,
           renewed_at = clock_timestamp(),
           expires_at = EXCLUDED.expires_at
     WHERE public.director_leader_lock.expires_at <= clock_timestamp()
        OR public.director_leader_lock.holder_id = EXCLUDED.holder_id
    RETURNING TRUE INTO v_acquired;

    RETURN COALESCE(v_acquired, FALSE);
END;
$function$;

-- A holder may renew only a lease that is still live and still belongs to it.
-- An expired holder must reacquire and compete normally; it cannot resurrect
-- an expired lease after another instance has become eligible to acquire.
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

    UPDATE public.director_leader_lock
       SET renewed_at = clock_timestamp(),
           expires_at = clock_timestamp() + make_interval(secs => p_ttl_seconds)
     WHERE lock_key = p_lock_key
       AND holder_id = p_holder_id
       AND expires_at > clock_timestamp();

    RETURN FOUND;
END;
$function$;

-- Holder-checked release; report whether this exact lease was removed.
CREATE OR REPLACE FUNCTION public.release_director_leadership(
    p_lock_key text,
    p_holder_id text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_released boolean;
BEGIN
    IF p_lock_key IS NULL OR btrim(p_lock_key) = ''
       OR p_holder_id IS NULL OR btrim(p_holder_id) = '' THEN
        RAISE EXCEPTION 'director_leadership_release_identity_invalid';
    END IF;

    DELETE FROM public.director_leader_lock
     WHERE lock_key = p_lock_key
       AND holder_id = p_holder_id;

    v_released := FOUND;
    RETURN jsonb_build_object('released', v_released);
END;
$function$;

REVOKE ALL ON FUNCTION public.try_acquire_director_leadership(text, text, integer)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.try_renew_director_leadership(text, text, integer)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_director_leadership(text, text)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.try_acquire_director_leadership(text, text, integer)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.try_renew_director_leadership(text, text, integer)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.release_director_leadership(text, text)
    TO service_role;

COMMIT;
