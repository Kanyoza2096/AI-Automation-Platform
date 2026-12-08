-- Give every claimed Action Outbox intent its own fencing token.
-- A worker identity may be shared by its batch, but an intent lease is a
-- per-row capability and must not be reused across unrelated intents.
BEGIN;

CREATE OR REPLACE FUNCTION public.claim_action_outbox(
  p_limit INTEGER DEFAULT 25,
  p_lease_seconds INTEGER DEFAULT 120,
  p_worker_id TEXT DEFAULT NULL
) RETURNS SETOF public.action_outbox
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
DECLARE
  v_worker TEXT := COALESCE(NULLIF(p_worker_id, ''), 'action:' || gen_random_uuid()::text);
BEGIN
  IF p_lease_seconds < 30 OR p_lease_seconds > 600 THEN
    RAISE EXCEPTION 'lease_seconds must be between 30 and 600';
  END IF;

  RETURN QUERY
  WITH candidates AS (
    SELECT intent_id FROM public.action_outbox
    WHERE (status = 'pending' AND available_at <= now())
       OR (status = 'processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < now())
    ORDER BY available_at, created_at
    LIMIT LEAST(GREATEST(p_limit, 1), 100)
    FOR UPDATE SKIP LOCKED
  )
  UPDATE public.action_outbox a
     SET status = 'processing', attempts = attempts + 1, updated_at = now(),
         lease_owner = v_worker,
         lease_token = gen_random_uuid()::text,
         lease_expires_at = now() + make_interval(secs => p_lease_seconds)
   WHERE a.intent_id IN (SELECT intent_id FROM candidates)
   RETURNING a.*;
END;
$$;

COMMIT;
