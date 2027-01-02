-- Real-schema validation for stage_colony_mission.
--
-- Run against a disposable database migrated with the genuine chain
-- (153, 154, 155, 163, 175, 176, 177, 178, 179, 180, 183, 188) plus
-- 20270101000000_colony_mission_admission.sql, with Supabase roles
-- anon/authenticated/service_role present.
--
-- The journal is append-only by trigger, so rows cannot be deleted between
-- runs. Start from a fresh database each time; do not try to clean in place.
--
-- Findings this script caught, all fixed in the migration:
--   * director_missions must start at version 0 (director_missions_initial_version_guard)
--   * mission_admission_task_ids_must_be_unique_and_nonempty
--   * director_mission_events has 14 NOT NULL columns, including
--     round_number, correlation_id, idempotency_key and evidence_refs
--   * actor_type is constrained to director/engine/operator/system, so a colony
--     mission journals as 'engine' with the origin engine in actor_id
--   * a retry must not re-append the event (director_mission_events_mission_sequence_key)

INSERT INTO public.director_strategic_plans (plan_id, objective_id, source_context_fingerprint, payload)
VALUES ('plan-legacy', 'obj-1', repeat('a', 64), '{}'::jsonb);

-- 1. planless admission
SELECT 'RESULT admit=' || public.stage_colony_mission(
    'ws-a', 'k1', 'mis_1', repeat('b', 64),
    '[{"task_id":"t1"},{"task_id":"t2"}]'::jsonb, 'scheduler', 'mission-intake.v1')::text;

-- 2. idempotent retry: same mission, no second row, no second event
SELECT 'RESULT retry=' || public.stage_colony_mission(
    'ws-a', 'k1', 'mis_1', repeat('b', 64),
    '[{"task_id":"t1"},{"task_id":"t2"}]'::jsonb, 'scheduler', 'mission-intake.v1')::text;

-- 3. key reuse with different content is refused
SELECT 'RESULT conflict=' || public.stage_colony_mission(
    'ws-a', 'k1', 'mis_1', repeat('c', 64), '[{"task_id":"t1"}]'::jsonb,
    'scheduler', 'mission-intake.v1')::text;

-- 4. malformed task sets are refused before any write
SELECT 'RESULT empty=' || public.stage_colony_mission(
    'ws-a', 'k3', 'mis_3', repeat('e', 64), '[]'::jsonb, 'scheduler', 'mission-intake.v1')::text;
SELECT 'RESULT dup=' || public.stage_colony_mission(
    'ws-a', 'k4', 'mis_4', repeat('f', 64), '[{"task_id":"t1"},{"task_id":"t1"}]'::jsonb,
    'scheduler', 'mission-intake.v1')::text;

-- 5. expectations
SELECT 'RESULT plan=' || coalesce(plan_id, 'NULL') || ' version=' || version
  FROM public.director_missions WHERE mission_id = 'mis_1';
SELECT 'RESULT events=' || coalesce(string_agg(
    event_type || '@' || sequence_number || ':' || actor_type, ',' ORDER BY sequence_number), 'none')
  FROM public.director_mission_events WHERE mission_id = 'mis_1';
SELECT 'RESULT counts=' || (SELECT count(*) FROM public.director_missions)
    || '/' || (SELECT count(*) FROM public.director_mission_admissions)
    || '/' || (SELECT count(*) FROM public.director_mission_events);
SELECT 'RESULT perm=' || has_function_privilege('service_role',
    'public.stage_colony_mission(text,text,text,text,jsonb,text,text)', 'EXECUTE')
    || '/' || has_function_privilege('anon',
    'public.stage_colony_mission(text,text,text,text,jsonb,text,text)', 'EXECUTE')
    || '/' || has_function_privilege('authenticated',
    'public.stage_colony_mission(text,text,text,text,jsonb,text,text)', 'EXECUTE');
