-- Retire the original two-argument claim function from migration 045.
-- It can move rows to processing without assigning the owner/token/expiry
-- required by the lease-fenced worker introduced in migration 047.
-- Current callers use the three-argument, lease-fenced signature only.
BEGIN;

DROP FUNCTION IF EXISTS public.claim_action_outbox(INTEGER, INTEGER);

COMMIT;
