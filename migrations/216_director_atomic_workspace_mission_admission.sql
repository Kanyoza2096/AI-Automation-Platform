-- Atomic conversion of an eligible workspace proposal into a tenant plan,
-- SQL token bounds are explicit comparisons to keep PostgreSQL parsing unambiguous.
-- admission receipt, canonical planned tasks, mission aggregate and first journal event.
-- This path is separate from the legacy strategic-plan approval ledger.
BEGIN;

ALTER TABLE public.director_missions
    ALTER COLUMN plan_id DROP NOT NULL;

ALTER TABLE public.director_scheduled_mission_proposals
    DROP CONSTRAINT IF EXISTS director_scheduled_mission_proposals_status_check;
ALTER TABLE public.director_scheduled_mission_proposals
    ADD CONSTRAINT director_scheduled_mission_proposals_status_check
    CHECK (status IN ('review_required', 'blocked', 'admitted'));

CREATE OR REPLACE FUNCTION public.guard_director_mission_state_update()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $body$
BEGIN
    IF NEW.mission_id IS DISTINCT FROM OLD.mission_id
       OR NEW.scope_type IS DISTINCT FROM OLD.scope_type
       OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.plan_id IS DISTINCT FROM OLD.plan_id
       OR NEW.admission_idempotency_key IS DISTINCT FROM OLD.admission_idempotency_key
       OR NEW.workspace_plan_id IS DISTINCT FROM OLD.workspace_plan_id
       OR NEW.workspace_admission_idempotency_key IS DISTINCT FROM OLD.workspace_admission_idempotency_key
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'director_mission_identity_is_immutable';
    END IF;
    IF NEW.version <> OLD.version + 1 THEN
        RAISE EXCEPTION 'director_mission_state_requires_next_version';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.director_mission_events
         WHERE mission_id = NEW.mission_id
           AND sequence_number = NEW.version
    ) THEN
        RAISE EXCEPTION 'director_mission_state_requires_matching_event';
    END IF;
    RETURN NEW;
END;
$body$;

CREATE OR REPLACE FUNCTION public.persist_director_workspace_mission_admission(
    p_workspace_id TEXT,
    p_proposal_id TEXT,
    p_policy_revision BIGINT,
    p_plan JSONB
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_proposal public.director_scheduled_mission_proposals%ROWTYPE;
    v_policy public.director_workspace_admission_policies%ROWTYPE;
    v_existing public.director_workspace_mission_admissions%ROWTYPE;
    v_workspace TEXT;
    v_proposal_id TEXT;
    v_request_id TEXT;
    v_brand_id TEXT;
    v_mission_id TEXT;
    v_plan_id TEXT;
    v_admission_key TEXT;
    v_request_fingerprint TEXT;
    v_plan_fingerprint TEXT;
    v_tasks JSONB;
    v_task JSONB;
    v_dep TEXT;
    v_task_id TEXT;
    v_canonical_id TEXT;
    v_engine TEXT;
    v_capability TEXT;
    v_tokens BIGINT := 0;
    v_task_count INTEGER;
    v_ids JSONB := '[]'::jsonb;
    v_id_map JSONB := '{}'::jsonb;
    v_task_rows JSONB := '[]'::jsonb;
    v_payload JSONB;
    v_state JSONB;
    v_event JSONB;
    v_result JSONB;
    v_now TIMESTAMPTZ := clock_timestamp();
BEGIN
    v_workspace := NULLIF(btrim(p_workspace_id), '');
    v_proposal_id := NULLIF(btrim(p_proposal_id), '');
    IF v_workspace IS NULL OR length(v_workspace) > 128
       OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_proposal_id IS NULL OR length(v_proposal_id) > 128
       OR p_policy_revision IS NULL OR p_policy_revision < 1
       OR jsonb_typeof(p_plan) IS DISTINCT FROM 'object'
       OR p_plan->>'schema_version' IS DISTINCT FROM 'kdo.director.workspace-mission-plan.v1'
       OR p_plan->>'workspace_id' IS DISTINCT FROM v_workspace
       OR p_plan->>'proposal_id' IS DISTINCT FROM v_proposal_id
       OR p_plan->>'status' IS DISTINCT FROM 'admitted_pending_runtime_authority'
       OR p_plan->>'execution_started' IS DISTINCT FROM 'false'
       OR p_plan->>'agents_spawned' IS DISTINCT FROM 'false'
       OR p_plan->>'external_actions_authorized' IS DISTINCT FROM 'false'
       OR p_plan->>'plan_fingerprint' !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_admission_input_invalid');
    END IF;

    SELECT * INTO v_proposal
      FROM public.director_scheduled_mission_proposals
     WHERE workspace_id = v_workspace
       AND proposal_id = v_proposal_id
     FOR UPDATE;
    IF NOT FOUND OR v_proposal.status <> 'review_required'
       OR v_proposal.payload->>'workspace_id' IS DISTINCT FROM v_workspace
       OR v_proposal.payload->>'proposal_id' IS DISTINCT FROM v_proposal_id
       OR v_proposal.payload->>'authority' IS DISTINCT FROM 'none'
       OR v_proposal.payload->>'advisory_only' IS DISTINCT FROM 'true'
       OR v_proposal.payload->>'mission_admitted' IS DISTINCT FROM 'false'
       OR v_proposal.payload->>'execution_started' IS DISTINCT FROM 'false'
       OR v_proposal.payload->>'external_actions_authorized' IS DISTINCT FROM 'false' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_proposal_not_admissible');
    END IF;

    SELECT * INTO v_policy
      FROM public.director_workspace_admission_policies
     WHERE workspace_id = v_workspace
     FOR SHARE;
    IF NOT FOUND OR v_policy.revision <> p_policy_revision
       OR v_policy.policy->>'enabled' IS DISTINCT FROM 'true'
       OR NOT (v_policy.policy->'auto_admit_actions' ? 'scheduled_content_research')
       OR v_policy.policy->'approval_modes'->>'scheduled_content_research' IS DISTINCT FROM 'none' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_admission_policy_not_current_or_not_authorised');
    END IF;

    v_request_id := v_proposal.request_id;
    v_brand_id := v_proposal.brand_id;
    v_request_fingerprint := v_proposal.request_fingerprint;
    v_mission_id := NULLIF(btrim(p_plan->>'mission_id'), '');
    v_plan_fingerprint := p_plan->>'plan_fingerprint';
    v_tasks := p_plan->'tasks';
    IF p_plan->'admission_decision'->>'decision' IS DISTINCT FROM 'auto_admit'
       OR p_plan->'admission_decision'->>'automatic_admission' IS DISTINCT FROM 'true'
       OR p_plan->'admission_decision'->>'approval_mode' IS DISTINCT FROM 'none'
       OR p_plan->'admission_decision'->>'execution_authority_granted' IS DISTINCT FROM 'false'
       OR p_plan->'admission_decision'->>'external_action_authority_granted' IS DISTINCT FROM 'false' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_admission_decision_invalid');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
         WHERE b.id::text = v_brand_id
           AND b.workspace_id::text = v_workspace
           AND lower(COALESCE(b.status, '')) = 'active'
    ) THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_brand_not_active');
    END IF;
    IF v_mission_id IS NULL OR length(v_mission_id) > 128
       OR p_plan->>'request_id' IS DISTINCT FROM v_request_id
       OR p_plan->>'brand_id' IS DISTINCT FROM v_brand_id
       OR jsonb_typeof(v_tasks) IS DISTINCT FROM 'array' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_plan_identity_invalid');
    END IF;

    v_task_count := jsonb_array_length(v_tasks);
    IF v_task_count < 1 OR v_task_count > LEAST(12, COALESCE((v_policy.policy->>'max_tasks')::INTEGER, 0)) THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_limit_exceeded');
    END IF;

    v_plan_id := 'wplan_' || md5(v_workspace || '|' || v_proposal_id);
    v_admission_key := 'wadmit_' || md5(v_workspace || '|' || v_proposal_id);

    SELECT * INTO v_existing
      FROM public.director_workspace_mission_admissions
     WHERE workspace_id = v_workspace
       AND idempotency_key = v_admission_key
     FOR UPDATE;
    IF FOUND THEN
        IF v_existing.proposal_id <> v_proposal_id
           OR v_existing.request_fingerprint <> v_request_fingerprint
           OR v_existing.mission_id <> v_mission_id THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_idempotency_conflict');
        END IF;
        RETURN jsonb_build_object(
            'persisted', true, 'replayed', true,
            'workspace_id', v_workspace, 'mission_id', v_existing.mission_id,
            'plan_id', v_existing.plan_id, 'task_ids', v_existing.task_ids,
            'admission_idempotency_key', v_existing.idempotency_key,
            'execution_authority_granted', false,
            'external_action_authority_granted', false
        );
    END IF;

    -- First pass: validate task identity and derive deterministic canonical IDs.
    FOR v_task IN SELECT value FROM jsonb_array_elements(v_tasks)
    LOOP
        v_task_id := NULLIF(btrim(v_task->>'task_id'), '');
        v_engine := NULLIF(btrim(v_task->>'engine_id'), '');
        v_capability := NULLIF(btrim(v_task->>'capability'), '');
        IF NOT EXISTS (
            SELECT 1
              FROM jsonb_array_elements(COALESCE(v_proposal.payload->'tasks', '[]'::jsonb)) proposed(value)
             WHERE proposed.value->>'task_id' = v_task_id
               AND proposed.value->>'engine_id' = v_engine
               AND proposed.value->>'capability' = v_capability
               AND proposed.value->>'estimated_tokens' = v_task->>'estimated_tokens'
               AND COALESCE(proposed.value->'depends_on', '[]'::jsonb)
                   = COALESCE(v_task->'depends_on', '[]'::jsonb)
        ) THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_not_in_proposal');
        END IF;
        IF v_task_id IS NULL OR length(v_task_id) > 128
           OR v_id_map ? v_task_id
           OR v_engine IS NULL OR v_capability IS NULL
           OR jsonb_typeof(v_task->'allowed_specialists') IS DISTINCT FROM 'array'
           OR jsonb_array_length(v_task->'allowed_specialists') <> 1
           OR v_task->'allowed_specialists'->0->>'engine_id' IS DISTINCT FROM v_engine
           OR v_task->'allowed_specialists'->0->>'capability' IS DISTINCT FROM v_capability
           OR jsonb_typeof(COALESCE(v_task->'depends_on', '[]'::jsonb)) IS DISTINCT FROM 'array'
           OR jsonb_typeof(COALESCE(v_task->'acceptance_criteria', '[]'::jsonb)) IS DISTINCT FROM 'array'
           OR (v_task->>'estimated_tokens') !~ '^[0-9]+$'
           OR (v_task->>'estimated_tokens')::INTEGER < 100
           OR (v_task->>'estimated_tokens')::INTEGER > 3000 THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_contract_invalid');
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(v_policy.policy->'allowed_specialists') s(value)
             WHERE s.value->>'engine_id' = v_engine
               AND s.value->>'capability' = v_capability
        ) THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_specialist_not_authorised');
        END IF;
        v_tokens := v_tokens + (v_task->>'estimated_tokens')::BIGINT;
        v_canonical_id := 'task_' || md5(v_workspace || '|' || v_mission_id || '|' || v_task_id);
        v_id_map := v_id_map || jsonb_build_object(v_task_id, v_canonical_id);
    END LOOP;

    IF (SELECT count(*) FROM jsonb_array_elements(COALESCE(v_proposal.payload->'tasks', '[]'::jsonb)))
       <> v_task_count THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_set_mismatch');
    END IF;
    IF v_tokens > COALESCE((v_policy.policy->>'max_estimated_tokens')::BIGINT, 0) THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_token_budget_exceeded');
    END IF;

    -- Second pass: construct canonical task payloads with dependency IDs remapped.
    FOR v_task IN SELECT value FROM jsonb_array_elements(v_tasks)
    LOOP
        v_task_id := v_task->>'task_id';
        v_canonical_id := v_id_map->>v_task_id;
        IF EXISTS (
            SELECT 1 FROM jsonb_array_elements_text(COALESCE(v_task->'depends_on', '[]'::jsonb)) d(value)
             WHERE NOT (v_id_map ? d.value) OR d.value = v_task_id
        ) THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_dependency_invalid');
        END IF;
        v_payload := jsonb_build_object(
            'id', v_canonical_id,
            'workspace_id', v_workspace,
            'scope_type', 'workspace',
            'mission_id', v_mission_id,
            'brand_id', v_brand_id,
            'status', 'planned',
            'title', left(COALESCE(v_task->>'title', ''), 160),
            'description', left(COALESCE(v_task->>'description', ''), 1200),
            'engine_id', v_task->>'engine_id',
            'capability', v_task->>'capability',
            'estimated_tokens', (v_task->>'estimated_tokens')::INTEGER,
            'allowed_specialists', v_task->'allowed_specialists',
            'acceptance_criteria', v_task->'acceptance_criteria',
            'depends_on', COALESCE((
                SELECT jsonb_agg(v_id_map->>d.value)
                  FROM jsonb_array_elements_text(COALESCE(v_task->'depends_on', '[]'::jsonb)) d(value)
            ), '[]'::jsonb),
            'authority', 'none',
            'advisory_only', true,
            'execution_authority_granted', false,
            'external_actions_authorized', false
        );
        v_task_rows := v_task_rows || jsonb_build_array(jsonb_build_object(
            'id', v_canonical_id, 'status', 'planned', 'payload', v_payload
        ));
        v_ids := v_ids || jsonb_build_array(v_canonical_id);
    END LOOP;

    -- Persist the immutable plan, admission receipt, mission, tasks and initial
    -- journal event in this single database transaction.
    INSERT INTO public.director_workspace_mission_plans (
        workspace_id, plan_id, proposal_id, request_id, brand_id,
        schema_version, objective, plan_fingerprint, plan_payload
    ) VALUES (
        v_workspace, v_plan_id, v_proposal_id, v_request_id, v_brand_id,
        'kdo.director.workspace-mission-plan.v1',
        left(COALESCE(p_plan->>'objective', ''), 2000),
        v_plan_fingerprint,
        p_plan || jsonb_build_object('canonical_task_ids', v_ids)
    );

    INSERT INTO public.director_workspace_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id, proposal_id,
        request_fingerprint, policy_revision, decision, approval_mode,
        provenance, task_ids
    ) VALUES (
        v_workspace, v_admission_key, v_plan_id, v_mission_id, v_proposal_id,
        v_request_fingerprint, v_policy.revision, 'auto_admit', 'none',
        jsonb_build_object(
            'source', 'workspace_policy',
            'policy_revision', v_policy.revision,
            'policy_updated_by', v_policy.updated_by,
            'action_type', 'scheduled_content_research'
        ),
        v_ids
    );

    v_state := jsonb_build_object(
        'task_ids', v_ids,
        'active_reasoning_round', 0,
        'unresolved_disagreements', '[]'::jsonb,
        'selected_engines', '[]'::jsonb,
        'task_assignments', '{}'::jsonb,
        'engine_progress', '{}'::jsonb,
        'agents', '{}'::jsonb,
        'task_results', '{}'::jsonb,
        'budget', jsonb_build_object(
            'estimated_tokens', v_tokens,
            'max_estimated_tokens', (v_policy.policy->>'max_estimated_tokens')::BIGINT
        ),
        'authority', 'none',
        'advisory_only', true,
        'execution_started', false,
        'agents_spawned', false,
        'external_actions_authorized', false
    );

    INSERT INTO public.director_missions (
        mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key,
        workspace_plan_id, workspace_admission_idempotency_key,
        task_ids, status, phase, version, state_snapshot
    ) VALUES (
        v_mission_id, 'workspace', v_workspace, NULL, NULL,
        v_plan_id, v_admission_key, v_ids,
        'admitted', 'admission', 0, v_state
    );

    FOR v_task IN SELECT value FROM jsonb_array_elements(v_task_rows)
    LOOP
        INSERT INTO public.director_tasks (
            id, workspace_id, scope_type, status, payload, created_at
        ) VALUES (
            v_task->>'id', v_workspace, 'workspace', 'planned',
            v_task->'payload', v_now
        );
    END LOOP;

    v_event := public.append_director_mission_event(
        'workspace', v_workspace, v_mission_id, 0,
        'mission-admission:' || v_admission_key,
        v_request_fingerprint,
        'mission.admitted', 'director', 'director',
        NULL, NULL, NULL, NULL, NULL, 0,
        v_mission_id,
        jsonb_build_object(
            'plan_id', v_plan_id,
            'proposal_id', v_proposal_id,
            'task_ids', v_ids,
            'admission_decision', 'auto_admit',
            'approval_mode', 'none',
            'policy_revision', v_policy.revision,
            'execution_authority_granted', false,
            'external_action_authority_granted', false
        ),
        '[]'::jsonb, 'admitted', 'admission', v_state
    );
    IF v_event ? 'error' THEN
        RAISE EXCEPTION 'workspace_mission_initial_event_failed:%', v_event->>'error';
    END IF;

    UPDATE public.director_scheduled_mission_requests
       SET status = 'admitted',
           updated_at = v_now
     WHERE workspace_id = v_workspace
       AND request_id = v_request_id
       AND status = 'proposal_ready';

    UPDATE public.director_scheduled_mission_proposals
       SET status = 'admitted',
           payload = payload || jsonb_build_object(
               'mission_admitted', true,
               'mission_id', v_mission_id,
               'admission_decision', 'auto_admit',
               'admission_policy_revision', v_policy.revision,
               'requires_human_review', false,
               'admission_receipt_idempotency_key', v_admission_key,
               'execution_started', false,
               'agents_spawned', false,
               'external_actions_authorized', false,
               'execution_authority_granted', false,
               'external_action_authority_granted', false
           ),
           updated_at = v_now
     WHERE workspace_id = v_workspace
       AND proposal_id = v_proposal_id
       AND status = 'review_required';

    RETURN jsonb_build_object(
        'persisted', true, 'replayed', false,
        'workspace_id', v_workspace, 'mission_id', v_mission_id,
        'plan_id', v_plan_id, 'task_ids', v_ids,
        'admission_idempotency_key', v_admission_key,
        'mission_version', v_event->'version',
        'mission_status', 'admitted',
        'task_status', 'planned',
        'execution_authority_granted', false,
        'external_action_authority_granted', false,
        'agents_spawned', false
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB)
    TO service_role;

COMMENT ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB) IS
    'Atomically persists a workspace-native plan, policy admission receipt, non-executable planned tasks, admitted mission and initial journal event. Does not grant runtime or external-action authority.';

COMMIT;

           OR (v_task->>'estimated_tokens')::INTEGER NOT BETWEEN 100 AND 3000 THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_contract_invalid');
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(v_policy.policy->'allowed_specialists') s(value)
             WHERE s.value->>'engine_id' = v_engine
               AND s.value->>'capability' = v_capability
        ) THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_specialist_not_authorised');
        END IF;
        v_tokens := v_tokens + (v_task->>'estimated_tokens')::BIGINT;
        v_canonical_id := 'task_' || md5(v_workspace || '|' || v_mission_id || '|' || v_task_id);
        v_id_map := v_id_map || jsonb_build_object(v_task_id, v_canonical_id);
    END LOOP;

    IF (SELECT count(*) FROM jsonb_array_elements(COALESCE(v_proposal.payload->'tasks', '[]'::jsonb)))
       <> v_task_count THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_task_set_mismatch');
    END IF;
    IF v_tokens > COALESCE((v_policy.policy->>'max_estimated_tokens')::BIGINT, 0) THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_token_budget_exceeded');
    END IF;

    -- Second pass: construct canonical task payloads with dependency IDs remapped.
    FOR v_task IN SELECT value FROM jsonb_array_elements(v_tasks)
    LOOP
        v_task_id := v_task->>'task_id';
        v_canonical_id := v_id_map->>v_task_id;
        IF EXISTS (
            SELECT 1 FROM jsonb_array_elements_text(COALESCE(v_task->'depends_on', '[]'::jsonb)) d(value)
             WHERE NOT (v_id_map ? d.value) OR d.value = v_task_id
        ) THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'workspace_mission_dependency_invalid');
        END IF;
        v_payload := jsonb_build_object(
            'id', v_canonical_id,
            'workspace_id', v_workspace,
            'scope_type', 'workspace',
            'mission_id', v_mission_id,
            'brand_id', v_brand_id,
            'status', 'planned',
            'title', left(COALESCE(v_task->>'title', ''), 160),
            'description', left(COALESCE(v_task->>'description', ''), 1200),
            'engine_id', v_task->>'engine_id',
            'capability', v_task->>'capability',
            'estimated_tokens', (v_task->>'estimated_tokens')::INTEGER,
            'allowed_specialists', v_task->'allowed_specialists',
            'acceptance_criteria', v_task->'acceptance_criteria',
            'depends_on', COALESCE((
                SELECT jsonb_agg(v_id_map->>d.value)
                  FROM jsonb_array_elements_text(COALESCE(v_task->'depends_on', '[]'::jsonb)) d(value)
            ), '[]'::jsonb),
            'authority', 'none',
            'advisory_only', true,
            'execution_authority_granted', false,
            'external_actions_authorized', false
        );
        v_task_rows := v_task_rows || jsonb_build_array(jsonb_build_object(
            'id', v_canonical_id, 'status', 'planned', 'payload', v_payload
        ));
        v_ids := v_ids || jsonb_build_array(v_canonical_id);
    END LOOP;

    -- Persist the immutable plan, admission receipt, mission, tasks and initial
    -- journal event in this single database transaction.
    INSERT INTO public.director_workspace_mission_plans (
        workspace_id, plan_id, proposal_id, request_id, brand_id,
        schema_version, objective, plan_fingerprint, plan_payload
    ) VALUES (
        v_workspace, v_plan_id, v_proposal_id, v_request_id, v_brand_id,
        'kdo.director.workspace-mission-plan.v1',
        left(COALESCE(p_plan->>'objective', ''), 2000),
        v_plan_fingerprint,
        p_plan || jsonb_build_object('canonical_task_ids', v_ids)
    );

    INSERT INTO public.director_workspace_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id, proposal_id,
        request_fingerprint, policy_revision, decision, approval_mode,
        provenance, task_ids
    ) VALUES (
        v_workspace, v_admission_key, v_plan_id, v_mission_id, v_proposal_id,
        v_request_fingerprint, v_policy.revision, 'auto_admit', 'none',
        jsonb_build_object(
            'source', 'workspace_policy',
            'policy_revision', v_policy.revision,
            'policy_updated_by', v_policy.updated_by,
            'action_type', 'scheduled_content_research'
        ),
        v_ids
    );

    v_state := jsonb_build_object(
        'task_ids', v_ids,
        'active_reasoning_round', 0,
        'unresolved_disagreements', '[]'::jsonb,
        'selected_engines', '[]'::jsonb,
        'task_assignments', '{}'::jsonb,
        'engine_progress', '{}'::jsonb,
        'agents', '{}'::jsonb,
        'task_results', '{}'::jsonb,
        'budget', jsonb_build_object(
            'estimated_tokens', v_tokens,
            'max_estimated_tokens', (v_policy.policy->>'max_estimated_tokens')::BIGINT
        ),
        'authority', 'none',
        'advisory_only', true,
        'execution_started', false,
        'agents_spawned', false,
        'external_actions_authorized', false
    );

    INSERT INTO public.director_missions (
        mission_id, scope_type, workspace_id, plan_id, admission_idempotency_key,
        workspace_plan_id, workspace_admission_idempotency_key,
        task_ids, status, phase, version, state_snapshot
    ) VALUES (
        v_mission_id, 'workspace', v_workspace, NULL, NULL,
        v_plan_id, v_admission_key, v_ids,
        'admitted', 'admission', 0, v_state
    );

    FOR v_task IN SELECT value FROM jsonb_array_elements(v_task_rows)
    LOOP
        INSERT INTO public.director_tasks (
            id, workspace_id, scope_type, status, payload, created_at
        ) VALUES (
            v_task->>'id', v_workspace, 'workspace', 'planned',
            v_task->'payload', v_now
        );
    END LOOP;

    v_event := public.append_director_mission_event(
        'workspace', v_workspace, v_mission_id, 0,
        'mission-admission:' || v_admission_key,
        v_request_fingerprint,
        'mission.admitted', 'director', 'director',
        NULL, NULL, NULL, NULL, NULL, 0,
        v_mission_id,
        jsonb_build_object(
            'plan_id', v_plan_id,
            'proposal_id', v_proposal_id,
            'task_ids', v_ids,
            'admission_decision', 'auto_admit',
            'approval_mode', 'none',
            'policy_revision', v_policy.revision,
            'execution_authority_granted', false,
            'external_action_authority_granted', false
        ),
        '[]'::jsonb, 'admitted', 'admission', v_state
    );
    IF v_event ? 'error' THEN
        RAISE EXCEPTION 'workspace_mission_initial_event_failed:%', v_event->>'error';
    END IF;

    UPDATE public.director_scheduled_mission_requests
       SET status = 'admitted',
           updated_at = v_now
     WHERE workspace_id = v_workspace
       AND request_id = v_request_id
       AND status = 'proposal_ready';

    UPDATE public.director_scheduled_mission_proposals
       SET status = 'admitted',
           payload = payload || jsonb_build_object(
               'mission_admitted', true,
               'mission_id', v_mission_id,
               'admission_receipt_idempotency_key', v_admission_key,
               'execution_started', false,
               'agents_spawned', false,
               'external_actions_authorized', false
           ),
           updated_at = v_now
     WHERE workspace_id = v_workspace
       AND proposal_id = v_proposal_id
       AND status = 'review_required';

    RETURN jsonb_build_object(
        'persisted', true, 'replayed', false,
        'workspace_id', v_workspace, 'mission_id', v_mission_id,
        'plan_id', v_plan_id, 'task_ids', v_ids,
        'admission_idempotency_key', v_admission_key,
        'mission_version', v_event->'version',
        'mission_status', 'admitted',
        'task_status', 'planned',
        'execution_authority_granted', false,
        'external_action_authority_granted', false,
        'agents_spawned', false
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB)
    TO service_role;

COMMENT ON FUNCTION public.persist_director_workspace_mission_admission(TEXT, TEXT, BIGINT, JSONB) IS
    'Atomically persists a workspace-native plan, policy admission receipt, non-executable planned tasks, admitted mission and initial journal event. Does not grant runtime or external-action authority.';

COMMIT;
