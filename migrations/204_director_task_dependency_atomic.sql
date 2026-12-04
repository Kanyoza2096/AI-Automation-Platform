BEGIN;

CREATE OR REPLACE FUNCTION public.add_director_task_dependency_atomic(
    p_task_id text,
    p_dependency_id text,
    p_scope_type text,
    p_workspace_id text,
    p_new_mission_id text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    task_row public.director_tasks%ROWTYPE;
    dependency_row public.director_tasks%ROWTYPE;
    updated_task public.director_tasks%ROWTYPE;
    updated_dependency public.director_tasks%ROWTYPE;
    task_mission_id text;
    dependency_mission_id text;
    resolved_mission_id text;
    already_linked boolean;
    creates_cycle boolean := false;
    corrupt_cycle boolean := false;
    traversal_limit_hit boolean := false;
    dangling_edge boolean := false;
    malformed_graph boolean := false;
    changed boolean := false;
    task_payload jsonb;
    dependency_payload jsonb;
BEGIN
    IF p_task_id IS NULL OR btrim(p_task_id) = ''
       OR p_dependency_id IS NULL OR btrim(p_dependency_id) = ''
       OR p_task_id = p_dependency_id
       OR p_new_mission_id IS NULL OR btrim(p_new_mission_id) = '' THEN
        RAISE EXCEPTION 'task_dependency_identity_invalid';
    END IF;

    IF p_scope_type IS NULL
       OR p_scope_type NOT IN ('workspace', 'platform')
       OR (p_scope_type = 'workspace' AND (p_workspace_id IS NULL OR btrim(p_workspace_id) = ''))
       OR (p_scope_type = 'platform' AND p_workspace_id IS NOT NULL) THEN
        RAISE EXCEPTION 'task_dependency_scope_invalid';
    END IF;

    -- Serialize all graph mutations within one ownership scope. This prevents
    -- two independent workers from concurrently adding opposite edges.
    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'director-task-dependency:' || p_scope_type || ':' || coalesce(p_workspace_id, 'platform'),
            0::bigint
        )
    );

    SELECT * INTO task_row
      FROM public.director_tasks
     WHERE id = p_task_id
       AND scope_type = p_scope_type
       AND workspace_id IS NOT DISTINCT FROM p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'task_dependency_dependent_not_found_in_scope';
    END IF;

    SELECT * INTO dependency_row
      FROM public.director_tasks
     WHERE id = p_dependency_id
       AND scope_type = p_scope_type
       AND workspace_id IS NOT DISTINCT FROM p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'task_dependency_prerequisite_not_found_in_scope';
    END IF;

    IF task_row.status NOT IN ('planned', 'approval_required', 'approved') THEN
        RAISE EXCEPTION 'task_dependency_dependent_already_executing';
    END IF;

    IF jsonb_typeof(coalesce(task_row.payload, '{}'::jsonb)) <> 'object'
       OR jsonb_typeof(coalesce(dependency_row.payload, '{}'::jsonb)) <> 'object'
       OR jsonb_typeof(coalesce(task_row.payload->'depends_on', '[]'::jsonb)) <> 'array'
       OR jsonb_typeof(coalesce(dependency_row.payload->'depends_on', '[]'::jsonb)) <> 'array' THEN
        RAISE EXCEPTION 'task_dependency_graph_malformed';
    END IF;

    task_mission_id := nullif(task_row.payload->>'mission_id', '');
    dependency_mission_id := nullif(dependency_row.payload->>'mission_id', '');
    IF task_mission_id IS NOT NULL
       AND dependency_mission_id IS NOT NULL
       AND task_mission_id <> dependency_mission_id THEN
        RAISE EXCEPTION 'task_dependency_mission_mismatch';
    END IF;

    resolved_mission_id := coalesce(
        task_mission_id,
        dependency_mission_id,
        p_new_mission_id
    );
    already_linked := coalesce(task_row.payload->'depends_on', '[]'::jsonb)
        @> jsonb_build_array(p_dependency_id);

    IF NOT already_linked THEN
        WITH RECURSIVE walk(task_id, path, cycle, depth) AS (
            SELECT p_dependency_id, ARRAY[p_dependency_id]::text[], false, 1
            UNION ALL
            SELECT edge.dependency_id,
                   array_append(w.path, edge.dependency_id),
                   edge.dependency_id = ANY(w.path),
                   w.depth + 1
              FROM walk w
              JOIN public.director_tasks node
                ON node.id = w.task_id
               AND node.scope_type = p_scope_type
               AND node.workspace_id IS NOT DISTINCT FROM p_workspace_id
              CROSS JOIN LATERAL jsonb_array_elements_text(
                  CASE
                    WHEN node.payload ? 'depends_on'
                         AND jsonb_typeof(node.payload->'depends_on') = 'array'
                      THEN node.payload->'depends_on'
                    ELSE '[]'::jsonb
                  END
              ) AS edge(dependency_id)
             WHERE NOT w.cycle
               AND w.depth < 2000
        ),
        inspected AS (
            SELECT w.task_id, w.cycle, w.depth,
                   node.id AS found_id,
                   node.payload ? 'depends_on' AS has_edges,
                   jsonb_typeof(node.payload->'depends_on') AS edge_type
              FROM walk w
              LEFT JOIN public.director_tasks node
                ON node.id = w.task_id
               AND node.scope_type = p_scope_type
               AND node.workspace_id IS NOT DISTINCT FROM p_workspace_id
        )
        SELECT
            coalesce(bool_or(task_id = p_task_id), false),
            coalesce(bool_or(cycle), false),
            coalesce(bool_or(depth >= 2000), false),
            coalesce(bool_or(found_id IS NULL), false),
            coalesce(bool_or(found_id IS NOT NULL AND has_edges AND edge_type <> 'array'), false)
        INTO creates_cycle, corrupt_cycle, traversal_limit_hit, dangling_edge, malformed_graph
        FROM inspected;

        IF traversal_limit_hit THEN
            RAISE EXCEPTION 'task_dependency_graph_traversal_limit';
        END IF;
        IF dangling_edge OR malformed_graph OR corrupt_cycle THEN
            RAISE EXCEPTION 'task_dependency_graph_incomplete';
        END IF;
        IF creates_cycle THEN
            RAISE EXCEPTION 'task_dependency_would_create_cycle';
        END IF;
    END IF;

    task_payload := jsonb_set(
        coalesce(task_row.payload, '{}'::jsonb),
        '{mission_id}',
        to_jsonb(resolved_mission_id),
        true
    );
    IF NOT already_linked THEN
        task_payload := jsonb_set(
            task_payload,
            '{depends_on}',
            coalesce(task_payload->'depends_on', '[]'::jsonb) || jsonb_build_array(p_dependency_id),
            true
        );
    END IF;
    dependency_payload := jsonb_set(
        coalesce(dependency_row.payload, '{}'::jsonb),
        '{mission_id}',
        to_jsonb(resolved_mission_id),
        true
    );

    changed := NOT already_linked
        OR task_mission_id IS DISTINCT FROM resolved_mission_id
        OR dependency_mission_id IS DISTINCT FROM resolved_mission_id;

    UPDATE public.director_tasks
       SET payload = task_payload
     WHERE id = p_task_id
     RETURNING * INTO updated_task;

    UPDATE public.director_tasks
       SET payload = dependency_payload
     WHERE id = p_dependency_id
     RETURNING * INTO updated_dependency;

    RETURN jsonb_build_object(
        'changed', changed,
        'mission_id', resolved_mission_id,
        'task', to_jsonb(updated_task),
        'dependency', to_jsonb(updated_dependency)
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.add_director_task_dependency_atomic(text, text, text, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.add_director_task_dependency_atomic(text, text, text, text, text)
    TO service_role;

COMMIT;
