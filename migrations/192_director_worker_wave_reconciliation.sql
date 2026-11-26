-- Bounded recovery for durable Director worker waves.
-- Additive follow-up to migration 191. Never retries adapter execution.
-- Lock order is always mission -> wave -> wave-agent rows.

CREATE OR REPLACE FUNCTION public.claim_director_worker_wave_agent(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_wave_id UUID,
    p_agent_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_wave public.director_worker_waves%ROWTYPE;
    v_agent public.director_worker_wave_agents%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL OR p_mission_id IS NULL OR p_wave_id IS NULL
       OR p_agent_id IS NULL OR length(p_agent_id) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_worker_wave_claim_identity_invalid';
    END IF;

    PERFORM 1 FROM public.director_missions
     WHERE mission_id = p_mission_id AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    SELECT * INTO v_wave FROM public.director_worker_waves
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_not_found';
    END IF;

    IF v_wave.status NOT IN ('admitted', 'running') THEN
        RETURN jsonb_build_object('claimed', FALSE, 'status', v_wave.status);
    END IF;

    -- An expired lease is a hard dispatch barrier. Reconciliation must decide
    -- whether a still-reserved agent is provably not dispatched.
    IF v_wave.lease_expires_at IS NULL OR v_wave.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('claimed', FALSE, 'status', 'lease_expired',
                                  'reconciliation_required', TRUE);
    END IF;

    UPDATE public.director_worker_wave_agents
       SET status = 'dispatching', claimed_at = NOW(), updated_at = NOW()
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND agent_id = p_agent_id AND status = 'reserved'
     RETURNING * INTO v_agent;

    IF NOT FOUND THEN
        SELECT * INTO v_agent FROM public.director_worker_wave_agents
         WHERE wave_id = p_wave_id AND mission_id = p_mission_id
           AND agent_id = p_agent_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_worker_wave_agent_not_found';
        END IF;
        RETURN jsonb_build_object('claimed', FALSE, 'status', v_agent.status,
                                  'attempt_id', v_agent.attempt_id);
    END IF;

    UPDATE public.director_worker_waves
       SET status = 'running', updated_at = NOW(),
           lease_expires_at = NOW() + INTERVAL '3 minutes'
     WHERE wave_id = p_wave_id;

    RETURN jsonb_build_object('claimed', TRUE, 'status', 'dispatching',
                              'attempt_id', v_agent.attempt_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.claim_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT)
    TO service_role;


CREATE OR REPLACE FUNCTION public.reconcile_director_worker_wave(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_wave_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_wave public.director_worker_waves%ROWTYPE;
    v_total INTEGER;
    v_completed INTEGER;
    v_failed INTEGER;
    v_reserved INTEGER;
    v_dispatching INTEGER;
    v_running INTEGER;
    v_unknown INTEGER;
    v_status TEXT;
BEGIN
    IF p_workspace_id IS NULL OR length(p_workspace_id) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(p_mission_id) NOT BETWEEN 1 AND 128
       OR p_wave_id IS NULL THEN
        RAISE EXCEPTION 'director_worker_wave_reconcile_identity_invalid';
    END IF;

    -- Same lock order as admission, claim, finish and finalization.
    PERFORM 1 FROM public.director_missions
     WHERE mission_id = p_mission_id AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    SELECT * INTO v_wave
      FROM public.director_worker_waves
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_not_found';
    END IF;

    -- Idempotent terminal replay: no further mutations.
    IF v_wave.status IN ('completed', 'partial', 'failed') THEN
        RETURN jsonb_build_object('wave_id', p_wave_id, 'status', v_wave.status,
                                  'replayed', TRUE, 'recovery', 'already_terminal');
    END IF;

    IF v_wave.status NOT IN ('admitted', 'running', 'cancel_requested', 'needs_reconciliation') THEN
        RETURN jsonb_build_object('wave_id', p_wave_id, 'status', v_wave.status,
                                  'replayed', FALSE, 'recovery', 'not_reconcilable');
    END IF;

    IF v_wave.lease_expires_at IS NULL OR v_wave.lease_expires_at > NOW() THEN
        RETURN jsonb_build_object('wave_id', p_wave_id, 'status', v_wave.status,
                                  'replayed', FALSE, 'recovery', 'lease_not_expired');
    END IF;

    PERFORM 1 FROM public.director_worker_wave_agents
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
     FOR UPDATE;

    SELECT count(*),
           count(*) FILTER (WHERE status = 'completed'),
           count(*) FILTER (WHERE status = 'failed'),
           count(*) FILTER (WHERE status = 'reserved'),
           count(*) FILTER (WHERE status = 'dispatching'),
           count(*) FILTER (WHERE status = 'running'),
           count(*) FILTER (WHERE status = 'outcome_unknown')
      INTO v_total, v_completed, v_failed, v_reserved,
           v_dispatching, v_running, v_unknown
      FROM public.director_worker_wave_agents
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
     FOR UPDATE;

    IF v_total = 0 THEN
        RAISE EXCEPTION 'director_worker_wave_has_no_agents';
    END IF;

    -- Any possible invocation remains held. A timeout, cancellation request,
    -- or lost acknowledgement is not evidence that an adapter did no work.
    IF v_dispatching > 0 OR v_running > 0 OR v_unknown > 0 THEN
        UPDATE public.director_worker_waves
           SET status = 'needs_reconciliation',
               stop_reason = 'recovery_hold_possible_adapter_invocation',
               updated_at = NOW()
         WHERE wave_id = p_wave_id;
        RETURN jsonb_build_object('wave_id', p_wave_id,
                                  'status', 'needs_reconciliation',
                                  'replayed', FALSE,
                                  'recovery', 'outcome_unknown',
                                  'automatic_retry_permitted', FALSE);
    END IF;

    -- Only reserved rows are proof that those agents were never claimed and
    -- therefore never dispatched by this worker-wave protocol.
    IF v_reserved > 0 THEN
        UPDATE public.director_worker_wave_agents
           SET status = 'not_started',
               stop_reason = 'lease_expired_before_durable_dispatch_claim',
               finished_at = NOW(),
               updated_at = NOW()
         WHERE wave_id = p_wave_id AND mission_id = p_mission_id
           AND status = 'reserved';
    END IF;

    v_status := CASE
        WHEN v_completed = v_total THEN 'completed'
        WHEN v_completed > 0 THEN 'partial'
        ELSE 'failed'
    END;
    UPDATE public.director_worker_waves
       SET status = v_status,
           stop_reason = CASE
               WHEN v_wave.status = 'cancel_requested'
                   THEN 'cancelled_before_dispatch_of_remaining_agents'
               ELSE 'expired_wave_reconciled_without_redispatch'
           END,
           updated_at = NOW(),
           lease_expires_at = NULL
     WHERE wave_id = p_wave_id;

    RETURN jsonb_build_object(
        'wave_id', p_wave_id,
        'status', v_status,
        'replayed', FALSE,
        'recovery', CASE WHEN v_reserved > 0 THEN 'not_dispatched_closed' ELSE 'terminal_closed' END,
        'total_agents', v_total,
        'completed_agents', v_completed,
        'failed_agents', v_failed,
        'not_started_agents', v_reserved,
        'automatic_retry_permitted', FALSE
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.reconcile_director_worker_wave(TEXT, TEXT, UUID)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_director_worker_wave(TEXT, TEXT, UUID)
    TO service_role;
