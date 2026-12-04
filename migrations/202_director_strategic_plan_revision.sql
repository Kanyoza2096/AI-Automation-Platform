-- Safe in-place revision of an unadmitted advisory Director strategic plan.
-- Serializes plan revision against mission admission and rejects stale revisions.

ALTER TABLE public.director_strategic_plans
    ADD COLUMN IF NOT EXISTS revision_number INTEGER NOT NULL DEFAULT 0;

DO $revision_number$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_strategic_plans'::regclass
           AND conname = 'director_strategic_plans_revision_number_nonnegative'
    ) THEN
        ALTER TABLE public.director_strategic_plans
            ADD CONSTRAINT director_strategic_plans_revision_number_nonnegative
            CHECK (revision_number >= 0);
    END IF;
END;
$revision_number$;

CREATE OR REPLACE FUNCTION public.revise_director_strategic_plan(
    p_plan_id TEXT,
    p_expected_source_context_fingerprint TEXT,
    p_new_source_context_fingerprint TEXT,
    p_objective_id TEXT,
    p_expected_revision INTEGER,
    p_new_revision INTEGER,
    p_payload JSONB
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    current_plan public.director_strategic_plans%ROWTYPE;
BEGIN
    IF p_plan_id IS NULL OR length(trim(p_plan_id)) = 0
       OR p_expected_source_context_fingerprint IS NULL
       OR length(p_expected_source_context_fingerprint) <> 64
       OR p_expected_source_context_fingerprint ~ '[^0-9a-f]'
       OR p_new_source_context_fingerprint IS NULL
       OR length(p_new_source_context_fingerprint) <> 64
       OR p_new_source_context_fingerprint ~ '[^0-9a-f]'
       OR p_objective_id IS NULL OR length(trim(p_objective_id)) = 0
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_new_revision IS DISTINCT FROM p_expected_revision + 1
       OR p_payload IS NULL OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR p_payload->>'revision_version' IS DISTINCT FROM p_new_revision::TEXT
       OR p_payload->>'plan_id' IS DISTINCT FROM p_plan_id
       OR p_payload->>'source_context_fingerprint' IS DISTINCT FROM p_new_source_context_fingerprint
       OR p_payload->>'status' IS DISTINCT FROM 'proposed'
       OR p_payload->>'authority' IS DISTINCT FROM 'none'
       OR p_payload->>'advisory_only' IS DISTINCT FROM 'true'
       OR p_payload->>'execution_started' IS DISTINCT FROM 'false'
       OR p_payload->>'tasks_created' IS DISTINCT FROM 'false'
       OR p_payload->'objective'->>'objective_id' IS DISTINCT FROM p_objective_id
       OR jsonb_typeof(p_payload->'objective'->'success_criteria') IS DISTINCT FROM 'array'
       OR jsonb_typeof(p_payload->'objective'->'constraints') IS DISTINCT FROM 'array'
       OR jsonb_typeof(p_payload->'revision_history') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'strategic_plan_revision_input_invalid';
    END IF;

    IF jsonb_array_length(p_payload->'objective'->'success_criteria') NOT BETWEEN 1 AND 20
       OR jsonb_array_length(p_payload->'objective'->'constraints') > 20 THEN
        RAISE EXCEPTION 'strategic_plan_revision_input_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_found');
    END IF;

    IF current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_revisable');
    END IF;

    IF current_plan.source_context_fingerprint IS DISTINCT FROM p_expected_source_context_fingerprint
       OR current_plan.revision_number IS DISTINCT FROM p_expected_revision THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.director_mission_admissions
         WHERE plan_id = p_plan_id
    ) THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_already_admitted');
    END IF;

    UPDATE public.director_strategic_plans
       SET objective_id = p_objective_id,
           status = 'proposed',
           authority = 'none',
           advisory_only = TRUE,
           execution_started = FALSE,
           tasks_created = FALSE,
           source_context_fingerprint = p_new_source_context_fingerprint,
           revision_number = p_new_revision,
           payload = p_payload,
           updated_at = NOW()
     WHERE plan_id = p_plan_id
       AND source_context_fingerprint = p_expected_source_context_fingerprint;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    RETURN jsonb_build_object(
        'updated', TRUE,
        'plan_id', p_plan_id,
        'source_context_fingerprint', p_new_source_context_fingerprint
    );
END;
$$;

REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) TO service_role;

COMMENT ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) IS
    'CAS-revises only proposed advisory Director plans without mission admissions; keeps the same plan ID and never grants authority.';

-- Serialize admission with revision. Mission staging locks the plan row and
-- confirms each staged task still corresponds to the plan's current context
-- fingerprint. This prevents a stale pre-revision task graph from being
-- admitted after a revision wins the row lock.
CREATE OR REPLACE FUNCTION public.stage_director_mission(
    p_workspace_id TEXT,
    p_idempotency_key TEXT,
    p_plan_id TEXT,
    p_mission_id TEXT,
    p_request_fingerprint TEXT,
    p_tasks JSONB
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    existing public.director_mission_admissions%ROWTYPE;
    current_plan public.director_strategic_plans%ROWTYPE;
    task_row JSONB;
    ids JSONB := '[]'::jsonb;
    inserted_count INTEGER := 0;
    supplied_count INTEGER := 0;
    unique_task_count INTEGER := 0;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) = 0
       OR p_idempotency_key IS NULL OR length(trim(p_idempotency_key)) NOT BETWEEN 1 AND 128
       OR p_plan_id IS NULL OR length(trim(p_plan_id)) = 0
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) = 0
       OR p_request_fingerprint IS NULL OR length(trim(p_request_fingerprint)) <> 64
       OR p_tasks IS NULL THEN
        RAISE EXCEPTION 'mission_admission_input_invalid';
    END IF;

    IF jsonb_typeof(p_tasks) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'mission_admission_tasks_must_be_array';
    END IF;

    supplied_count := jsonb_array_length(p_tasks);
    IF supplied_count < 1 OR supplied_count > 12 THEN
        RAISE EXCEPTION 'mission_admission_task_count_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND
       OR current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION 'strategic_plan_not_admissible';
    END IF;

    SELECT count(DISTINCT value->>'id')
      INTO unique_task_count
      FROM jsonb_array_elements(p_tasks);
    IF unique_task_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_admission_task_ids_must_be_unique_and_nonempty';
    END IF;

    INSERT INTO public.director_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id,
        request_fingerprint, task_ids
    ) VALUES (
        p_workspace_id, p_idempotency_key, p_plan_id, p_mission_id,
        p_request_fingerprint, '[]'::jsonb
    ) ON CONFLICT (workspace_id, idempotency_key) DO NOTHING;

    IF NOT FOUND THEN
        SELECT * INTO existing
          FROM public.director_mission_admissions
         WHERE workspace_id = p_workspace_id
           AND idempotency_key = p_idempotency_key
         FOR UPDATE;

        IF existing.request_fingerprint <> p_request_fingerprint
           OR existing.plan_id <> p_plan_id
           OR existing.mission_id <> p_mission_id THEN
            RETURN jsonb_build_object('error', 'mission_idempotency_conflict');
        END IF;

        RETURN jsonb_build_object(
            'mission_id', existing.mission_id,
            'task_ids', existing.task_ids,
            'replayed', TRUE
        );
    END IF;

    FOR task_row IN SELECT value FROM jsonb_array_elements(p_tasks)
    LOOP
        IF task_row->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->>'status' IS DISTINCT FROM 'approval_required'
           OR jsonb_typeof(task_row->'payload') IS DISTINCT FROM 'object'
           OR COALESCE(task_row->>'id', '') = ''
           OR task_row->'payload'->>'id' IS DISTINCT FROM task_row->>'id'
           OR task_row->'payload'->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->'payload'->>'scope_type' IS DISTINCT FROM 'workspace'
           OR task_row->'payload'->>'status' IS DISTINCT FROM 'approval_required'
           OR task_row->'payload'->>'mission_id' IS DISTINCT FROM p_mission_id
           OR task_row->'payload'->>'condition_fingerprint' IS DISTINCT FROM current_plan.source_context_fingerprint
           OR COALESCE(task_row->'payload'->>'strategic_plan_revision_version', '0') IS DISTINCT FROM current_plan.revision_number::TEXT THEN
            RAISE EXCEPTION 'mission_task_contract_invalid';
        END IF;

        INSERT INTO public.director_tasks (
            id, workspace_id, scope_type, status, payload, created_at
        ) VALUES (
            task_row->>'id',
            p_workspace_id,
            'workspace',
            'approval_required',
            task_row->'payload',
            COALESCE((task_row->>'created_at')::timestamptz, NOW())
        );

        ids := ids || jsonb_build_array(task_row->>'id');
        inserted_count := inserted_count + 1;
    END LOOP;

    IF inserted_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_task_count_mismatch';
    END IF;

    UPDATE public.director_mission_admissions
       SET task_ids = ids
     WHERE workspace_id = p_workspace_id
       AND idempotency_key = p_idempotency_key;

    RETURN jsonb_build_object(
        'mission_id', p_mission_id,
        'task_ids', ids,
        'replayed', FALSE
    );
END;
$$;

REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) TO service_role;

COMMENT ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) IS
    'Atomically admits only current, workspace-scoped Director tasks under a locked proposed plan; tasks remain approval_required.';

       OR p_new_source_context_fingerprint IS NULL
       OR p_new_source_context_fingerprint !~ '^[0-9a-f]{64}
       OR p_objective_id IS NULL OR length(trim(p_objective_id)) = 0
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_new_revision IS DISTINCT FROM p_expected_revision + 1
       OR p_payload IS NULL OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR p_payload->>'revision_version' IS DISTINCT FROM p_new_revision::TEXT
       OR p_payload->>'plan_id' IS DISTINCT FROM p_plan_id
       OR p_payload->>'source_context_fingerprint' IS DISTINCT FROM p_new_source_context_fingerprint
       OR p_payload->>'status' IS DISTINCT FROM 'proposed'
       OR p_payload->>'authority' IS DISTINCT FROM 'none'
       OR p_payload->>'advisory_only' IS DISTINCT FROM 'true'
       OR p_payload->>'execution_started' IS DISTINCT FROM 'false'
       OR p_payload->>'tasks_created' IS DISTINCT FROM 'false'
       OR p_payload->'objective'->>'objective_id' IS DISTINCT FROM p_objective_id
       OR jsonb_typeof(p_payload->'objective'->'success_criteria') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_payload->'objective'->'success_criteria') NOT BETWEEN 1 AND 20
       OR jsonb_typeof(p_payload->'objective'->'constraints') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_payload->'objective'->'constraints') > 20
       OR jsonb_typeof(p_payload->'revision_history') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'strategic_plan_revision_input_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_found');
    END IF;

    IF current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_revisable');
    END IF;

    IF current_plan.source_context_fingerprint IS DISTINCT FROM p_expected_source_context_fingerprint
       OR current_plan.revision_number IS DISTINCT FROM p_expected_revision THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.director_mission_admissions
         WHERE plan_id = p_plan_id
    ) THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_already_admitted');
    END IF;

    UPDATE public.director_strategic_plans
       SET objective_id = p_objective_id,
           status = 'proposed',
           authority = 'none',
           advisory_only = TRUE,
           execution_started = FALSE,
           tasks_created = FALSE,
           source_context_fingerprint = p_new_source_context_fingerprint,
           revision_number = p_new_revision,
           payload = p_payload,
           updated_at = NOW()
     WHERE plan_id = p_plan_id
       AND source_context_fingerprint = p_expected_source_context_fingerprint;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    RETURN jsonb_build_object(
        'updated', TRUE,
        'plan_id', p_plan_id,
        'source_context_fingerprint', p_new_source_context_fingerprint
    );
END;
$$;

REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) TO service_role;

COMMENT ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) IS
    'CAS-revises only proposed advisory Director plans without mission admissions; keeps the same plan ID and never grants authority.';

-- Serialize admission with revision. Mission staging locks the plan row and
-- confirms each staged task still corresponds to the plan's current context
-- fingerprint. This prevents a stale pre-revision task graph from being
-- admitted after a revision wins the row lock.
CREATE OR REPLACE FUNCTION public.stage_director_mission(
    p_workspace_id TEXT,
    p_idempotency_key TEXT,
    p_plan_id TEXT,
    p_mission_id TEXT,
    p_request_fingerprint TEXT,
    p_tasks JSONB
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    existing public.director_mission_admissions%ROWTYPE;
    current_plan public.director_strategic_plans%ROWTYPE;
    task_row JSONB;
    ids JSONB := '[]'::jsonb;
    inserted_count INTEGER := 0;
    supplied_count INTEGER := 0;
    unique_task_count INTEGER := 0;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) = 0
       OR p_idempotency_key IS NULL OR length(trim(p_idempotency_key)) NOT BETWEEN 1 AND 128
       OR p_plan_id IS NULL OR length(trim(p_plan_id)) = 0
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) = 0
       OR p_request_fingerprint IS NULL OR length(trim(p_request_fingerprint)) <> 64
       OR p_tasks IS NULL THEN
        RAISE EXCEPTION 'mission_admission_input_invalid';
    END IF;

    IF jsonb_typeof(p_tasks) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'mission_admission_tasks_must_be_array';
    END IF;

    supplied_count := jsonb_array_length(p_tasks);
    IF supplied_count < 1 OR supplied_count > 12 THEN
        RAISE EXCEPTION 'mission_admission_task_count_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND
       OR current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION 'strategic_plan_not_admissible';
    END IF;

    SELECT count(DISTINCT value->>'id')
      INTO unique_task_count
      FROM jsonb_array_elements(p_tasks);
    IF unique_task_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_admission_task_ids_must_be_unique_and_nonempty';
    END IF;

    INSERT INTO public.director_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id,
        request_fingerprint, task_ids
    ) VALUES (
        p_workspace_id, p_idempotency_key, p_plan_id, p_mission_id,
        p_request_fingerprint, '[]'::jsonb
    ) ON CONFLICT (workspace_id, idempotency_key) DO NOTHING;

    IF NOT FOUND THEN
        SELECT * INTO existing
          FROM public.director_mission_admissions
         WHERE workspace_id = p_workspace_id
           AND idempotency_key = p_idempotency_key
         FOR UPDATE;

        IF existing.request_fingerprint <> p_request_fingerprint
           OR existing.plan_id <> p_plan_id
           OR existing.mission_id <> p_mission_id THEN
            RETURN jsonb_build_object('error', 'mission_idempotency_conflict');
        END IF;

        RETURN jsonb_build_object(
            'mission_id', existing.mission_id,
            'task_ids', existing.task_ids,
            'replayed', TRUE
        );
    END IF;

    FOR task_row IN SELECT value FROM jsonb_array_elements(p_tasks)
    LOOP
        IF task_row->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->>'status' IS DISTINCT FROM 'approval_required'
           OR jsonb_typeof(task_row->'payload') IS DISTINCT FROM 'object'
           OR COALESCE(task_row->>'id', '') = ''
           OR task_row->'payload'->>'id' IS DISTINCT FROM task_row->>'id'
           OR task_row->'payload'->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->'payload'->>'scope_type' IS DISTINCT FROM 'workspace'
           OR task_row->'payload'->>'status' IS DISTINCT FROM 'approval_required'
           OR task_row->'payload'->>'mission_id' IS DISTINCT FROM p_mission_id
           OR task_row->'payload'->>'condition_fingerprint' IS DISTINCT FROM current_plan.source_context_fingerprint
           OR task_row->'payload'->>'strategic_plan_revision_version' IS DISTINCT FROM current_plan.revision_number::TEXT THEN
            RAISE EXCEPTION 'mission_task_contract_invalid';
        END IF;

        INSERT INTO public.director_tasks (
            id, workspace_id, scope_type, status, payload, created_at
        ) VALUES (
            task_row->>'id',
            p_workspace_id,
            'workspace',
            'approval_required',
            task_row->'payload',
            COALESCE((task_row->>'created_at')::timestamptz, NOW())
        );

        ids := ids || jsonb_build_array(task_row->>'id');
        inserted_count := inserted_count + 1;
    END LOOP;

    IF inserted_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_task_count_mismatch';
    END IF;

    UPDATE public.director_mission_admissions
       SET task_ids = ids
     WHERE workspace_id = p_workspace_id
       AND idempotency_key = p_idempotency_key;

    RETURN jsonb_build_object(
        'mission_id', p_mission_id,
        'task_ids', ids,
        'replayed', FALSE
    );
END;
$$;

REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) TO service_role;

COMMENT ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) IS
    'Atomically admits only current, workspace-scoped Director tasks under a locked proposed plan; tasks remain approval_required.';

       OR p_objective_id IS NULL OR length(trim(p_objective_id)) = 0
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_new_revision IS DISTINCT FROM p_expected_revision + 1
       OR p_payload IS NULL OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR p_payload->>'revision_version' IS DISTINCT FROM p_new_revision::TEXT
       OR p_payload->>'plan_id' IS DISTINCT FROM p_plan_id
       OR p_payload->>'source_context_fingerprint' IS DISTINCT FROM p_new_source_context_fingerprint
       OR p_payload->>'status' IS DISTINCT FROM 'proposed'
       OR p_payload->>'authority' IS DISTINCT FROM 'none'
       OR p_payload->>'advisory_only' IS DISTINCT FROM 'true'
       OR p_payload->>'execution_started' IS DISTINCT FROM 'false'
       OR p_payload->>'tasks_created' IS DISTINCT FROM 'false'
       OR p_payload->'objective'->>'objective_id' IS DISTINCT FROM p_objective_id
       OR jsonb_typeof(p_payload->'objective'->'success_criteria') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_payload->'objective'->'success_criteria') NOT BETWEEN 1 AND 20
       OR jsonb_typeof(p_payload->'objective'->'constraints') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_payload->'objective'->'constraints') > 20
       OR jsonb_typeof(p_payload->'revision_history') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'strategic_plan_revision_input_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_found');
    END IF;

    IF current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_not_revisable');
    END IF;

    IF current_plan.source_context_fingerprint IS DISTINCT FROM p_expected_source_context_fingerprint
       OR current_plan.revision_number IS DISTINCT FROM p_expected_revision THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.director_mission_admissions
         WHERE plan_id = p_plan_id
    ) THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_already_admitted');
    END IF;

    UPDATE public.director_strategic_plans
       SET objective_id = p_objective_id,
           status = 'proposed',
           authority = 'none',
           advisory_only = TRUE,
           execution_started = FALSE,
           tasks_created = FALSE,
           source_context_fingerprint = p_new_source_context_fingerprint,
           revision_number = p_new_revision,
           payload = p_payload,
           updated_at = NOW()
     WHERE plan_id = p_plan_id
       AND source_context_fingerprint = p_expected_source_context_fingerprint;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('updated', FALSE, 'error', 'strategic_plan_revision_conflict');
    END IF;

    RETURN jsonb_build_object(
        'updated', TRUE,
        'plan_id', p_plan_id,
        'source_context_fingerprint', p_new_source_context_fingerprint
    );
END;
$$;

REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) TO service_role;

COMMENT ON FUNCTION public.revise_director_strategic_plan(TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, JSONB) IS
    'CAS-revises only proposed advisory Director plans without mission admissions; keeps the same plan ID and never grants authority.';

-- Serialize admission with revision. Mission staging locks the plan row and
-- confirms each staged task still corresponds to the plan's current context
-- fingerprint. This prevents a stale pre-revision task graph from being
-- admitted after a revision wins the row lock.
CREATE OR REPLACE FUNCTION public.stage_director_mission(
    p_workspace_id TEXT,
    p_idempotency_key TEXT,
    p_plan_id TEXT,
    p_mission_id TEXT,
    p_request_fingerprint TEXT,
    p_tasks JSONB
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    existing public.director_mission_admissions%ROWTYPE;
    current_plan public.director_strategic_plans%ROWTYPE;
    task_row JSONB;
    ids JSONB := '[]'::jsonb;
    inserted_count INTEGER := 0;
    supplied_count INTEGER := 0;
    unique_task_count INTEGER := 0;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) = 0
       OR p_idempotency_key IS NULL OR length(trim(p_idempotency_key)) NOT BETWEEN 1 AND 128
       OR p_plan_id IS NULL OR length(trim(p_plan_id)) = 0
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) = 0
       OR p_request_fingerprint IS NULL OR length(trim(p_request_fingerprint)) <> 64
       OR p_tasks IS NULL THEN
        RAISE EXCEPTION 'mission_admission_input_invalid';
    END IF;

    IF jsonb_typeof(p_tasks) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'mission_admission_tasks_must_be_array';
    END IF;

    supplied_count := jsonb_array_length(p_tasks);
    IF supplied_count < 1 OR supplied_count > 12 THEN
        RAISE EXCEPTION 'mission_admission_task_count_invalid';
    END IF;

    SELECT * INTO current_plan
      FROM public.director_strategic_plans
     WHERE plan_id = p_plan_id
     FOR UPDATE;

    IF NOT FOUND
       OR current_plan.status <> 'proposed'
       OR current_plan.authority <> 'none'
       OR current_plan.advisory_only IS DISTINCT FROM TRUE
       OR current_plan.execution_started IS DISTINCT FROM FALSE
       OR current_plan.tasks_created IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION 'strategic_plan_not_admissible';
    END IF;

    SELECT count(DISTINCT value->>'id')
      INTO unique_task_count
      FROM jsonb_array_elements(p_tasks);
    IF unique_task_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_admission_task_ids_must_be_unique_and_nonempty';
    END IF;

    INSERT INTO public.director_mission_admissions (
        workspace_id, idempotency_key, plan_id, mission_id,
        request_fingerprint, task_ids
    ) VALUES (
        p_workspace_id, p_idempotency_key, p_plan_id, p_mission_id,
        p_request_fingerprint, '[]'::jsonb
    ) ON CONFLICT (workspace_id, idempotency_key) DO NOTHING;

    IF NOT FOUND THEN
        SELECT * INTO existing
          FROM public.director_mission_admissions
         WHERE workspace_id = p_workspace_id
           AND idempotency_key = p_idempotency_key
         FOR UPDATE;

        IF existing.request_fingerprint <> p_request_fingerprint
           OR existing.plan_id <> p_plan_id
           OR existing.mission_id <> p_mission_id THEN
            RETURN jsonb_build_object('error', 'mission_idempotency_conflict');
        END IF;

        RETURN jsonb_build_object(
            'mission_id', existing.mission_id,
            'task_ids', existing.task_ids,
            'replayed', TRUE
        );
    END IF;

    FOR task_row IN SELECT value FROM jsonb_array_elements(p_tasks)
    LOOP
        IF task_row->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->>'status' IS DISTINCT FROM 'approval_required'
           OR jsonb_typeof(task_row->'payload') IS DISTINCT FROM 'object'
           OR COALESCE(task_row->>'id', '') = ''
           OR task_row->'payload'->>'id' IS DISTINCT FROM task_row->>'id'
           OR task_row->'payload'->>'workspace_id' IS DISTINCT FROM p_workspace_id
           OR task_row->'payload'->>'scope_type' IS DISTINCT FROM 'workspace'
           OR task_row->'payload'->>'status' IS DISTINCT FROM 'approval_required'
           OR task_row->'payload'->>'mission_id' IS DISTINCT FROM p_mission_id
           OR task_row->'payload'->>'condition_fingerprint' IS DISTINCT FROM current_plan.source_context_fingerprint
           OR task_row->'payload'->>'strategic_plan_revision_version' IS DISTINCT FROM current_plan.revision_number::TEXT THEN
            RAISE EXCEPTION 'mission_task_contract_invalid';
        END IF;

        INSERT INTO public.director_tasks (
            id, workspace_id, scope_type, status, payload, created_at
        ) VALUES (
            task_row->>'id',
            p_workspace_id,
            'workspace',
            'approval_required',
            task_row->'payload',
            COALESCE((task_row->>'created_at')::timestamptz, NOW())
        );

        ids := ids || jsonb_build_array(task_row->>'id');
        inserted_count := inserted_count + 1;
    END LOOP;

    IF inserted_count <> supplied_count THEN
        RAISE EXCEPTION 'mission_task_count_mismatch';
    END IF;

    UPDATE public.director_mission_admissions
       SET task_ids = ids
     WHERE workspace_id = p_workspace_id
       AND idempotency_key = p_idempotency_key;

    RETURN jsonb_build_object(
        'mission_id', p_mission_id,
        'task_ids', ids,
        'replayed', FALSE
    );
END;
$$;

REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM anon;
REVOKE ALL ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) TO service_role;

COMMENT ON FUNCTION public.stage_director_mission(TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) IS
    'Atomically admits only current, workspace-scoped Director tasks under a locked proposed plan; tasks remain approval_required.';
