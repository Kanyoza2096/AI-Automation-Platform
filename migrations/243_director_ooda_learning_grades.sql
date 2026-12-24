-- 243: graded learning evidence (advisory, never verification).
--
-- The verified OODA signal store (migration 240) only admits cycles whose
-- verification_record result is PASS. Canonical verification is structurally
-- constrained, so calibration receives almost no samples and confidence stays
-- raw. This migration adds a separate, explicitly unverified grade store so the
-- Director can learn from every executed task without weakening WP-04:
--
--   * verification_status is always 'not_verified';
--   * grants_publish_authority is always false (enforced by CHECK and RPC);
--   * a grade never references a verification PASS and never creates an OODA
--     signal or a policy proposal on its own.
--
-- Rollback:
--   DROP FUNCTION IF EXISTS public.list_director_ooda_learning_grades(TEXT,INT);
--   DROP FUNCTION IF EXISTS public.record_director_ooda_learning_grade(JSONB,TEXT);
--   DROP TABLE IF EXISTS public.director_ooda_learning_grades;

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_ooda_learning_grades (
    grade_id TEXT PRIMARY KEY CHECK (grade_id ~ '^grade:[0-9a-f]{32}$'),
    cycle_id TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 256),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(mission_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (length(task_id) BETWEEN 1 AND 128),
    request_fingerprint TEXT NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT director_ooda_grade_cycle_unique UNIQUE (workspace_id, cycle_id),
    CONSTRAINT director_ooda_grade_never_authority
        CHECK ((payload->>'verification_status') = 'not_verified'),
    CONSTRAINT director_ooda_grade_never_publish
        CHECK ((payload->>'grants_publish_authority') = 'false'),
    CONSTRAINT director_ooda_grade_value
        CHECK ((payload->>'grade') IN ('unusable', 'weak', 'usable', 'strong'))
);

CREATE INDEX IF NOT EXISTS director_ooda_learning_grades_workspace_timeline
    ON public.director_ooda_learning_grades (workspace_id, created_at DESC);

ALTER TABLE public.director_ooda_learning_grades ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_ooda_learning_grades
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.record_director_ooda_learning_grade(
    p_grade JSONB,
    p_request_fingerprint TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_ooda_learning_grades%ROWTYPE;
    v_grade_id TEXT;
    v_cycle_id TEXT;
    v_workspace TEXT;
    v_mission_id TEXT;
    v_task_id TEXT;
BEGIN
    IF p_grade IS NULL OR jsonb_typeof(p_grade) <> 'object'
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_grade->>'schema_version' IS DISTINCT FROM 'kdo.director.learning-grade.v1'
       OR p_grade->>'verification_status' IS DISTINCT FROM 'not_verified'
       OR p_grade->>'grants_publish_authority' IS DISTINCT FROM 'false'
       OR p_grade->>'grade' IS NULL
       OR p_grade->>'grade' NOT IN ('unusable', 'weak', 'usable', 'strong')
       OR jsonb_typeof(p_grade->'score') IS DISTINCT FROM 'number'
       OR (p_grade->>'score')::NUMERIC NOT BETWEEN 0 AND 1
       OR jsonb_typeof(p_grade->'executed_signals') IS DISTINCT FROM 'number'
       OR (p_grade->>'executed_signals')::NUMERIC < 0
       OR jsonb_typeof(p_grade->'checks') IS DISTINCT FROM 'array'
       OR p_grade->>'grade_id' IS NULL
       OR p_grade->>'grade_id' !~ '^grade:[0-9a-f]{32}$'
       OR p_grade->>'cycle_id' IS NULL OR length(p_grade->>'cycle_id') NOT BETWEEN 1 AND 256
       OR p_grade->>'workspace_id' IS NULL OR length(p_grade->>'workspace_id') NOT BETWEEN 1 AND 128
       OR p_grade->>'mission_id' IS NULL OR length(p_grade->>'mission_id') NOT BETWEEN 1 AND 128
       OR p_grade->>'task_id' IS NULL OR length(p_grade->>'task_id') NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_ooda_grade_request_invalid';
    END IF;

    v_grade_id := p_grade->>'grade_id';
    v_cycle_id := p_grade->>'cycle_id';
    v_workspace := p_grade->>'workspace_id';
    v_mission_id := p_grade->>'mission_id';
    v_task_id := p_grade->>'task_id';

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = v_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = v_workspace
     FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_ooda_grade_mission_scope_not_found';
    END IF;
    IF NOT (v_mission.task_ids @> jsonb_build_array(v_task_id)) THEN
        RAISE EXCEPTION 'director_ooda_grade_task_outside_mission';
    END IF;

    INSERT INTO public.director_ooda_learning_grades (
        grade_id, cycle_id, workspace_id, mission_id, task_id,
        request_fingerprint, payload
    ) VALUES (
        v_grade_id, v_cycle_id, v_workspace, v_mission_id, v_task_id,
        p_request_fingerprint, p_grade
    ) ON CONFLICT (workspace_id, cycle_id) DO NOTHING;

    SELECT * INTO v_existing
      FROM public.director_ooda_learning_grades
     WHERE workspace_id = v_workspace AND cycle_id = v_cycle_id;
    IF NOT FOUND
       OR v_existing.grade_id <> v_grade_id
       OR v_existing.mission_id <> v_mission_id
       OR v_existing.task_id <> v_task_id
       OR v_existing.request_fingerprint <> p_request_fingerprint THEN
        RAISE EXCEPTION 'director_ooda_grade_replay_conflict';
    END IF;

    RETURN v_existing.payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.list_director_ooda_learning_grades(
    p_workspace_id TEXT,
    p_limit INT DEFAULT 100
)
RETURNS SETOF JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
BEGIN
    IF p_workspace_id IS NULL OR length(p_workspace_id) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_ooda_grade_list_invalid';
    END IF;
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'director_ooda_grade_list_invalid';
    END IF;
    RETURN QUERY
        SELECT payload
          FROM public.director_ooda_learning_grades
         WHERE workspace_id = p_workspace_id
         ORDER BY created_at DESC
         LIMIT p_limit;
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_ooda_learning_grade(JSONB, TEXT)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.list_director_ooda_learning_grades(TEXT, INT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_director_ooda_learning_grade(JSONB, TEXT)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.list_director_ooda_learning_grades(TEXT, INT)
    TO service_role;

COMMIT;
