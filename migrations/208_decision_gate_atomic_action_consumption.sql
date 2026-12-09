-- WP1: atomic, one-time DecisionGate consumption at the Action Kernel boundary.
-- A consumption is bound to one stable ActionIntent key. Replays by that exact
-- intent remain idempotent; a different intent cannot reuse the approval.
BEGIN;

ALTER TABLE public.decisions
    ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS consumption_key TEXT,
    ADD COLUMN IF NOT EXISTS consumed_action TEXT,
    ADD COLUMN IF NOT EXISTS consumed_workspace_id TEXT,
    ADD COLUMN IF NOT EXISTS consumed_parameter_digest TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.decisions'::regclass
           AND conname = 'decisions_consumption_fields_consistent'
    ) THEN
        ALTER TABLE public.decisions
            ADD CONSTRAINT decisions_consumption_fields_consistent
            CHECK (
                (consumed_at IS NULL
                 AND consumption_key IS NULL
                 AND consumed_action IS NULL
                 AND consumed_workspace_id IS NULL
                 AND consumed_parameter_digest IS NULL)
                OR
                (consumed_at IS NOT NULL
                 AND consumption_key IS NOT NULL
                 AND consumed_action IS NOT NULL
                 AND consumed_workspace_id IS NOT NULL
                 AND consumed_parameter_digest IS NOT NULL
                 AND length(btrim(consumption_key)) > 0
                 AND length(btrim(consumed_action)) > 0
                 AND length(btrim(consumed_workspace_id)) > 0
                 AND length(btrim(consumed_parameter_digest)) > 0)
            );
    END IF;
END;
$$;

CREATE UNIQUE INDEX IF NOT EXISTS decisions_workspace_consumption_key_uidx
    ON public.decisions (workspace_id, consumption_key)
    WHERE consumption_key IS NOT NULL;

CREATE OR REPLACE FUNCTION public.consume_decision_for_action(
    p_decision_id TEXT,
    p_workspace_id TEXT,
    p_action_name TEXT,
    p_parameter_digest TEXT,
    p_consumption_key TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    decision_row public.decisions%ROWTYPE;
    decision_metadata JSONB;
    bound_digest TEXT;
    expires_at_value TIMESTAMPTZ;
    consumed_now TIMESTAMPTZ;
    global_action BOOLEAN;
    authorized_workspace BOOLEAN;
BEGIN
    IF p_decision_id IS NULL OR length(btrim(p_decision_id)) = 0
       OR p_workspace_id IS NULL OR length(btrim(p_workspace_id)) = 0
       OR p_action_name IS NULL OR length(btrim(p_action_name)) = 0
       OR p_parameter_digest IS NULL OR length(btrim(p_parameter_digest)) = 0
       OR p_consumption_key IS NULL OR length(btrim(p_consumption_key)) = 0 THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'consumption_input_invalid');
    END IF;

    SELECT * INTO decision_row
      FROM public.decisions
     WHERE decision_id = p_decision_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_missing');
    END IF;

    IF decision_row.approved IS NOT TRUE THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_not_approved');
    END IF;

    -- Action Kernel execution is backed by a durable Director decision.
    -- Synthetic species-override tokens have no durable decision row and are
    -- intentionally not accepted by this distributed one-time consumption RPC.
    IF decision_row.source IS DISTINCT FROM 'director_auto' THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_source_not_executable');
    END IF;

    IF decision_row.action_name IS DISTINCT FROM p_action_name THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_action_mismatch');
    END IF;

    decision_metadata := COALESCE(decision_row.metadata, '{}'::jsonb);
    IF decision_row.workspace_id = p_workspace_id THEN
        NULL;
    ELSIF decision_row.workspace_id = 'platform' THEN
        IF decision_metadata->>'platform_scope' IS DISTINCT FROM 'platform'
           OR decision_metadata->>'platform_authorized' IS DISTINCT FROM 'true' THEN
            RETURN jsonb_build_object('allowed', FALSE, 'reason', 'platform_decision_unverified');
        END IF;

        global_action := COALESCE((decision_metadata->>'platform_global_action')::BOOLEAN, FALSE);
        IF global_action THEN
            IF decision_metadata->>'platform_authorization' IS NULL
               OR decision_metadata->>'platform_authorization' NOT IN (
                   'authenticated_platform_principal', 'trusted_system'
               ) THEN
                RETURN jsonb_build_object('allowed', FALSE, 'reason', 'platform_global_issuer_invalid');
            END IF;
        ELSE
            IF jsonb_typeof(decision_metadata->'allowed_workspace_ids') IS DISTINCT FROM 'array' THEN
                RETURN jsonb_build_object('allowed', FALSE, 'reason', 'platform_workspace_binding_missing');
            END IF;
            SELECT EXISTS (
                SELECT 1
                  FROM jsonb_array_elements_text(decision_metadata->'allowed_workspace_ids') AS target(workspace_id)
                 WHERE target.workspace_id = p_workspace_id
            ) INTO authorized_workspace;
            IF authorized_workspace IS NOT TRUE THEN
                RETURN jsonb_build_object('allowed', FALSE, 'reason', 'platform_workspace_not_authorized');
            END IF;
        END IF;
    ELSE
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_workspace_mismatch');
    END IF;

    IF decision_metadata->>'revoked' = 'true'
       OR NULLIF(decision_metadata->>'revoked_at', '') IS NOT NULL THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_revoked');
    END IF;

    IF decision_metadata ? 'expires_at' THEN
        BEGIN
            expires_at_value := NULLIF(decision_metadata->>'expires_at', '')::TIMESTAMPTZ;
        EXCEPTION
            WHEN invalid_datetime_format OR datetime_field_overflow THEN
                RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_expiry_invalid');
        END;
        IF expires_at_value IS NULL OR expires_at_value <= clock_timestamp() THEN
            RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_expired');
        END IF;
    END IF;

    bound_digest := COALESCE(NULLIF(btrim(decision_metadata->>'action_parameter_digest'), ''), '');
    IF decision_row.risk_level IN ('high', 'critical') AND bound_digest = '' THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_parameter_binding_required');
    END IF;
    IF bound_digest <> '' AND bound_digest IS DISTINCT FROM p_parameter_digest THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_parameter_binding_mismatch');
    END IF;

    -- Compatibility metadata set by any pre-existing consumer is a hard
    -- denial unless this new atomic ledger proves the exact same intent replay.
    IF decision_row.consumed_at IS NOT NULL THEN
        IF decision_row.consumption_key = p_consumption_key
           AND decision_row.consumed_action = p_action_name
           AND decision_row.consumed_workspace_id = p_workspace_id
           AND decision_row.consumed_parameter_digest = p_parameter_digest THEN
            RETURN jsonb_build_object(
                'allowed', TRUE,
                'replayed', TRUE,
                'reason', 'same_action_intent_already_consumed',
                'decision_id', p_decision_id,
                'consumed_at', decision_row.consumed_at
            );
        END IF;
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_already_consumed');
    END IF;

    IF decision_metadata->>'consumed' = 'true'
       OR NULLIF(decision_metadata->>'consumed_at', '') IS NOT NULL THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'legacy_consumption_marker_present');
    END IF;

    consumed_now := clock_timestamp();
    UPDATE public.decisions
       SET consumed_at = consumed_now,
           consumption_key = p_consumption_key,
           consumed_action = p_action_name,
           consumed_workspace_id = p_workspace_id,
           consumed_parameter_digest = p_parameter_digest
     WHERE decision_id = p_decision_id
       AND consumed_at IS NULL;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('allowed', FALSE, 'reason', 'decision_consumption_race_lost');
    END IF;

    RETURN jsonb_build_object(
        'allowed', TRUE,
        'replayed', FALSE,
        'reason', 'decision_consumed',
        'decision_id', p_decision_id,
        'consumed_at', consumed_now
    );
END;
$$;

REVOKE ALL ON FUNCTION public.consume_decision_for_action(TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.consume_decision_for_action(TEXT, TEXT, TEXT, TEXT, TEXT)
    TO service_role;

COMMENT ON FUNCTION public.consume_decision_for_action(TEXT, TEXT, TEXT, TEXT, TEXT) IS
    'Atomically consumes an approved Director decision for one exact ActionIntent; only that same intent may replay.';

COMMIT;
