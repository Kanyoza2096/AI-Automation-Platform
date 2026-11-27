-- Harden terminal worker-agent acknowledgements.
-- Only a claimed agent can finish as completed, failed, or outcome_unknown.
-- "not_started" is reserved exclusively for the lease-expiry reconciliation RPC.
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
    IF p_workspace_id IS NULL OR length(p_workspace_id) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(p_mission_id) NOT BETWEEN 1 AND 128
       OR p_wave_id IS NULL
       OR p_agent_id IS NULL OR length(p_agent_id) NOT BETWEEN 1 AND 128
       OR p_status IS NULL OR p_status NOT IN ('completed', 'failed', 'outcome_unknown')
       OR jsonb_typeof(COALESCE(p_result_summary, '{}'::jsonb)) <> 'object'
       OR (p_stop_reason IS NOT NULL AND length(p_stop_reason) > 500) THEN
        RAISE EXCEPTION 'director_worker_wave_agent_result_invalid';
    END IF;

    -- Preserve the global mission -> wave -> agent lock order. A late
    -- acknowledgement is allowed after lease expiry, but cannot rewrite a
    -- reservation as not_started or overwrite a reconciliation decision.
    PERFORM 1 FROM public.director_missions
     WHERE mission_id = p_mission_id AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_mission_not_found';
    END IF;

    PERFORM 1 FROM public.director_worker_waves
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_worker_wave_not_found';
    END IF;

    UPDATE public.director_worker_wave_agents
       SET status = p_status,
           result_summary = COALESCE(p_result_summary, '{}'::jsonb),
           stop_reason = left(p_stop_reason, 500),
           finished_at = NOW(),
           updated_at = NOW()
     WHERE wave_id = p_wave_id AND mission_id = p_mission_id
       AND agent_id = p_agent_id AND status = 'dispatching'
     RETURNING * INTO v_agent;

    IF NOT FOUND THEN
        SELECT * INTO v_agent
          FROM public.director_worker_wave_agents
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

REVOKE ALL ON FUNCTION public.finish_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT, TEXT, JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.finish_director_worker_wave_agent(TEXT, TEXT, UUID, TEXT, TEXT, JSONB, TEXT)
    TO service_role;
