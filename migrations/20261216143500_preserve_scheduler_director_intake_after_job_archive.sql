-- Preserve scheduler-to-Director intake when an unstarted source job is archived.
-- A matching immutable archive snapshot is accepted only when the exact durable
-- Scheduler event predates the archive. This never restores or re-queues the job.

CREATE OR REPLACE FUNCTION public.record_director_scheduled_mission_request(
    p_request JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_workspace TEXT;
    v_brand TEXT;
    v_request_id TEXT;
    v_automation_job_id TEXT;
    v_job_id TEXT;
    v_automation_key TEXT;
    v_idempotency_key TEXT;
    v_fingerprint TEXT;
    v_correlation TEXT;
    v_existing public.director_scheduled_mission_requests%ROWTYPE;
    v_inserted public.director_scheduled_mission_requests%ROWTYPE;
BEGIN
    IF jsonb_typeof(p_request) IS DISTINCT FROM 'object'
       OR p_request->>'schema_version' IS DISTINCT FROM
            'kdo.director.scheduled-content-mission-request.v1' THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_schema_invalid');
    END IF;

    v_workspace := NULLIF(btrim(p_request->>'workspace_id'), '');
    v_brand := NULLIF(btrim(p_request->>'brand_id'), '');
    v_request_id := NULLIF(btrim(p_request->>'request_id'), '');
    v_automation_job_id := NULLIF(btrim(p_request->>'automation_job_id'), '');
    v_job_id := NULLIF(btrim(p_request->>'job_id'), '');
    v_automation_key := NULLIF(btrim(p_request->>'automation_job_idempotency_key'), '');
    v_idempotency_key := NULLIF(btrim(p_request->>'idempotency_key'), '');
    v_fingerprint := NULLIF(btrim(p_request->>'request_fingerprint'), '');
    v_correlation := NULLIF(btrim(p_request->>'correlation_id'), '');

    IF v_workspace IS NULL OR lower(v_workspace) IN ('default', 'unbound', 'platform')
       OR v_brand IS NULL OR v_request_id IS NULL
       OR v_automation_job_id IS NULL OR v_job_id IS NULL
       OR v_automation_key IS NULL OR v_idempotency_key IS NULL
       OR v_correlation IS NULL OR v_fingerprint IS NULL
       OR v_fingerprint !~ '^[0-9a-f]{64}$'
       OR length(v_idempotency_key) > 190
       OR v_idempotency_key <> 'scheduled-content:' || v_automation_key THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_invalid');
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.brands b
        WHERE b.id::text = v_brand AND b.workspace_id::text = v_workspace
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'brand_workspace_mismatch');
    END IF;

    -- Once a request receipt exists, replay it by its immutable workspace and
    -- idempotency identity. The source job may legitimately have been archived
    -- after the first successful intake.
    SELECT * INTO v_existing
      FROM public.director_scheduled_mission_requests
     WHERE workspace_id = v_workspace
       AND idempotency_key = v_idempotency_key
     FOR UPDATE;

    IF FOUND THEN
        IF v_existing.request_id <> v_request_id
           OR v_existing.request_fingerprint <> v_fingerprint
           OR v_existing.brand_id <> v_brand
           OR v_existing.automation_job_id <> v_automation_job_id
           OR v_existing.job_id <> v_job_id
           OR v_existing.automation_job_idempotency_key <> v_automation_key
           OR v_existing.correlation_id <> v_correlation THEN
            RETURN jsonb_build_object('received', false, 'error', 'idempotency_fingerprint_conflict');
        END IF;

        RETURN jsonb_build_object(
            'received', true, 'replayed', true,
            'request_id', v_existing.request_id, 'status', v_existing.status
        );
    END IF;

    -- A live job remains the primary source of truth. If it has been removed,
    -- accept only the immutable archive of a never-started CREATED scheduled
    -- content job, with every identity field matching and the exact durable
    -- scheduler event demonstrably created before the archive.
    IF EXISTS (
        SELECT 1 FROM public.automation_jobs j
         WHERE j.id::text = v_automation_job_id
    ) THEN
        -- A live row always takes precedence. Never let an old archive snapshot
        -- override a present row whose scope or state is now invalid.
        IF NOT EXISTS (
            SELECT 1 FROM public.automation_jobs j
             WHERE j.id::text = v_automation_job_id
               AND j.workspace_id::text = v_workspace
               AND j.brand_id::text = v_brand
               AND j.job_id::text = v_job_id
               AND j.idempotency_key::text = v_automation_key
               AND upper(j.status::text) NOT IN ('PUBLISHED', 'FAILED', 'CANCELLED')
        ) THEN
            RETURN jsonb_build_object('received', false, 'error', 'automation_job_scope_or_state_mismatch');
        END IF;
    ELSIF NOT EXISTS (
        SELECT 1
          FROM public.automation_job_recovery_archive a
         WHERE a.job_id = v_job_id
           AND a.idempotency_key = v_automation_key
           AND a.workspace_id = v_workspace
           AND a.brand_id = v_brand
           AND a.archive_reason = 'abandoned_unstarted_created'
           AND a.attempt_count = 0
           AND a.archived_job->>'id' = v_automation_job_id
           AND a.archived_job->>'job_id' = v_job_id
           AND a.archived_job->>'idempotency_key' = v_automation_key
           AND a.archived_job->>'workspace_id' = v_workspace
           AND a.archived_job->>'brand_id' = v_brand
           AND upper(COALESCE(a.archived_job->>'status', '')) = 'CREATED'
           AND a.archived_job->>'source' = 'scheduled'
           AND lower(COALESCE(a.archived_job->>'workflow_type', '')) = 'content_publish'
           AND a.archived_job->>'attempt_count' = '0'
           AND a.archived_job->>'started_at' IS NULL
           AND a.archived_job->>'completed_at' IS NULL
           AND a.archived_job->>'decision_id' IS NULL
           AND a.archived_job->>'platform_post_id' IS NULL
           AND a.archived_job->>'result' IS NULL
           AND a.archived_job->>'last_error_code' IS NULL
           AND a.archived_job->>'last_error' IS NULL
           AND a.archived_job->>'scheduled_for' IS NOT NULL
           AND EXISTS (
               SELECT 1
                 FROM pg_timezone_names z
                WHERE z.name = p_request->'scheduled_slot'->>'timezone'
           )
           AND (a.archived_job->>'scheduled_for')::timestamptz =
               (
                   (
                       (p_request->'scheduled_slot'->>'date')::date
                       + make_interval(hours => (p_request->'scheduled_slot'->>'hour')::integer)
                   ) AT TIME ZONE (p_request->'scheduled_slot'->>'timezone')
               )
           AND EXISTS (
               SELECT 1
                 FROM public.events e
                WHERE e.event_name = 'director.scheduled_content_mission.requested'
                  AND e.payload->>'request_id' = v_request_id
                  AND e.payload->>'request_fingerprint' = v_fingerprint
                  AND e.payload->>'automation_job_id' = v_automation_job_id
                  AND e.payload->>'job_id' = v_job_id
                  AND e.payload->>'automation_job_idempotency_key' = v_automation_key
                  AND e.payload->>'idempotency_key' = v_idempotency_key
                  AND e.payload->>'workspace_id' = v_workspace
                  AND e.payload->>'brand_id' = v_brand
                  AND e.created_at <= a.archived_at
           )
    ) THEN
        RETURN jsonb_build_object('received', false, 'error', 'automation_job_scope_or_state_mismatch');
    END IF;

    INSERT INTO public.director_scheduled_mission_requests (
        request_id, workspace_id, brand_id, automation_job_id, job_id,
        automation_job_idempotency_key, idempotency_key,
        request_fingerprint, correlation_id, payload, status
    ) VALUES (
        v_request_id, v_workspace, v_brand, v_automation_job_id, v_job_id,
        v_automation_key, v_idempotency_key,
        v_fingerprint, v_correlation, p_request, 'received'
    )
    ON CONFLICT DO NOTHING
    RETURNING * INTO v_inserted;

    IF FOUND THEN
        RETURN jsonb_build_object(
            'received', true, 'replayed', false,
            'request_id', v_inserted.request_id, 'status', v_inserted.status
        );
    END IF;

    SELECT * INTO v_existing
      FROM public.director_scheduled_mission_requests
     WHERE workspace_id = v_workspace AND idempotency_key = v_idempotency_key
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('received', false, 'error', 'request_identity_conflict');
    END IF;

    IF v_existing.request_id <> v_request_id
       OR v_existing.request_fingerprint <> v_fingerprint
       OR v_existing.brand_id <> v_brand
       OR v_existing.automation_job_id <> v_automation_job_id
       OR v_existing.job_id <> v_job_id
       OR v_existing.automation_job_idempotency_key <> v_automation_key
       OR v_existing.correlation_id <> v_correlation THEN
        RETURN jsonb_build_object('received', false, 'error', 'idempotency_fingerprint_conflict');
    END IF;

    RETURN jsonb_build_object(
        'received', true, 'replayed', true,
        'request_id', v_existing.request_id, 'status', v_existing.status
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_scheduled_mission_request(JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_director_scheduled_mission_request(JSONB)
    TO service_role;

COMMENT ON FUNCTION public.record_director_scheduled_mission_request(JSONB) IS
'Persists a workspace-scoped Scheduler-to-Director request. Replays use the immutable inbox receipt; a removed source job is accepted only from an exact never-started archive snapshot bound to a prior durable Scheduler event.';
