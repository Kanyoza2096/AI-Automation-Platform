BEGIN;

ALTER TABLE public.email_triage_accounts
    ADD COLUMN IF NOT EXISTS auto_cleanup_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS cleanup_enabled_by UUID,
    ADD COLUMN IF NOT EXISTS cleanup_enabled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cleanup_min_age_days INTEGER NOT NULL DEFAULT 30
        CHECK (cleanup_min_age_days BETWEEN 30 AND 365),
    ADD COLUMN IF NOT EXISTS last_cleanup_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cleanup_page_token TEXT;

CREATE TABLE IF NOT EXISTS public.email_triage_cleanup_actions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id UUID NOT NULL,
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    account_id UUID NOT NULL REFERENCES public.email_triage_accounts(id) ON DELETE CASCADE,
    gmail_message_id TEXT NOT NULL CHECK (length(btrim(gmail_message_id)) BETWEEN 1 AND 256),
    thread_id TEXT,
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL CHECK (category IN ('URGENT', 'REPLY_NEEDED', 'FYI', 'IGNORE', 'NEEDS_REVIEW', 'PROTECTED')),
    confidence NUMERIC(4,3) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending', 'trashed', 'failed', 'reconciliation_required', 'restored', 'skipped')),
    action_intent_id TEXT,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    trashed_at TIMESTAMPTZ,
    restored_at TIMESTAMPTZ,
    CONSTRAINT email_triage_cleanup_actions_account_message_unique
        UNIQUE (account_id, gmail_message_id)
);

CREATE INDEX IF NOT EXISTS email_triage_cleanup_actions_owner_processed
    ON public.email_triage_cleanup_actions (owner_id, processed_at DESC);
CREATE INDEX IF NOT EXISTS email_triage_cleanup_actions_account_status
    ON public.email_triage_cleanup_actions (account_id, status, processed_at DESC);

CREATE TABLE IF NOT EXISTS public.email_triage_cleanup_leases (
    account_id UUID PRIMARY KEY REFERENCES public.email_triage_accounts(id) ON DELETE CASCADE,
    owner_id UUID NOT NULL,
    lease_token UUID NOT NULL,
    lease_expires_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE public.email_triage_cleanup_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_triage_cleanup_leases ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.email_triage_cleanup_actions FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_triage_cleanup_leases FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.email_triage_cleanup_actions TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.email_triage_cleanup_leases TO service_role;

CREATE OR REPLACE FUNCTION public.claim_email_triage_cleanup_lease(
    p_owner_id UUID,
    p_account_id UUID,
    p_lease_token UUID,
    p_lease_seconds INTEGER DEFAULT 600
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_claimed BOOLEAN := FALSE;
BEGIN
    IF p_owner_id IS NULL OR p_account_id IS NULL OR p_lease_token IS NULL
       OR p_lease_seconds IS NULL OR p_lease_seconds < 60 OR p_lease_seconds > 1800 THEN
        RETURN FALSE;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.email_triage_accounts
         WHERE id = p_account_id
           AND owner_id = p_owner_id
           AND status = 'connected'
           AND auto_cleanup_enabled = TRUE
    ) THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.email_triage_cleanup_leases (
        account_id, owner_id, lease_token, lease_expires_at, updated_at
    ) VALUES (
        p_account_id, p_owner_id, p_lease_token,
        clock_timestamp() + make_interval(secs => p_lease_seconds),
        clock_timestamp()
    )
    ON CONFLICT (account_id) DO UPDATE
       SET lease_token = EXCLUDED.lease_token,
           lease_expires_at = EXCLUDED.lease_expires_at,
           updated_at = clock_timestamp()
     WHERE public.email_triage_cleanup_leases.owner_id = EXCLUDED.owner_id
       AND public.email_triage_cleanup_leases.lease_expires_at <= clock_timestamp()
    RETURNING TRUE INTO v_claimed;

    RETURN COALESCE(v_claimed, FALSE);
END;
$$;

CREATE OR REPLACE FUNCTION public.release_email_triage_cleanup_lease(
    p_account_id UUID,
    p_lease_token UUID
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
BEGIN
    DELETE FROM public.email_triage_cleanup_leases
     WHERE account_id = p_account_id
       AND lease_token = p_lease_token;
    RETURN FOUND;
END;
$$;

REVOKE ALL ON FUNCTION public.claim_email_triage_cleanup_lease(UUID, UUID, UUID, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_email_triage_cleanup_lease(UUID, UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_email_triage_cleanup_lease(UUID, UUID, UUID, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_email_triage_cleanup_lease(UUID, UUID) TO service_role;

COMMIT;
