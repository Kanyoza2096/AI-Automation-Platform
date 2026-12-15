-- Autonomous Job Lifecycle Health Recovery
-- Extends the FAILED-only sweep to cover expired unstarted scheduled work and
-- bounded detection of genuinely abandoned active workers. Ambiguous publish
-- outcomes remain untouched and visible for reconciliation.

CREATE OR REPLACE FUNCTION public.sweep_expired_unstarted_scheduled_jobs(
    p_batch_size INTEGER DEFAULT 25,
    p_min_age_minutes INTEGER DEFAULT 360
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_job public.automation_jobs%ROWTYPE;
    v_limit INTEGER := GREATEST(1, LEAST(COALESCE(p_batch_size, 25), 100));
    v_age INTEGER := GREATEST(60, LEAST(COALESCE(p_min_age_minutes, 360), 10080));
    v_archived TEXT[] := ARRAY[]::TEXT[];
    v_protected TEXT[] := ARRAY[]::TEXT[];
    v_reasons JSONB := '{}'::JSONB;
    v_has_evidence_surfaces BOOLEAN;
    v_has_more BOOLEAN := FALSE;
BEGIN
    IF COALESCE(auth.jwt() ->> 'role', '') <> 'service_role' THEN
        RAISE EXCEPTION 'service_role_required' USING ERRCODE = '42501';
    END IF;

    -- Absence can only be proven when every durable side-effect surface is
    -- queryable. A missing relation/column or failed query must fail closed.
    v_has_evidence_surfaces :=
        public.failed_job_sweep_relation_has_columns(
            to_regclass('public.publish_outbox'),
            ARRAY['automation_job_id', 'idempotency_key', 'workspace_id', 'brand_id']
        )
        AND public.failed_job_sweep_relation_has_columns(
            to_regclass('public.action_outbox'),
            ARRAY['parameters', 'idempotency_key']
        )
        AND public.failed_job_sweep_relation_has_columns(
            to_regclass('public.external_execution_ledger'),
            ARRAY['idempotency_key']
        )
        AND to_regclass('public.workflow_checkpoints') IS NOT NULL;

    IF NOT v_has_evidence_surfaces THEN
        RETURN jsonb_build_object(
            'status', 'completed',
            'archived_count', 0,
            'protected_count', 0,
            'scanned_count', 0,
            'has_more', false,
            'reason_counts', jsonb_build_object('protected:evidence_surface_unavailable', 1)
        );
    END IF;

    FOR v_job IN
        SELECT j.*
          FROM public.automation_jobs j
         WHERE j.status IN ('CREATED', 'QUEUED')
           AND lower(COALESCE(j.source, '')) = 'scheduled'
           AND lower(COALESCE(j.workflow_type, '')) = 'content_publish'
           AND COALESCE(j.attempt_count, 0) = 0
           AND j.started_at IS NULL
           AND j.completed_at IS NULL
           AND j.decision_id IS NULL
           AND j.platform_post_id IS NULL
           AND j.result IS NULL
           AND j.last_error_code IS NULL
           AND j.scheduled_for IS NOT NULL
           AND j.scheduled_for <= now() - make_interval(mins => v_age)
           AND j.created_at <= now() - make_interval(mins => v_age)
           AND NOT EXISTS (
               SELECT 1
                 FROM public.workflow_checkpoints c
                WHERE c.automation_job_id = j.job_id
                  AND c.workspace_id = j.workspace_id
                  AND c.brand_id = j.brand_id
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.publish_outbox p
                WHERE p.workspace_id = j.workspace_id
                  AND p.brand_id = j.brand_id
                  AND (p.automation_job_id = j.job_id OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' = j.job_id
                   OR a.idempotency_key = j.idempotency_key
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.external_execution_ledger e
                WHERE e.idempotency_key = j.idempotency_key
           )
         ORDER BY j.updated_at ASC, j.id ASC
         LIMIT v_limit
         FOR UPDATE OF j SKIP LOCKED
    LOOP
        BEGIN
            INSERT INTO public.automation_job_recovery_archive (
                job_id, idempotency_key, workspace_id, brand_id, attempt_count,
                max_attempts, last_error_code, last_error, archived_job,
                archive_reason, archive_reason_code, archived_checkpoint, checkpoint_id
            ) VALUES (
                v_job.job_id, v_job.idempotency_key, v_job.workspace_id, v_job.brand_id,
                v_job.attempt_count, v_job.max_attempts, v_job.last_error_code,
                v_job.last_error, to_jsonb(v_job),
                'expired_unstarted_scheduled_job',
                'unstarted_schedule_expired_no_execution_evidence',
                NULL, NULL
            )
            ON CONFLICT (job_id) DO NOTHING;
        EXCEPTION WHEN unique_violation THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:archive_conflict'],
                to_jsonb(COALESCE((v_reasons->>'protected:archive_conflict')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END;

        -- Delete only if the archive row is the exact same logical job.
        IF NOT EXISTS (
            SELECT 1
              FROM public.automation_job_recovery_archive a
             WHERE a.job_id = v_job.job_id
               AND a.idempotency_key = v_job.idempotency_key
               AND a.workspace_id = v_job.workspace_id
               AND a.brand_id = v_job.brand_id
        ) THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:archive_conflict'],
                to_jsonb(COALESCE((v_reasons->>'protected:archive_conflict')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        DELETE FROM public.automation_jobs
         WHERE id = v_job.id
           AND job_id = v_job.job_id
           AND idempotency_key = v_job.idempotency_key
           AND status IN ('CREATED', 'QUEUED')
           AND attempt_count = 0
           AND started_at IS NULL
           AND platform_post_id IS NULL;
        IF FOUND THEN
            v_archived := array_append(v_archived, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['archived:unstarted_schedule_expired_no_execution_evidence'],
                to_jsonb(COALESCE((v_reasons->>'archived:unstarted_schedule_expired_no_execution_evidence')::INTEGER, 0) + 1), true
            );
        END IF;
    END LOOP;

    SELECT EXISTS (
        SELECT 1
          FROM public.automation_jobs j
         WHERE j.status IN ('CREATED', 'QUEUED')
           AND lower(COALESCE(j.source, '')) = 'scheduled'
           AND lower(COALESCE(j.workflow_type, '')) = 'content_publish'
           AND COALESCE(j.attempt_count, 0) = 0
           AND j.started_at IS NULL
           AND j.completed_at IS NULL
           AND j.decision_id IS NULL
           AND j.platform_post_id IS NULL
           AND j.result IS NULL
           AND j.last_error_code IS NULL
           AND j.scheduled_for IS NOT NULL
           AND j.scheduled_for <= now() - make_interval(mins => v_age)
           AND j.created_at <= now() - make_interval(mins => v_age)
           AND NOT EXISTS (SELECT 1 FROM public.workflow_checkpoints c WHERE c.automation_job_id=j.job_id AND c.workspace_id=j.workspace_id AND c.brand_id=j.brand_id)
           AND NOT EXISTS (SELECT 1 FROM public.publish_outbox p WHERE p.workspace_id=j.workspace_id AND p.brand_id=j.brand_id AND (p.automation_job_id=j.job_id OR p.idempotency_key=j.idempotency_key))
           AND NOT EXISTS (SELECT 1 FROM public.action_outbox a WHERE a.parameters->>'automation_job_id'=j.job_id OR a.idempotency_key=j.idempotency_key)
           AND NOT EXISTS (SELECT 1 FROM public.external_execution_ledger e WHERE e.idempotency_key=j.idempotency_key)
    ) INTO v_has_more;

    RETURN jsonb_build_object(
        'status', 'completed',
        'archived', to_jsonb(v_archived),
        'protected', to_jsonb(v_protected),
        'archived_count', cardinality(v_archived),
        'protected_count', cardinality(v_protected),
        'scanned_count', cardinality(v_archived) + cardinality(v_protected),
        'has_more', v_has_more,
        'reason_counts', v_reasons
    );
END;
$$;

REVOKE ALL ON FUNCTION public.sweep_expired_unstarted_scheduled_jobs(INTEGER, INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sweep_expired_unstarted_scheduled_jobs(INTEGER, INTEGER)
    TO service_role;

COMMENT ON FUNCTION public.sweep_expired_unstarted_scheduled_jobs(INTEGER, INTEGER) IS
'Archives only expired scheduled content jobs that provably never started and have no checkpoint, provider, outbox, or external execution evidence. Ambiguous and active jobs are preserved.';

CREATE OR REPLACE FUNCTION public.mark_expired_active_automation_jobs_stale(
    p_stale_minutes INTEGER DEFAULT 15,
    p_batch_size INTEGER DEFAULT 25
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_job public.automation_jobs%ROWTYPE;
    v_limit INTEGER := GREATEST(1, LEAST(COALESCE(p_batch_size, 25), 100));
    v_age INTEGER := GREATEST(15, LEAST(COALESCE(p_stale_minutes, 15), 1440));
    v_marked TEXT[] := ARRAY[]::TEXT[];
BEGIN
    IF COALESCE(auth.jwt() ->> 'role', '') <> 'service_role' THEN
        RAISE EXCEPTION 'service_role_required' USING ERRCODE = '42501';
    END IF;

    FOR v_job IN
        SELECT *
          FROM public.automation_jobs
         WHERE status IN ('RUNNING', 'GENERATING', 'RENDERING', 'PUBLISHING')
           AND updated_at < now() - make_interval(mins => v_age)
         ORDER BY updated_at ASC, id ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    LOOP
        UPDATE public.automation_jobs
           SET status = 'STALE',
               last_error = 'Worker heartbeat expired; job moved to reconciliation',
               last_error_code = 'STALE_JOB',
               updated_at = now()
         WHERE id = v_job.id
           AND status = v_job.status
           AND updated_at = v_job.updated_at;
        IF FOUND THEN
            v_marked := array_append(v_marked, v_job.job_id);
        END IF;
    END LOOP;

    RETURN jsonb_build_object(
        'status', 'completed',
        'marked_stale', to_jsonb(v_marked),
        'marked_stale_count', cardinality(v_marked),
        'scanned_count', cardinality(v_marked)
    );
END;
$$;

REVOKE ALL ON FUNCTION public.mark_expired_active_automation_jobs_stale(INTEGER, INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.mark_expired_active_automation_jobs_stale(INTEGER, INTEGER)
    TO service_role;

COMMENT ON FUNCTION public.mark_expired_active_automation_jobs_stale(INTEGER, INTEGER) IS
'Moves bounded, heartbeat-expired active jobs to STALE for reconciliation. It never retries, archives, or deletes active work.';

-- STALE and RETRY_PENDING have their own explicit health thresholds. They are
-- not active workers and must not distort the active-worker age metric.
CREATE OR REPLACE FUNCTION public.get_job_stats(p_brand_id TEXT DEFAULT NULL)
RETURNS JSON
LANGUAGE plpgsql
STABLE
SET search_path = public, extensions, pg_temp
AS $$
DECLARE
    today_cutoff TIMESTAMP;
    result JSON;
BEGIN
    today_cutoff := date_trunc('day', now() AT TIME ZONE 'UTC');

    SELECT json_build_object(
        'today', (
            SELECT json_build_object(
                'total', COUNT(*),
                'published', COUNT(*) FILTER (WHERE status = 'PUBLISHED'),
                'failed', COUNT(*) FILTER (WHERE status = 'FAILED'),
                'retrying', COUNT(*) FILTER (WHERE status = 'RETRY_PENDING'),
                'active', COUNT(*) FILTER (WHERE status IN (
                    'CREATED', 'QUEUED', 'RUNNING', 'GENERATING', 'VALIDATING',
                    'RENDERING', 'READY', 'PUBLISHING', 'RETRY_PENDING', 'STALE'
                ))
            )
            FROM public.automation_jobs
            WHERE created_at >= today_cutoff
              AND (p_brand_id IS NULL OR brand_id = p_brand_id)
        ),
        'status_counts', (
            SELECT COALESCE(json_object_agg(status, count), '{}'::json)
            FROM (
                SELECT status, COUNT(*) AS count
                FROM public.automation_jobs
                WHERE (p_brand_id IS NULL OR brand_id = p_brand_id)
                GROUP BY status
            ) counts
        ),
        'active_jobs', (
            SELECT COUNT(*)
            FROM public.automation_jobs
            WHERE status IN (
                'CREATED', 'QUEUED', 'RUNNING', 'GENERATING', 'VALIDATING',
                'RENDERING', 'READY', 'PUBLISHING', 'RETRY_PENDING', 'STALE'
            )
              AND (p_brand_id IS NULL OR brand_id = p_brand_id)
        ),
        'oldest_active_minutes', (
            SELECT COALESCE(
                EXTRACT(EPOCH FROM (now() - MIN(updated_at))) / 60,
                0
            )
            FROM public.automation_jobs
            WHERE status IN (
                'CREATED', 'QUEUED', 'RUNNING', 'GENERATING', 'VALIDATING',
                'RENDERING', 'READY', 'PUBLISHING'
            )
              AND (p_brand_id IS NULL OR brand_id = p_brand_id)
        )
    ) INTO result;

    RETURN result;
END;
$$;

COMMENT ON FUNCTION public.get_job_stats(TEXT) IS
'Returns queue counts and active worker age. STALE and RETRY_PENDING are counted separately and excluded from active-worker age.';
