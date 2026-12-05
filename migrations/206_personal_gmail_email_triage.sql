BEGIN;

CREATE TABLE IF NOT EXISTS public.email_triage_accounts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id UUID NOT NULL,
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    google_subject TEXT NOT NULL CHECK (length(btrim(google_subject)) BETWEEN 1 AND 255),
    email TEXT NOT NULL CHECK (length(btrim(email)) BETWEEN 3 AND 320),
    display_name TEXT NOT NULL DEFAULT '',
    access_token_ciphertext TEXT NOT NULL,
    refresh_token_ciphertext TEXT NOT NULL,
    token_expires_at TIMESTAMPTZ NOT NULL,
    scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    status TEXT NOT NULL DEFAULT 'connected'
        CHECK (status IN ('connected', 'reauth_required', 'disconnected')),
    last_triaged_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT email_triage_accounts_owner_google_subject_unique UNIQUE (owner_id, google_subject),
    CONSTRAINT email_triage_accounts_owner_email_unique UNIQUE (owner_id, email)
);

CREATE INDEX IF NOT EXISTS email_triage_accounts_owner_created
    ON public.email_triage_accounts (owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.email_triage_oauth_states (
    state_hash TEXT PRIMARY KEY CHECK (state_hash ~ '^[0-9a-f]{64}$'),
    owner_id UUID NOT NULL,
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    redirect_uri TEXT NOT NULL CHECK (length(btrim(redirect_uri)) BETWEEN 1 AND 1000),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS email_triage_oauth_states_expiry
    ON public.email_triage_oauth_states (expires_at);

CREATE TABLE IF NOT EXISTS public.email_triage_entries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id UUID NOT NULL,
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    account_id UUID NOT NULL REFERENCES public.email_triage_accounts(id) ON DELETE CASCADE,
    gmail_message_id TEXT NOT NULL CHECK (length(btrim(gmail_message_id)) BETWEEN 1 AND 256),
    thread_id TEXT,
    sender TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL CHECK (category IN ('URGENT', 'REPLY_NEEDED', 'FYI', 'IGNORE', 'NEEDS_REVIEW')),
    confidence NUMERIC(4,3) NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reason TEXT NOT NULL DEFAULT '',
    classification_status TEXT NOT NULL CHECK (classification_status IN ('classified', 'needs_review')),
    processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT email_triage_entries_account_message_unique UNIQUE (account_id, gmail_message_id)
);

CREATE INDEX IF NOT EXISTS email_triage_entries_owner_processed
    ON public.email_triage_entries (owner_id, processed_at DESC);
CREATE INDEX IF NOT EXISTS email_triage_entries_account_category
    ON public.email_triage_entries (account_id, category, processed_at DESC);

ALTER TABLE public.email_triage_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_triage_oauth_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_triage_entries ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.email_triage_accounts FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_triage_oauth_states FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_triage_entries FROM PUBLIC, anon, authenticated;

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.email_triage_accounts TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.email_triage_oauth_states TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.email_triage_entries TO service_role;

CREATE OR REPLACE FUNCTION public.consume_email_triage_oauth_state(p_state_hash TEXT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    consumed JSONB;
BEGIN
    IF p_state_hash IS NULL OR p_state_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN NULL;
    END IF;

    DELETE FROM public.email_triage_oauth_states
     WHERE state_hash = p_state_hash
       AND expires_at > clock_timestamp()
    RETURNING jsonb_build_object(
        'owner_id', owner_id,
        'workspace_id', workspace_id,
        'redirect_uri', redirect_uri,
        'expires_at', expires_at
    ) INTO consumed;

    RETURN consumed;
END;
$$;

REVOKE ALL ON FUNCTION public.consume_email_triage_oauth_state(TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.consume_email_triage_oauth_state(TEXT) TO service_role;

COMMIT;
