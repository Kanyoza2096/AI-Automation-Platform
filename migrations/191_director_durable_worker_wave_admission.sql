-- Durable Director worker-wave admission and agent reservation.
-- Draft for review: additive only; do not apply to production until tests and rollout approval.
-- Wave admission is serialized by locking the canonical mission aggregate row.
-- Agent work remains advisory-only and is executed by the existing registered adapters.

CREATE TABLE IF NOT EXISTS public.director_worker_waves (
    wave_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    mission_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 120),
    request_fingerprint TEXT NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    correlation_id TEXT NOT NULL CHECK (length(correlation_id) BETWEEN 1 AND 128),
    status TEXT NOT NULL DEFAULT 'admitted'
        CHECK (status IN ('admitted', 'running', 'partial', 'completed', 'failed',
                          'cancel_requested', 'needs_reconciliation')),
    selected_agent_ids JSONB NOT NULL CHECK (
        jsonb_typeof(selected_agent_ids) = 'array'
        AND jsonb_array_length(selected_agent_ids) BETWEEN 1 AND 4
    ),
    estimated_tokens INTEGER NOT NULL DEFAULT 0 CHECK (estimated_tokens BETWEEN 0 AND 12000),
    result_summary JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(result_summary) = 'object'),
    stop_reason TEXT CHECK (stop_reason IS NULL OR length(stop_reason) <= 500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_expires_at TIMESTAMPTZ DEFAULT (NOW() + INTERVAL '3 minutes'),
    CONSTRAINT director_worker_waves_mission_idempotency_key
        UNIQUE (mission_id, idempotency_key),
    CONSTRAINT director_worker_waves_scope_fk
        FOREIGN KEY (mission_id) REFERENCES public.director_missions(mission_id)
        ON DELETE RESTRICT
);

-- The active-wave unique index is the durable cross-process mission mutex.
CREATE UNIQUE INDEX IF NOT EXISTS director_worker_waves_one_active_per_mission
    ON public.director_worker_waves (mission_id)
    WHERE status IN ('admitted', 'running', 'cancel_requested', 'needs_reconciliation');

CREATE INDEX IF NOT EXISTS director_worker_waves_workspace_timeline
    ON public.director_worker_waves (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_worker_wave_agents (
    wave_id UUID NOT NULL REFERENCES public.director_worker_waves(wave_id) ON DELETE RESTRICT,
    mission_id TEXT NOT NULL REFERENCES public.director_missions(mission_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL CHECK (length(agent_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (length(task_id) BETWEEN 1 AND 128),
    engine_id TEXT NOT NULL CHECK (length(engine_id) BETWEEN 1 AND 100),
    capability TEXT NOT NULL CHECK (length(capability) BETWEEN 1 AND 120),
    objective_sha256 TEXT NOT NULL CHECK (objective_sha256 ~ '^[0-9a-f]{64}$'),
    input_sha256 TEXT NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    estimated_tokens INTEGER NOT NULL CHECK (estimated_tokens BETWEEN 0 AND 12000),
    status TEXT NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'dispatching', 'running', 'completed', 'failed',
                          'outcome_unknown', 'cancelled', 'not_started')),
    attempt_id TEXT NOT NULL CHECK (length(attempt_id) BETWEEN 1 AND 200),
    result_summary JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(result_summary) = 'object'),
    stop_reason TEXT CHECK (stop_reason IS NULL OR length(stop_reason) <= 500),
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (wave_id, agent_id),
    UNIQUE (mission_id, agent_id),
    UNIQUE (attempt_id)
);

ALTER TABLE public.director_worker_waves ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_worker_wave_agents ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_worker_waves FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_worker_wave_agents FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.director_worker_waves TO service_role;
GRANT SELECT ON TABLE public.director_worker_wave_agents TO service_role;

CREATE OR REPLACE FUNCTION public.admit_director_worker_wave(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT,
    p_correlation_id TEXT,
    p_agents JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_worker_waves%ROWTYPE;
    v_wave_id UUID;
    v_agent_count INTEGER;
    v_estimated_tokens INTEGER;
    v_total_agents INTEGER;
    v_active_agents INTEGER;
    v_total_tokens INTEGER;
    v_agent JSONB;
    v_agent_id TEXT;
    v_task_id TEXT;
    v_agent_snapshot JSONB;
BEGIN
    IF p_workspace_id IS NULL OR length(p_workspace_id) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(p_mission_id) NOT BETWEEN 1 AND 128
       OR p_idempotency_key IS NULL OR length(p_idempotency_key) NOT BETWEEN 1 AND 120
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_correlation_id IS NULL OR length(p_correlation_id) NOT BETWEEN 1 AND 128
       OR p_agents IS NULL OR jsonb_typeof(p_agents) <> 'array' THEN
        RAISE EXCEPTION 'director_worker_wave_request_invalid';
    END IF;

    v_agent_count := jsonb_array_length(p_agents);
    IF v_agent_count < 1 OR v_agent_count > 4 THEN
        RAISE EXCEPTION 'director_worker_wave_agent_count_out_of_range';
    END IF;

    -- This row lock serializes wave admissions across all service instances,
    -- including requests that select disjoint agent IDs.
    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    -- Idempotent replay is checked before active-wave rejection.
    SELECT * INTO v_existing
      FROM public.director_worker_waves
     WHERE mission_id = p_mission_id
       AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_existing.request_fingerprint <> p_request_fingerprint THEN
            RAISE EXCEPTION 'director_worker_wave_idempotency_conflict';
        END IF;
        RETURN jsonb_build_object(
            'wave_id', v_existing.wave_id,
            'mission_id', v_existing.mission_id,
            'status', v_existing.status,
            'replayed', TRUE,
            'selected_agent_ids', v_existing.selected_agent_ids
        );
    END IF;

    IF v_mission.status NOT IN ('admitted', 'queued', 'running') THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_accepting_work';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.director_worker_waves
         WHERE mission_id = p_mission_id
           AND status IN ('admitted', 'running', 'cancel_requested', 'needs_reconciliation')
    ) THEN
        RAISE EXCEPTION 'director_worker_wave_already_active';
    END IF;

    IF jsonb_typeof(COALESCE(v_mission.state_snapshot -> 'agents', '{}'::jsonb)) <> 'object' THEN
        RAISE EXCEPTION 'director_worker_wave_agent_snapshot_invalid';
    END IF;

    SELECT count(*),
           count(*) FILTER (WHERE value ->> 'status' IN ('spawned', 'running')),
           COALESCE(sum(CASE
               WHEN (value ->> 'estimated_tokens') ~ '^[0-9]+$'
               THEN (value ->> 'estimated_tokens')::INTEGER ELSE 0 END), 0)
      INTO v_total_agents, v_active_agents, v_total_tokens
      FROM jsonb_each(COALESCE(v_mission.state_snapshot -> 'agents', '{}'::jsonb));

    IF v_total_agents > 8 THEN
        RAISE EXCEPTION 'director_worker_wave_mission_agent_limit_exceeded';
    END IF;
    IF v_active_agents > 4 THEN
        RAISE EXCEPTION 'director_worker_wave_concurrency_limit_exceeded';
    END IF;
    IF v_total_tokens > 12000 THEN
        RAISE EXCEPTION 'director_worker_wave_token_limit_exceeded';
    END IF;

    v_estimated_tokens := 0;
    FOR v_agent IN SELECT value FROM jsonb_array_elements(p_agents)
    LOOP
        IF jsonb_typeof(v_agent) <> 'object'
           OR NOT (v_agent ?& ARRAY['agent_id','task_id','engine_id','capability','objective_sha256','input_sha256','estimated_tokens']) THEN
            RAISE EXCEPTION 'director_worker_wave_agent_contract_invalid';
        END IF;

        v_agent_id := v_agent ->> 'agent_id';
        v_task_id := v_agent ->> 'task_id';

        IF v_agent_id IS NULL OR length(v_agent_id) NOT BETWEEN 1 AND 128
           OR v_task_id IS NULL OR length(v_task_id) NOT BETWEEN 1 AND 128
           OR COALESCE(v_agent ->> 'engine_id', '') = '' OR length(v_agent ->> 'engine_id') > 100
           OR COALESCE(v_agent ->> 'capability', '') = '' OR length(v_agent ->> 'capability') > 120
           OR (v_agent ->> 'objective_sha256') !~ '^[0-9a-f]{64}$'
           OR (v_agent ->> 'input_sha256') !~ '^[0-9a-f]{64}$'
           OR (v_agent ->> 'estimated_tokens') !~ '^[0-9]+$'
           OR (v_agent ->> 'estimated_tokens')::INTEGER NOT BETWEEN 0 AND 3000 THEN
            RAISE EXCEPTION 'director_worker_wave_agent_contract_invalid';
        END IF;

        IF NOT (v_mission.task_ids @> jsonb_build_array(v_task_id)) THEN
            RAISE EXCEPTION 'director_worker_wave_agent_task_out_of_scope';
        END IF;

        v_agent_snapshot := v_mission.state_snapshot -> 'agents' -> v_agent_id;
        IF v_agent_snapshot IS NULL
           OR v_agent_snapshot ->> 'status' <> 'spawned'
           OR v_agent_snapshot ->> 'task_id' IS DISTINCT FROM v_task_id
           OR v_agent_snapshot ->> 'engine_id' IS DISTINCT FROM (v_agent ->> 'engine_id')
           OR v_agent_snapshot ->> 'capability' IS DISTINCT FROM (v_agent ->> 'capability') THEN
            RAISE EXCEPTION 'director_worker_wave_requires_persisted_spawned_agent';
        END IF;

        IF COALESCE((v_agent_snapshot ->> 'estimated_tokens')::INTEGER, 0)
           <> (v_agent ->> 'estimated_tokens')::INTEGER THEN
            RAISE EXCEPTION 'director_worker_wave_agent_token_reservation_mismatch';
        END IF;

        IF EXISTS (
            SELECT 1 FROM public.director_worker_wave_agents
             WHERE mission_id = p_mission_id AND agent_id = v_agent_id
        ) THEN
            RAISE EXCEPTION 'director_worker_wave_agent_already_reserved';
        END IF;

        v_estimated_tokens := v_estimated_tokens + (v_agent ->> 'estimated_tokens')::INTEGER;
    END LOOP;

    -- Three active specialists maximum per mission task.
    IF EXISTS (
        SELECT 1
          FROM jsonb_array_elements(p_agents) chosen
          JOIN LATERAL (
              SELECT count(*) AS active_count
                FROM jsonb_each(COALESCE(v_mission.state_snapshot -> 'agents', '{}'::jsonb)) existing
               WHERE existing.value ->> 'task_id' = chosen.value ->> 'task_id'
                 AND existing.value ->> 'status' IN ('spawned', 'running')
          ) counts ON TRUE
         WHERE counts.active_count > 3
    ) THEN
        RAISE EXCEPTION 'director_worker_wave_task_concurrency_limit_exceeded';
    END IF;

    IF v_total_tokens > 12000 THEN
        RAISE EXCEPTION 'director_worker_wave_total_token_limit_exceeded';
    END IF;

    INSERT INTO public.director_worker_waves (
        mission_id, workspace_id, idempotency_key, request_fingerprint,
        correlation_id, selected_agent_ids, estimated_tokens, status
    )
    VALUES (
        p_mission_id, p_workspace_id, p_idempotency_key, p_request_fingerprint,
        p_correlation_id,
        (SELECT jsonb_agg(value ->> 'agent_id' ORDER BY value ->> 'agent_id')
           FROM jsonb_array_elements(p_agents)),
        v_estimated_tokens, 'admitted'
    )
    RETURNING wave_id INTO v_wave_id;

    INSERT INTO public.director_worker_wave_agents (
        wave_id, mission_id, agent_id, task_id, engine_id, capability, objective_sha256,
        input_sha256, estimated_tokens, attempt_id, status
    )
    SELECT
        v_wave_id, p_mission_id, value ->> 'agent_id', value ->> 'task_id',
        value ->> 'engine_id', value ->> 'capability',
        value ->> 'objective_sha256', value ->> 'input_sha256',
        (value ->> 'estimated_tokens')::INTEGER,
        v_wave_id::TEXT || ':' || (value ->> 'agent_id'),
        'reserved'
      FROM jsonb_array_elements(p_agents);

    RETURN jsonb_build_object(
        'wave_id', v_wave_id,
        'mission_id', p_mission_id,
        'status', 'admitted',
        'replayed', FALSE,
        'selected_agent_ids', (SELECT jsonb_agg(value ->> 'agent_id' ORDER BY value ->> 'agent_id')
                                 FROM jsonb_array_elements(p_agents))
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.admit_director_worker_wave(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.admit_director_worker_wave(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB)
    TO service_role;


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

CREATE OR REPLACE FUNCTION public.finish_director_worker_wave_agent(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_wave_id UUID,
    p_agent_id TEXT,
    p_status TEXT,
    p_result_summary JSONB DEFAULT '{}'::jsonb,
    p_stop_reason TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_agent public.director_worker_wave_agents%ROWTYPE;
BEGIN
    IF p_status NOT IN ('completed', 'failed', 'outcome_unknown', 'not_started')
       OR jsonb_typeof(COALESCE(p_result_summary, '{}'::jsonb)) <> 'object'
       OR (p_stop_reason IS NOT NULL AND length(p_stop_reason) > 500) THEN
        RAISE EXCEPTION 'director_worker_wave_agent_result_invalid';
    END IF;

    -- Lock the canonical mission first to preserve the admission/claim lock order.
    PERFORM 1 FROM public.director_missions
     WHERE mission_id = p_mission_id AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    UPDATE public.director_worker_wave_agents
       SET status = p_status, result_summary = COALESCE(p_result_summary, '{}'::jsonb),
           stop_reason = left(p_stop_reason, 500),
           finished_at = NOW(), updated_at = NOW()
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND agent_id = p_agent_id AND status = 'dispatching'
     RETURNING * INTO v_agent;

    IF NOT FOUND THEN
        SELECT * INTO v_agent FROM public.director_worker_wave_agents
         WHERE wave_id = p_wave_id AND mission_id = p_mission_id
           AND agent_id = p_agent_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_worker_wave_agent_not_found';
        END IF;
        RETURN jsonb_build_object('updated', FALSE, 'status', v_agent.status);
    END IF;

    RETURN jsonb_build_object('updated', TRUE, 'status', v_agent.status);
END;
$function$;

CREATE OR REPLACE FUNCTION public.finalize_director_worker_wave(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_wave_id UUID,
    p_result_summary JSONB DEFAULT '{}'::jsonb,
    p_stop_reason TEXT DEFAULT NULL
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
    v_unknown INTEGER;
    v_pending INTEGER;
    v_status TEXT;
BEGIN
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

    SELECT count(*),
           count(*) FILTER (WHERE status = 'completed'),
           count(*) FILTER (WHERE status = 'failed'),
           count(*) FILTER (WHERE status = 'outcome_unknown'),
           count(*) FILTER (WHERE status IN ('reserved', 'dispatching', 'running'))
      INTO v_total, v_completed, v_failed, v_unknown, v_pending
      FROM public.director_worker_wave_agents
     WHERE wave_id = p_wave_id;

    IF v_pending > 0 THEN
        v_status := 'running';
    ELSIF v_unknown > 0 THEN
        v_status := 'needs_reconciliation';
    ELSIF v_completed = v_total THEN
        v_status := 'completed';
    ELSIF v_completed > 0 THEN
        v_status := 'partial';
    ELSE
        v_status := 'failed';
    END IF;

    UPDATE public.director_worker_waves
       SET status = v_status,
           result_summary = COALESCE(p_result_summary, '{}'::jsonb),
           stop_reason = left(p_stop_reason, 500),
           updated_at = NOW(),
           lease_expires_at = CASE WHEN v_status IN ('completed', 'partial', 'failed')
                                   THEN NULL ELSE NOW() END
     WHERE wave_id = p_wave_id;

    RETURN jsonb_build_object('wave_id', p_wave_id, 'status', v_status,
                              'total_agents', v_total, 'completed_agents', v_completed,
                              'failed_agents', v_failed, 'unknown_agents', v_unknown,
                              'pending_agents', v_pending);
END;
$function$;

REVOKE ALL ON FUNCTION public.claim_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.finish_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT, TEXT, JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.finalize_director_worker_wave(TEXT, TEXT, UUID, JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.finish_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT, TEXT, JSONB, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.finalize_director_worker_wave(TEXT, TEXT, UUID, JSONB, TEXT) TO service_role;
