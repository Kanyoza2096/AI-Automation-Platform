-- Audited, operator-requested reconciliation for durable Director worker waves.
-- The worker-wave decision and the append-only mission journal event commit
-- in the same transaction. This function never retries adapter work.

CREATE OR REPLACE FUNCTION public.reconcile_director_worker_wave_audited(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_wave_id UUID,
    p_expected_version BIGINT,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT,
    p_actor_id TEXT,
    p_correlation_id TEXT,
    p_reason TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_wave public.director_worker_waves%ROWTYPE;
    v_existing public.director_mission_events%ROWTYPE;
    v_total INTEGER;
    v_completed INTEGER;
    v_failed INTEGER;
    v_reserved INTEGER;
    v_dispatching INTEGER;
    v_running INTEGER;
    v_unknown INTEGER;
    v_status TEXT;
    v_recovery TEXT;
    v_stop_reason TEXT;
    v_payload JSONB;
    v_event_id TEXT;
    v_next_version BIGINT;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_wave_id IS NULL
       OR p_expected_version IS NULL OR p_expected_version < 0
       OR p_idempotency_key IS NULL OR length(p_idempotency_key) NOT BETWEEN 1 AND 160
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_actor_id IS NULL OR length(trim(p_actor_id)) NOT BETWEEN 1 AND 128
       OR p_correlation_id IS NULL OR length(trim(p_correlation_id)) NOT BETWEEN 1 AND 128
       OR p_reason IS NULL OR length(trim(p_reason)) NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'director_worker_wave_audited_reconciliation_request_invalid';
    END IF;

    -- Preserve the global lock order: mission -> wave -> wave agents.
    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    SELECT * INTO v_wave
      FROM public.director_worker_waves
     WHERE wave_id = p_wave_id
       AND mission_id = p_mission_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_not_found';
    END IF;

    -- Idempotent replay is checked before the expected-version guard. A lost
    -- HTTP/RPC acknowledgement can therefore be safely retried without
    -- appending a second operator decision or re-running any work.
    SELECT * INTO v_existing
      FROM public.director_mission_events
     WHERE mission_id = p_mission_id
       AND idempotency_key = p_idempotency_key;
    IF FOUND THEN
        IF v_existing.request_fingerprint <> p_request_fingerprint
           OR v_existing.event_type <> 'worker_wave.reconciliation.requested'
           OR v_existing.payload ->> 'wave_id' <> p_wave_id::TEXT THEN
            RAISE EXCEPTION 'director_worker_wave_reconciliation_idempotency_conflict';
        END IF;
        RETURN COALESCE(v_existing.payload, '{}'::jsonb) || jsonb_build_object(
            'event_id', v_existing.event_id,
            'wave_id', p_wave_id,
            'status', v_wave.status,
            'mission_version', v_mission.version,
            'replayed', TRUE
        );
    END IF;

    IF v_mission.version <> p_expected_version THEN
        RETURN jsonb_build_object(
            'error', 'director_worker_wave_mission_version_conflict',
            'expected_version', p_expected_version,
            'current_version', v_mission.version
        );
    END IF;

    IF v_mission.status IN ('completed', 'partial', 'failed', 'cancelled') THEN
        RAISE EXCEPTION 'director_worker_wave_mission_terminal';
    END IF;

    IF v_wave.status NOT IN ('admitted', 'running', 'cancel_requested', 'needs_reconciliation') THEN
        RAISE EXCEPTION 'director_worker_wave_not_reconcilable';
    END IF;

    IF v_wave.lease_expires_at IS NULL OR v_wave.lease_expires_at > NOW() THEN
        RETURN jsonb_build_object(
            'wave_id', p_wave_id,
            'status', v_wave.status,
            'recovery', 'lease_not_expired',
            'automatic_retry_permitted', FALSE,
            'replayed', FALSE,
            'mission_version', v_mission.version
        );
    END IF;

    PERFORM 1
      FROM public.director_worker_wave_agents
     WHERE wave_id = p_wave_id
       AND mission_id = p_mission_id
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
     WHERE wave_id = p_wave_id
       AND mission_id = p_mission_id;

    IF v_total = 0 THEN
        RAISE EXCEPTION 'director_worker_wave_has_no_agents';
    END IF;

    -- Any claimed or possibly invoked adapter remains held for manual review.
    -- A lost acknowledgement is not evidence that an invocation did not occur.
    IF v_dispatching > 0 OR v_running > 0 OR v_unknown > 0 THEN
        v_status := 'needs_reconciliation';
        v_recovery := 'outcome_unknown';
        v_stop_reason := 'recovery_hold_possible_adapter_invocation';
    ELSE
        v_status := CASE
            WHEN v_completed = v_total THEN 'completed'
            WHEN v_completed > 0 THEN 'partial'
            ELSE 'failed'
        END;
        v_recovery := CASE
            WHEN v_reserved > 0 THEN 'not_dispatched_closed'
            ELSE 'terminal_closed'
        END;
        v_stop_reason := CASE
            WHEN v_wave.status = 'cancel_requested'
                THEN 'cancelled_before_dispatch_of_remaining_agents'
            ELSE 'expired_wave_reconciled_without_redispatch'
        END;
    END IF;

    v_payload := jsonb_build_object(
        'wave_id', p_wave_id,
        'status', v_status,
        'recovery', v_recovery,
        'reason', left(trim(p_reason), 1000),
        'automatic_retry_permitted', FALSE,
        'counts', jsonb_build_object(
            'total', v_total,
            'completed', v_completed,
            'failed', v_failed,
            'reserved', v_reserved,
            'dispatching', v_dispatching,
            'running', v_running,
            'outcome_unknown', v_unknown
        )
    );

    -- Append the narrowly defined operator decision directly to the
    -- append-only mission journal. The surrounding function transaction makes
    -- this insert, mission version change, and any wave mutation atomic.
    v_next_version := v_mission.version + 1;
    INSERT INTO public.director_mission_events (
        mission_id, scope_type, workspace_id, sequence_number, event_type,
        actor_type, actor_id, recipient_type, recipient_id, task_id,
        message_id, thread_id, round_number, correlation_id, idempotency_key,
        request_fingerprint, payload, evidence_refs
    ) VALUES (
        p_mission_id, 'workspace', p_workspace_id, v_next_version,
        'worker_wave.reconciliation.requested', 'operator', p_actor_id,
        NULL, NULL, NULL, NULL, NULL, 0, p_correlation_id,
        p_idempotency_key, p_request_fingerprint, v_payload, '[]'::jsonb
    ) RETURNING event_id INTO v_event_id;

    UPDATE public.director_missions
       SET version = v_next_version,
           phase = 'recovery',
           state_snapshot = v_mission.state_snapshot,
           updated_at = NOW()
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
       AND version = p_expected_version;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_version_changed_during_reconciliation';
    END IF;

    IF v_recovery <> 'outcome_unknown' AND v_reserved > 0 THEN
        UPDATE public.director_worker_wave_agents
           SET status = 'not_started',
               stop_reason = 'lease_expired_before_durable_dispatch_claim',
               finished_at = NOW(),
               updated_at = NOW()
         WHERE wave_id = p_wave_id
           AND mission_id = p_mission_id
           AND status = 'reserved';
    END IF;

    UPDATE public.director_worker_waves
       SET status = v_status,
           stop_reason = v_stop_reason,
           updated_at = NOW(),
           lease_expires_at = CASE
               WHEN v_status = 'needs_reconciliation' THEN lease_expires_at
               ELSE NULL
           END
     WHERE wave_id = p_wave_id
       AND mission_id = p_mission_id;

    RETURN v_payload || jsonb_build_object(
        'event_id', v_event_id,
        'mission_version', v_next_version,
        'replayed', FALSE
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.reconcile_director_worker_wave_audited(
    TEXT, TEXT, UUID, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reconcile_director_worker_wave_audited(
    TEXT, TEXT, UUID, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO service_role;
