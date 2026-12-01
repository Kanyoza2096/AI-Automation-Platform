-- Durable provider-attempt receipts for legacy Director collaboration recovery.
-- This ledger is separate from the mission journal: collaboration runs remain advisory.
-- A dispatching receipt is never automatically replayed after process loss.

CREATE TABLE IF NOT EXISTS public.director_collaboration_attempt_receipts (
    attempt_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    run_id UUID NOT NULL REFERENCES public.director_collaboration_runs(id) ON DELETE RESTRICT,
    stage_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-fA-F]{64}$'),
    state TEXT NOT NULL
        CHECK (state IN ('dispatching', 'result_persisted', 'outcome_unknown')),
    result_payload JSONB,
    result_fingerprint TEXT
        CHECK (result_fingerprint IS NULL OR result_fingerprint ~ '^[0-9a-fA-F]{64}$'),
    provider TEXT,
    model TEXT,
    provider_request_id TEXT,
    error_code TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    result_persisted_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_collaboration_attempt_stage_length
        CHECK (char_length(stage_key) BETWEEN 1 AND 160),
    CONSTRAINT director_collaboration_attempt_id_length
        CHECK (char_length(attempt_id) BETWEEN 1 AND 240),
    CONSTRAINT director_collaboration_attempt_result_shape
        CHECK (
            (state = 'result_persisted'
             AND result_payload IS NOT NULL
             AND octet_length(result_payload::TEXT) <= 180000
             AND result_fingerprint IS NOT NULL
             AND result_persisted_at IS NOT NULL)
            OR
            (state <> 'result_persisted'
             AND result_payload IS NULL
             AND result_fingerprint IS NULL
             AND result_persisted_at IS NULL)
        ),
    CONSTRAINT director_collaboration_attempt_scope_stage_unique
        UNIQUE (workspace_id, run_id, stage_key)
);

CREATE INDEX IF NOT EXISTS idx_director_collaboration_attempts_workspace_run
    ON public.director_collaboration_attempt_receipts (workspace_id, run_id, started_at);

ALTER TABLE public.director_collaboration_attempt_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_collaboration_attempt_receipts FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.director_collaboration_attempt_receipts TO service_role;

CREATE OR REPLACE FUNCTION public.begin_director_collaboration_attempt(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_stage_key TEXT,
    p_request_fingerprint TEXT,
    p_allow_create BOOLEAN DEFAULT TRUE
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    run_status TEXT;
    inserted_count INTEGER;
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    IF NULLIF(btrim(p_workspace_id), '') IS NULL
       OR p_run_id IS NULL
       OR NULLIF(btrim(p_attempt_id), '') IS NULL
       OR char_length(p_attempt_id) > 240
       OR NULLIF(btrim(p_stage_key), '') IS NULL
       OR char_length(p_stage_key) > 160
       OR p_request_fingerprint IS NULL
       OR p_request_fingerprint !~ '^[0-9a-fA-F]{64}
        RAISE EXCEPTION 'director_collaboration_attempt_contract_invalid';
    END IF;

    SELECT status INTO run_status
      FROM public.director_collaboration_runs
     WHERE id = p_run_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_found';
    END IF;
    IF run_status <> 'running' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_running';
    END IF;

    IF p_allow_create THEN
        INSERT INTO public.director_collaboration_attempt_receipts (
            attempt_id, workspace_id, run_id, stage_key, request_fingerprint, state
        ) VALUES (
            p_attempt_id, p_workspace_id, p_run_id, p_stage_key, lower(p_request_fingerprint), 'dispatching'
        )
        ON CONFLICT (workspace_id, run_id, stage_key) DO NOTHING;
        GET DIAGNOSTICS inserted_count = ROW_COUNT;
    ELSE
        inserted_count := 0;
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND stage_key = p_stage_key
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.attempt_id IS DISTINCT FROM p_attempt_id
       OR receipt.request_fingerprint IS DISTINCT FROM lower(p_request_fingerprint) THEN
        RAISE EXCEPTION 'director_collaboration_attempt_idempotency_conflict';
    END IF;

    RETURN jsonb_build_object(
        'created', inserted_count = 1,
        'attempt_id', receipt.attempt_id,
        'state', receipt.state,
        'result_payload', receipt.result_payload,
        'provider', receipt.provider,
        'model', receipt.model,
        'provider_request_id', receipt.provider_request_id,
        'error_code', receipt.error_code
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.complete_director_collaboration_attempt(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_result_payload JSONB,
    p_result_fingerprint TEXT,
    p_provider TEXT DEFAULT NULL,
    p_model TEXT DEFAULT NULL,
    p_provider_request_id TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
    run_status TEXT;
BEGIN
    IF NULLIF(btrim(p_workspace_id), '') IS NULL
       OR p_run_id IS NULL
       OR NULLIF(btrim(p_attempt_id), '') IS NULL
       OR p_result_payload IS NULL
       OR jsonb_typeof(p_result_payload) IS DISTINCT FROM 'object'
       OR p_result_fingerprint IS NULL
       OR p_result_fingerprint !~ '^[0-9a-fA-F]{64}
        RAISE EXCEPTION 'director_collaboration_attempt_result_invalid';
    END IF;

    SELECT status INTO run_status
      FROM public.director_collaboration_runs
     WHERE id = p_run_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND OR run_status <> 'running' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_running';
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND attempt_id = p_attempt_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.state = 'result_persisted' THEN
        IF receipt.result_fingerprint IS DISTINCT FROM lower(p_result_fingerprint)
           OR receipt.result_payload IS DISTINCT FROM p_result_payload THEN
            RAISE EXCEPTION 'director_collaboration_attempt_result_conflict';
        END IF;
        RETURN jsonb_build_object('persisted', TRUE, 'replayed', TRUE, 'state', receipt.state);
    END IF;

    IF receipt.state <> 'dispatching' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_dispatching';
    END IF;

    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'result_persisted',
           result_payload = p_result_payload,
           result_fingerprint = lower(p_result_fingerprint),
           provider = NULLIF(left(p_provider, 80), ''),
           model = NULLIF(left(p_model, 120), ''),
           provider_request_id = NULLIF(left(p_provider_request_id, 160), ''),
           result_persisted_at = NOW(),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_not_acknowledged';
    END IF;

    RETURN jsonb_build_object('persisted', TRUE, 'replayed', FALSE, 'state', 'result_persisted');
END;
$function$;

CREATE OR REPLACE FUNCTION public.mark_director_collaboration_attempt_unknown(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_error_code TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
    run_status TEXT;
BEGIN
    SELECT status INTO run_status
      FROM public.director_collaboration_runs
     WHERE id = p_run_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND OR run_status <> 'running' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_running';
    END IF;

    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'outcome_unknown',
           error_code = NULLIF(left(p_error_code, 120), ''),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching'
    RETURNING * INTO receipt;

    IF NOT FOUND THEN
        SELECT * INTO receipt
          FROM public.director_collaboration_attempt_receipts
         WHERE attempt_id = p_attempt_id
           AND workspace_id = p_workspace_id
           AND run_id = p_run_id;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    RETURN jsonb_build_object('state', receipt.state, 'attempt_id', receipt.attempt_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) TO service_role;

COMMENT ON TABLE public.director_collaboration_attempt_receipts IS
    'Workspace-scoped durable provider attempt receipts for legacy Director collaborations. Dispatching attempts are held after interruption and are never automatically replayed.';
 THEN
        RAISE EXCEPTION 'director_collaboration_attempt_contract_invalid';
    END IF;

    SELECT status INTO run_status
      FROM public.director_collaboration_runs
     WHERE id = p_run_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_found';
    END IF;
    IF run_status <> 'running' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_running';
    END IF;

    IF p_allow_create THEN
        INSERT INTO public.director_collaboration_attempt_receipts (
            attempt_id, workspace_id, run_id, stage_key, request_fingerprint, state
        ) VALUES (
            p_attempt_id, p_workspace_id, p_run_id, p_stage_key, lower(p_request_fingerprint), 'dispatching'
        )
        ON CONFLICT (workspace_id, run_id, stage_key) DO NOTHING;
        GET DIAGNOSTICS inserted_count = ROW_COUNT;
    ELSE
        inserted_count := 0;
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND stage_key = p_stage_key
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.attempt_id IS DISTINCT FROM p_attempt_id
       OR receipt.request_fingerprint IS DISTINCT FROM lower(p_request_fingerprint) THEN
        RAISE EXCEPTION 'director_collaboration_attempt_idempotency_conflict';
    END IF;

    RETURN jsonb_build_object(
        'created', inserted_count = 1,
        'attempt_id', receipt.attempt_id,
        'state', receipt.state,
        'result_payload', receipt.result_payload,
        'provider', receipt.provider,
        'model', receipt.model,
        'provider_request_id', receipt.provider_request_id,
        'error_code', receipt.error_code
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.complete_director_collaboration_attempt(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_result_payload JSONB,
    p_result_fingerprint TEXT,
    p_provider TEXT DEFAULT NULL,
    p_model TEXT DEFAULT NULL,
    p_provider_request_id TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    IF NULLIF(btrim(p_workspace_id), '') IS NULL
       OR p_run_id IS NULL
       OR NULLIF(btrim(p_attempt_id), '') IS NULL
       OR p_result_payload IS NULL
       OR jsonb_typeof(p_result_payload) IS DISTINCT FROM 'object'
       OR p_result_fingerprint !~ '^[0-9a-fA-F]{64}$' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_invalid';
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND attempt_id = p_attempt_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.state = 'result_persisted' THEN
        IF receipt.result_fingerprint IS DISTINCT FROM lower(p_result_fingerprint)
           OR receipt.result_payload IS DISTINCT FROM p_result_payload THEN
            RAISE EXCEPTION 'director_collaboration_attempt_result_conflict';
        END IF;
        RETURN jsonb_build_object('persisted', TRUE, 'replayed', TRUE, 'state', receipt.state);
    END IF;

    IF receipt.state <> 'dispatching' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_dispatching';
    END IF;

    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'result_persisted',
           result_payload = p_result_payload,
           result_fingerprint = lower(p_result_fingerprint),
           provider = NULLIF(left(p_provider, 80), ''),
           model = NULLIF(left(p_model, 120), ''),
           provider_request_id = NULLIF(left(p_provider_request_id, 160), ''),
           result_persisted_at = NOW(),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_not_acknowledged';
    END IF;

    RETURN jsonb_build_object('persisted', TRUE, 'replayed', FALSE, 'state', 'result_persisted');
END;
$function$;

CREATE OR REPLACE FUNCTION public.mark_director_collaboration_attempt_unknown(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_error_code TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'outcome_unknown',
           error_code = NULLIF(left(p_error_code, 120), ''),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching'
    RETURNING * INTO receipt;

    IF NOT FOUND THEN
        SELECT * INTO receipt
          FROM public.director_collaboration_attempt_receipts
         WHERE attempt_id = p_attempt_id
           AND workspace_id = p_workspace_id
           AND run_id = p_run_id;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    RETURN jsonb_build_object('state', receipt.state, 'attempt_id', receipt.attempt_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) TO service_role;

COMMENT ON TABLE public.director_collaboration_attempt_receipts IS
    'Workspace-scoped durable provider attempt receipts for legacy Director collaborations. Dispatching attempts are held after interruption and are never automatically replayed.';

       OR octet_length(p_result_payload::TEXT) > 180000 THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_invalid';
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND attempt_id = p_attempt_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.state = 'result_persisted' THEN
        IF receipt.result_fingerprint IS DISTINCT FROM lower(p_result_fingerprint)
           OR receipt.result_payload IS DISTINCT FROM p_result_payload THEN
            RAISE EXCEPTION 'director_collaboration_attempt_result_conflict';
        END IF;
        RETURN jsonb_build_object('persisted', TRUE, 'replayed', TRUE, 'state', receipt.state);
    END IF;

    IF receipt.state <> 'dispatching' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_dispatching';
    END IF;

    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'result_persisted',
           result_payload = p_result_payload,
           result_fingerprint = lower(p_result_fingerprint),
           provider = NULLIF(left(p_provider, 80), ''),
           model = NULLIF(left(p_model, 120), ''),
           provider_request_id = NULLIF(left(p_provider_request_id, 160), ''),
           result_persisted_at = NOW(),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_not_acknowledged';
    END IF;

    RETURN jsonb_build_object('persisted', TRUE, 'replayed', FALSE, 'state', 'result_persisted');
END;
$function$;

CREATE OR REPLACE FUNCTION public.mark_director_collaboration_attempt_unknown(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_error_code TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'outcome_unknown',
           error_code = NULLIF(left(p_error_code, 120), ''),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching'
    RETURNING * INTO receipt;

    IF NOT FOUND THEN
        SELECT * INTO receipt
          FROM public.director_collaboration_attempt_receipts
         WHERE attempt_id = p_attempt_id
           AND workspace_id = p_workspace_id
           AND run_id = p_run_id;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    RETURN jsonb_build_object('state', receipt.state, 'attempt_id', receipt.attempt_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) TO service_role;

COMMENT ON TABLE public.director_collaboration_attempt_receipts IS
    'Workspace-scoped durable provider attempt receipts for legacy Director collaborations. Dispatching attempts are held after interruption and are never automatically replayed.';
 THEN
        RAISE EXCEPTION 'director_collaboration_attempt_contract_invalid';
    END IF;

    SELECT status INTO run_status
      FROM public.director_collaboration_runs
     WHERE id = p_run_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_found';
    END IF;
    IF run_status <> 'running' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_run_not_running';
    END IF;

    IF p_allow_create THEN
        INSERT INTO public.director_collaboration_attempt_receipts (
            attempt_id, workspace_id, run_id, stage_key, request_fingerprint, state
        ) VALUES (
            p_attempt_id, p_workspace_id, p_run_id, p_stage_key, lower(p_request_fingerprint), 'dispatching'
        )
        ON CONFLICT (workspace_id, run_id, stage_key) DO NOTHING;
        GET DIAGNOSTICS inserted_count = ROW_COUNT;
    ELSE
        inserted_count := 0;
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND stage_key = p_stage_key
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.attempt_id IS DISTINCT FROM p_attempt_id
       OR receipt.request_fingerprint IS DISTINCT FROM lower(p_request_fingerprint) THEN
        RAISE EXCEPTION 'director_collaboration_attempt_idempotency_conflict';
    END IF;

    RETURN jsonb_build_object(
        'created', inserted_count = 1,
        'attempt_id', receipt.attempt_id,
        'state', receipt.state,
        'result_payload', receipt.result_payload,
        'provider', receipt.provider,
        'model', receipt.model,
        'provider_request_id', receipt.provider_request_id,
        'error_code', receipt.error_code
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.complete_director_collaboration_attempt(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_result_payload JSONB,
    p_result_fingerprint TEXT,
    p_provider TEXT DEFAULT NULL,
    p_model TEXT DEFAULT NULL,
    p_provider_request_id TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    IF NULLIF(btrim(p_workspace_id), '') IS NULL
       OR p_run_id IS NULL
       OR NULLIF(btrim(p_attempt_id), '') IS NULL
       OR p_result_payload IS NULL
       OR jsonb_typeof(p_result_payload) IS DISTINCT FROM 'object'
       OR p_result_fingerprint !~ '^[0-9a-fA-F]{64}$' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_invalid';
    END IF;

    SELECT * INTO receipt
      FROM public.director_collaboration_attempt_receipts
     WHERE workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND attempt_id = p_attempt_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    IF receipt.state = 'result_persisted' THEN
        IF receipt.result_fingerprint IS DISTINCT FROM lower(p_result_fingerprint)
           OR receipt.result_payload IS DISTINCT FROM p_result_payload THEN
            RAISE EXCEPTION 'director_collaboration_attempt_result_conflict';
        END IF;
        RETURN jsonb_build_object('persisted', TRUE, 'replayed', TRUE, 'state', receipt.state);
    END IF;

    IF receipt.state <> 'dispatching' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_dispatching';
    END IF;

    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'result_persisted',
           result_payload = p_result_payload,
           result_fingerprint = lower(p_result_fingerprint),
           provider = NULLIF(left(p_provider, 80), ''),
           model = NULLIF(left(p_model, 120), ''),
           provider_request_id = NULLIF(left(p_provider_request_id, 160), ''),
           result_persisted_at = NOW(),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_not_acknowledged';
    END IF;

    RETURN jsonb_build_object('persisted', TRUE, 'replayed', FALSE, 'state', 'result_persisted');
END;
$function$;

CREATE OR REPLACE FUNCTION public.mark_director_collaboration_attempt_unknown(
    p_workspace_id TEXT,
    p_run_id UUID,
    p_attempt_id TEXT,
    p_error_code TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    receipt public.director_collaboration_attempt_receipts%ROWTYPE;
BEGIN
    UPDATE public.director_collaboration_attempt_receipts
       SET state = 'outcome_unknown',
           error_code = NULLIF(left(p_error_code, 120), ''),
           updated_at = NOW()
     WHERE attempt_id = p_attempt_id
       AND workspace_id = p_workspace_id
       AND run_id = p_run_id
       AND state = 'dispatching'
    RETURNING * INTO receipt;

    IF NOT FOUND THEN
        SELECT * INTO receipt
          FROM public.director_collaboration_attempt_receipts
         WHERE attempt_id = p_attempt_id
           AND workspace_id = p_workspace_id
           AND run_id = p_run_id;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_collaboration_attempt_not_found';
    END IF;

    RETURN jsonb_build_object('state', receipt.state, 'attempt_id', receipt.attempt_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.begin_director_collaboration_attempt(TEXT, UUID, TEXT, TEXT, TEXT, BOOLEAN) TO service_role;
GRANT EXECUTE ON FUNCTION public.complete_director_collaboration_attempt(TEXT, UUID, TEXT, JSONB, TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_director_collaboration_attempt_unknown(TEXT, UUID, TEXT, TEXT) TO service_role;

COMMENT ON TABLE public.director_collaboration_attempt_receipts IS
    'Workspace-scoped durable provider attempt receipts for legacy Director collaborations. Dispatching attempts are held after interruption and are never automatically replayed.';
