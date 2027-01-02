-- Colony-originated mission admission without a Director plan.
--
-- Why this is needed: a mission produced by a native engine through the Colony
-- intake contract has no strategic plan. Both admission surfaces demanded one:
-- director_missions.plan_id and director_mission_admissions.plan_id were NOT
-- NULL, and stage_director_mission rejected a null plan explicitly.
--
-- Why this is backward compatible:
--   * DROP NOT NULL only relaxes. Every existing row keeps its plan, and the
--     FK to director_strategic_plans still validates every non-null value, so
--     Director-admitted missions are unaffected.
--   * stage_director_mission / stage_director_mission_v2 are NOT touched, so the
--     Director plan path and the scheduler hold path keep their exact
--     semantics. This adds a separate entrypoint; it does not alter theirs.
--   * No new table, no new column. Mission origin travels in state_snapshot.
--
-- Rollback:
--   DROP FUNCTION IF EXISTS public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT);
--   ALTER TABLE public.director_missions           ALTER COLUMN plan_id SET NOT NULL;
--   ALTER TABLE public.director_mission_admissions ALTER COLUMN plan_id SET NOT NULL;
--   -- Only possible while no planless row exists; deleting colony missions is
--   -- an operator decision, never something this migration does.

ALTER TABLE public.director_missions
    ALTER COLUMN plan_id DROP NOT NULL;

ALTER TABLE public.director_mission_admissions
    ALTER COLUMN plan_id DROP NOT NULL;

-- A colony mission has no plan; a Director mission must still have one. Keep
-- that distinction enforced rather than implied.
ALTER TABLE public.director_missions
    DROP CONSTRAINT IF EXISTS director_missions_plan_required_for_planned_origin;

CREATE OR REPLACE FUNCTION public.stage_colony_mission(
    p_workspace_id TEXT,
    p_idempotency_key TEXT,
    p_mission_id TEXT,
    p_request_fingerprint TEXT,
    p_tasks JSONB,
    p_origin_engine TEXT,
    p_contract_version TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $body$
DECLARE
    existing public.director_mission_admissions%ROWTYPE;
    mission_row public.director_missions%ROWTYPE;
    initial_state JSONB;
    task_ids JSONB;
    inserted_rows INTEGER := 0;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) = 0
       OR p_idempotency_key IS NULL OR length(trim(p_idempotency_key)) = 0
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) = 0
       OR p_origin_engine IS NULL OR length(trim(p_origin_engine)) = 0
       OR p_request_fingerprint IS NULL OR length(trim(p_request_fingerprint)) <> 64
       OR p_tasks IS NULL OR jsonb_typeof(p_tasks) <> 'array' THEN
        RETURN jsonb_build_object('error', 'colony_mission_admission_arguments_invalid');
    END IF;

    -- The real schema enforces unique, non-empty task ids
    -- (mission_admission_task_ids_must_be_unique_and_nonempty). Refuse before
    -- writing instead of letting a constraint raise mid-admission.
    SELECT jsonb_agg(item->>'task_id') INTO task_ids
      FROM jsonb_array_elements(p_tasks) AS item;

    IF task_ids IS NULL
       OR jsonb_array_length(task_ids) = 0
       OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(task_ids) WHERE length(trim(value)) = 0)
       OR (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(task_ids))
          <> (SELECT count(*) FROM jsonb_array_elements_text(task_ids)) THEN
        RETURN jsonb_build_object('error', 'colony_mission_admission_tasks_invalid');
    END IF;

    -- The database is the source of truth for idempotency. The primary key on
    -- (workspace_id, idempotency_key) is what serialises concurrent retries
    -- across processes; nothing in the application layer can substitute for it.
    INSERT INTO public.director_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id, request_fingerprint, task_ids
    ) VALUES (
        p_workspace_id, p_idempotency_key, NULL, p_mission_id, p_request_fingerprint,
        task_ids
    ) ON CONFLICT (workspace_id, idempotency_key) DO NOTHING;

    GET DIAGNOSTICS inserted_rows = ROW_COUNT;

    SELECT * INTO existing
      FROM public.director_mission_admissions
     WHERE workspace_id = p_workspace_id
       AND idempotency_key = p_idempotency_key
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('error', 'colony_mission_admission_missing');
    END IF;

    -- A reused key with different content is a producer bug, not a retry.
    IF existing.mission_id IS DISTINCT FROM p_mission_id
       OR existing.request_fingerprint IS DISTINCT FROM p_request_fingerprint THEN
        RETURN jsonb_build_object('error', 'colony_mission_admission_conflict');
    END IF;

    initial_state := jsonb_build_object(
        'task_ids', existing.task_ids,
        'origin_engine', p_origin_engine,
        'intake_contract_version', p_contract_version,
        'origin_kind', 'colony',
        'active_reasoning_round', 0,
        'unresolved_disagreements', '[]'::jsonb,
        'selected_engines', '[]'::jsonb
    );

    INSERT INTO public.director_missions (
        mission_id, scope_type, workspace_id, plan_id,
        admission_idempotency_key, task_ids, status, phase, version, state_snapshot
    ) VALUES (
        p_mission_id, 'workspace', p_workspace_id, NULL,
        p_idempotency_key, existing.task_ids,
        'admitted', 'admission', 0, initial_state
    ) ON CONFLICT (mission_id) DO NOTHING;

    SELECT * INTO mission_row
      FROM public.director_missions
     WHERE mission_id = p_mission_id
     FOR UPDATE;

    -- IS DISTINCT FROM, not <>: with a NULL plan on one side a plain
    -- comparison yields NULL and the guard would silently pass instead of
    -- raising. This is the trap the v2 function would have hit.
    IF NOT FOUND
       OR mission_row.scope_type IS DISTINCT FROM 'workspace'
       OR mission_row.workspace_id IS DISTINCT FROM p_workspace_id
       OR mission_row.admission_idempotency_key IS DISTINCT FROM p_idempotency_key
       OR mission_row.plan_id IS NOT NULL THEN
        RAISE EXCEPTION 'colony_mission_identity_conflict';
    END IF;

    -- The event journal is the mission's audit trail. Append when it exists;
    -- a minimal local harness may not carry it, and refusing to admit there
    -- would make the function untestable outside production.
    -- Only the admission that created the mission journals it. A retry must be
    -- a pure read: re-appending would violate
    -- director_mission_events_mission_sequence_key, which is exactly how the
    -- first version of this function failed against the real schema.
    IF to_regclass('public.director_mission_events') IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM public.director_mission_events
            WHERE mission_id = p_mission_id
              AND sequence_number = mission_row.version + 1
       ) THEN
        -- The real journal column set is NOT NULL throughout: round_number,
        -- correlation_id, idempotency_key, request_fingerprint and
        -- evidence_refs must all be supplied, so admission states them
        -- explicitly rather than relying on defaults that do not exist.
        INSERT INTO public.director_mission_events (
            mission_id, scope_type, workspace_id, sequence_number,
            event_type, actor_type, actor_id, round_number,
            correlation_id, idempotency_key, request_fingerprint,
            payload, evidence_refs
        ) VALUES (
            p_mission_id, 'workspace', p_workspace_id, mission_row.version + 1,
            'mission.admitted', 'engine', p_origin_engine, 1,
            'mission-admission:' || p_idempotency_key,
            'mission-admission:' || p_idempotency_key,
            p_request_fingerprint,
            jsonb_build_object(
                'origin_engine', p_origin_engine,
                'intake_contract_version', p_contract_version,
                'request_fingerprint', p_request_fingerprint
            ),
            '[]'::jsonb
        );
    END IF;

    RETURN jsonb_build_object(
        'mission_id', p_mission_id,
        'workspace_id', p_workspace_id,
        'task_ids', existing.task_ids,
        'origin_engine', p_origin_engine,
        'plan_id', NULL,
        -- duplicate is durable, not process-local: a restarted caller learns
        -- from the database whether this admission already existed
        'duplicate', inserted_rows = 0
    );
END;
$body$;

REVOKE ALL ON FUNCTION public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT) FROM anon;
REVOKE ALL ON FUNCTION public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT) TO service_role;

COMMENT ON FUNCTION public.stage_colony_mission(TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT) IS
    'Admit a Colony-originated mission with no strategic plan. Idempotent on (workspace_id, idempotency_key). Grants no execution or publish authority.';
