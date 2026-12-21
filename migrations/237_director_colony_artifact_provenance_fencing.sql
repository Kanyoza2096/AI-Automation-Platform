-- Migration 237: complete artifact provenance fencing on idempotent replay.
-- Applies after migrations 234 and 236; forward-only replacement of the artifact RPC.
-- The replacement RPCs enforce task-confined supersedes and provenance-stable
-- idempotent replays without requiring callers to reapply migration 234.

CREATE OR REPLACE FUNCTION public.publish_director_colony_artifact(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_entry_id TEXT,
    p_kind TEXT,
    p_author_role TEXT,
    p_author_agent_id TEXT,
    p_task_id TEXT,
    p_version INTEGER,
    p_content_ref TEXT,
    p_content_summary TEXT,
    p_content_digest TEXT,
    p_supersedes TEXT,
    p_provenance JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_colony_blackboard%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_entry_id IS NULL OR p_entry_id !~ '^[0-9a-f]{64}$'
       OR p_kind IS NULL OR p_kind NOT IN ('draft', 'critique', 'finding', 'revision', 'verdict', 'source')
       OR p_author_role IS NULL OR length(trim(p_author_role)) NOT BETWEEN 1 AND 128
       OR p_author_agent_id IS NULL OR length(p_author_agent_id) > 128
       OR p_task_id IS NULL OR length(trim(p_task_id)) NOT BETWEEN 1 AND 128
       OR p_version IS NULL OR p_version NOT BETWEEN 1 AND 1000
       OR p_content_ref IS NULL OR length(p_content_ref) > 512
       OR p_content_summary IS NULL OR length(p_content_summary) > 4000
       OR p_content_digest IS NULL OR p_content_digest !~ '^[0-9a-f]{64}$'
       OR p_supersedes IS NULL OR (p_supersedes <> '' AND p_supersedes !~ '^[0-9a-f]{64}$')
       OR p_provenance IS NULL OR jsonb_typeof(p_provenance) <> 'array'
       OR jsonb_array_length(p_provenance) > 20 THEN
        RAISE EXCEPTION 'director_colony_artifact_request_invalid';
    END IF;

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    IF NOT (v_mission.task_ids @> jsonb_build_array(p_task_id)) THEN
        RAISE EXCEPTION 'director_colony_task_outside_mission';
    END IF;

    SELECT * INTO v_existing
      FROM public.director_colony_blackboard
     WHERE entry_id = p_entry_id;
    IF FOUND THEN
        IF v_existing.mission_id <> p_mission_id
           OR v_existing.workspace_id <> p_workspace_id
           OR v_existing.kind <> p_kind
           OR v_existing.author_role <> p_author_role
           OR v_existing.task_id <> p_task_id
           OR v_existing.version <> p_version
           OR v_existing.author_agent_id <> p_author_agent_id
           OR v_existing.version <> p_version
           OR v_existing.content_ref <> p_content_ref
           OR v_existing.content_summary <> p_content_summary
           OR v_existing.content_digest <> p_content_digest
           OR v_existing.supersedes <> p_supersedes
           OR v_existing.provenance <> p_provenance THEN
            RAISE EXCEPTION 'director_colony_artifact_id_conflict';
        END IF;
        RETURN jsonb_build_object(
            'entry_id', v_existing.entry_id,
            'version', v_existing.version,
            'replayed', TRUE
        );
    END IF;

    IF p_version = 1 THEN
        IF EXISTS (
            SELECT 1 FROM public.director_colony_blackboard
             WHERE mission_id = p_mission_id
               AND kind = p_kind
               AND author_role = p_author_role
               AND task_id = p_task_id
        ) THEN
            RAISE EXCEPTION 'director_colony_artifact_version_conflict';
        END IF;
    ELSE
        IF NOT EXISTS (
            SELECT 1 FROM public.director_colony_blackboard
             WHERE mission_id = p_mission_id
               AND kind = p_kind
               AND author_role = p_author_role
               AND task_id = p_task_id
               AND version = p_version - 1
        ) THEN
            RAISE EXCEPTION 'director_colony_artifact_version_gap';
        END IF;
    END IF;

    IF p_supersedes <> '' THEN
        SELECT * INTO v_existing
          FROM public.director_colony_blackboard
         WHERE entry_id = p_supersedes
           AND mission_id = p_mission_id
           AND workspace_id = p_workspace_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_colony_artifact_supersedes_unknown';
        END IF;
        IF v_existing.task_id <> p_task_id THEN
            RAISE EXCEPTION 'director_colony_artifact_supersedes_cross_task';
        END IF;
    END IF;

    INSERT INTO public.director_colony_blackboard (
        entry_id, mission_id, workspace_id, kind, author_role, author_agent_id,
        task_id, version, content_ref, content_summary, content_digest,
        supersedes, provenance
    ) VALUES (
        p_entry_id, p_mission_id, p_workspace_id, p_kind, p_author_role, p_author_agent_id,
        p_task_id, p_version, p_content_ref, p_content_summary, p_content_digest,
        p_supersedes, p_provenance
    );

    RETURN jsonb_build_object(
        'entry_id', p_entry_id,
        'version', p_version,
        'replayed', FALSE
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.publish_director_colony_signal(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_signal_id TEXT,
    p_kind TEXT,
    p_task_id TEXT,
    p_author_role TEXT,
    p_author_agent_id TEXT,
    p_summary TEXT,
    p_resolves_signal_id TEXT,
    p_evidence_ref TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_colony_signals%ROWTYPE;
    v_target public.director_colony_signals%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_signal_id IS NULL OR p_signal_id !~ '^[0-9a-f]{64}$'
       OR p_kind IS NULL OR p_kind NOT IN ('discovery', 'blocker', 'resolution')
       OR p_task_id IS NULL OR length(p_task_id) > 128
       OR p_author_role IS NULL OR length(p_author_role) > 128
       OR p_author_agent_id IS NULL OR length(p_author_agent_id) > 128
       OR p_summary IS NULL OR length(trim(p_summary)) NOT BETWEEN 1 AND 2000
       OR p_resolves_signal_id IS NULL
       OR (p_resolves_signal_id <> '' AND p_resolves_signal_id !~ '^[0-9a-f]{64}$')
       OR p_evidence_ref IS NULL OR length(p_evidence_ref) > 512 THEN
        RAISE EXCEPTION 'director_colony_signal_request_invalid';
    END IF;

    IF p_kind = 'resolution' AND p_resolves_signal_id = '' THEN
        RAISE EXCEPTION 'director_colony_resolution_target_required';
    END IF;
    IF p_kind <> 'resolution' AND p_resolves_signal_id <> '' THEN
        RAISE EXCEPTION 'director_colony_only_resolution_may_resolve';
    END IF;

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    IF p_task_id <> '' AND NOT (v_mission.task_ids @> jsonb_build_array(p_task_id)) THEN
        RAISE EXCEPTION 'director_colony_task_outside_mission';
    END IF;

    SELECT * INTO v_existing
      FROM public.director_colony_signals
     WHERE signal_id = p_signal_id;
    IF FOUND THEN
        IF v_existing.mission_id <> p_mission_id
           OR v_existing.workspace_id <> p_workspace_id
           OR v_existing.kind <> p_kind
           OR v_existing.task_id <> p_task_id
           OR v_existing.author_role <> p_author_role
           OR v_existing.author_agent_id <> p_author_agent_id
           OR v_existing.summary <> p_summary
           OR v_existing.resolves_signal_id <> p_resolves_signal_id
           OR v_existing.evidence_ref <> p_evidence_ref THEN
            RAISE EXCEPTION 'director_colony_signal_id_conflict';
        END IF;
        RETURN jsonb_build_object('signal_id', v_existing.signal_id, 'replayed', TRUE);
    END IF;

    IF p_kind = 'resolution' THEN
        SELECT * INTO v_target
          FROM public.director_colony_signals
         WHERE signal_id = p_resolves_signal_id
           AND mission_id = p_mission_id
           AND kind = 'blocker';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_colony_resolution_target_unknown';
        END IF;
        IF EXISTS (
            SELECT 1 FROM public.director_colony_signals
             WHERE mission_id = p_mission_id
               AND kind = 'resolution'
               AND resolves_signal_id = p_resolves_signal_id
        ) THEN
            RAISE EXCEPTION 'director_colony_blocker_already_resolved';
        END IF;
    END IF;

    INSERT INTO public.director_colony_signals (
        signal_id, mission_id, workspace_id, kind, task_id, author_role,
        author_agent_id, summary, resolves_signal_id, evidence_ref
    ) VALUES (
        p_signal_id, p_mission_id, p_workspace_id, p_kind, p_task_id, p_author_role,
        p_author_agent_id, p_summary, p_resolves_signal_id, p_evidence_ref
    );

    RETURN jsonb_build_object('signal_id', p_signal_id, 'replayed', FALSE);
END;
$function$;
