-- Reconcile scheduled jobs that a worker abandoned before any external action.
--
-- A scheduled content_publish job can be claimed RUNNING, create a workflow
-- checkpoint at its first step, and then lose its worker (deploy restart, OOM,
-- host eviction). The heartbeat reaper moves the row to STALE/STALE_JOB. Until
-- now no recovery lane matched that shape:
--
--   * sweep_failed_automation_jobs only scans FAILED rows;
--   * sweep_expired_unstarted_scheduled_jobs only scans CREATED/QUEUED rows
--     that have no checkpoint at all;
--   * sweep_unrestorable_held_publish_jobs only matches a checkpoint held
--     immediately before the publish step.
--
-- The row therefore stayed STALE forever and held JobStatsService permanently
-- degraded (HEALTH_DEGRADED_STALE = 5).
--
-- This lane terminalises ONLY the provably safe shape. It never requeues, never
-- executes a workflow, and never republishes. A row is eligible only when every
-- condition below holds; anything else is preserved for operator reconciliation:
--
--   1. The row is STALE with last_error_code='STALE_JOB' (heartbeat expiry, not
--      a deliberate checkpoint hold such as LEGACY_PUBLISH_FENCED).
--   2. It is a scheduled content_publish slot with no provider post id and no
--      publish evidence in its result.
--   3. Exactly one workflow_checkpoint exists and it is in_progress with
--      current_step_state='running' (the vanished-worker cursor). Two or more
--      checkpoints matching the coarse job identity are ambiguous: the row is
--      protected, never reduced to one with LIMIT 1. The single candidate must
--      also carry automation_job_pk = automation_jobs.id exactly: a NULL, empty
--      or otherwise mismatched primary key is a distinct identity and is
--      protected, never accepted as a wildcard match.
--   4. external_action_state is empty: before_step() records 'starting' for an
--      external-action step in the same compare-and-set as 'running', so an
--      empty map proves no external step was ever started.
--   5. The cursor is not at the publish step and neither completed_steps nor
--      step_outputs mention publish.
--   6. completed_steps is an exact prefix of step_order, the cursor is
--      contiguous, and every completed step output is restorable.
--   7. publish_outbox, action_outbox and external_execution_ledger are all
--      queryable and contain no row for this job/slot. A lookup failure holds.
--
-- Disposition: snapshot the row and checkpoint into
-- automation_job_recovery_archive (preserving the idempotency key so the slot
-- can never be recreated and published later), invalidate the checkpoint with a
-- version bump so a partitioned-but-alive worker can never advance it, then
-- remove the live STALE row in the same transaction.

CREATE OR REPLACE FUNCTION public.sweep_abandoned_pre_side_effect_stale_jobs(
    p_batch_size INTEGER DEFAULT 25,
    p_after_updated_at TIMESTAMPTZ DEFAULT NULL,
    p_after_id TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_job public.automation_jobs%ROWTYPE;
    v_checkpoint public.workflow_checkpoints%ROWTYPE;
    v_limit INTEGER := GREATEST(1, LEAST(COALESCE(p_batch_size, 25), 100));
    v_archived TEXT[] := ARRAY[]::TEXT[];
    v_protected TEXT[] := ARRAY[]::TEXT[];
    v_reasons JSONB := '{}'::JSONB;
    v_has_evidence_surfaces BOOLEAN;
    v_inserted INTEGER := 0;
    v_checkpoint_count INTEGER;
    v_exact_checkpoint_count INTEGER;
    v_has_more BOOLEAN := FALSE;
    v_step_order TEXT[];
    v_completed TEXT[];
    v_total INTEGER;
    v_last_idx INTEGER;
    v_cursor_updated TIMESTAMPTZ := p_after_updated_at;
    v_cursor_id TEXT := p_after_id;
BEGIN
    IF COALESCE(auth.jwt() ->> 'role', '') <> 'service_role' THEN
        RAISE EXCEPTION 'service_role_required' USING ERRCODE = '42501';
    END IF;

    -- Absence of a dispatch can only be proven when every durable side-effect
    -- surface is queryable. A missing relation/column fails closed.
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
        AND public.failed_job_sweep_relation_has_columns(
            to_regclass('public.workflow_checkpoints'),
            ARRAY['automation_job_id', 'automation_job_pk', 'workspace_id', 'brand_id',
                  'idempotency_key', 'status', 'next_step', 'next_step_index', 'current_step_state',
                  'external_action_state', 'completed_steps', 'step_outputs',
                  'step_order', 'last_completed_index', 'hold_code']
        );

    IF NOT v_has_evidence_surfaces THEN
        RETURN jsonb_build_object(
            'status', 'completed',
            'archived_count', 0,
            'protected_count', 1,
            'scanned_count', 1,
            'has_more', false,
            'reason_counts', jsonb_build_object('protected:evidence_surface_unavailable', 1)
        );
    END IF;

    FOR v_job IN
        SELECT j.*
          FROM public.automation_jobs j
         WHERE j.status = 'STALE'
           AND (
                p_after_updated_at IS NULL
                OR (j.updated_at, j.id) > (p_after_updated_at, COALESCE(p_after_id, ''))
           )
           AND lower(COALESCE(j.source, '')) = 'scheduled'
           AND lower(COALESCE(j.workflow_type, '')) = 'content_publish'
           AND j.last_error_code = 'STALE_JOB'
           AND j.attempt_count = 0
           AND j.platform_post_id IS NULL
           AND (j.result IS NULL
                OR (jsonb_typeof(j.result) = 'object'
                    AND NOT (j.result ?| ARRAY[
                        'publish_result', 'publish_action', 'platform_post_id', 'action_execution_id'])))
           AND NOT EXISTS (
               SELECT 1
                 FROM jsonb_array_elements(
                     CASE
                       WHEN jsonb_typeof(j.result->'failed_steps') = 'array'
                       THEN j.result->'failed_steps'
                       ELSE '[]'::jsonb
                     END
                 ) AS step
                WHERE lower(COALESCE(step->>'step', '') || ' ' ||
                            COALESCE(step->>'step_name', ''))
                      ~ '(publish|publishing|action_kernel|social_api)'
           )
           -- Select the job when at least one checkpoint matching the coarse
           -- job identity exists. The primary key is deliberately not required
           -- here: a checkpoint with a missing/empty/mismatched pk must reach
           -- the locked revalidation so it is reported as protected instead of
           -- being silently skipped. Duplicates likewise reach the locked
           -- revalidation rather than being filtered out.
           AND EXISTS (
               SELECT 1
                 FROM public.workflow_checkpoints c
                WHERE c.automation_job_id = j.job_id
                  AND c.workspace_id = j.workspace_id
                  AND c.brand_id = j.brand_id
                  AND c.idempotency_key = j.idempotency_key
                  AND c.status = 'in_progress'
                  AND c.current_step_state = 'running'
                  AND COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb
                  AND c.next_step IS NOT NULL
                  AND c.next_step <> 'publish'
                  AND NOT (COALESCE(c.completed_steps, '[]'::jsonb) ? 'publish')
                  AND NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')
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
        v_cursor_updated := v_job.updated_at;
        v_cursor_id := v_job.id;

        -- Lock every checkpoint that binds to this job by its exact primary key
        -- so a partitioned-but-alive worker cannot advance the cursor while the
        -- identity is decided. Duplicates and checkpoints with a missing/empty
        -- primary key are caught by the coarse count below.
        PERFORM 1
          FROM public.workflow_checkpoints c
         WHERE c.automation_job_id = v_job.job_id
           AND c.workspace_id = v_job.workspace_id
           AND c.brand_id = v_job.brand_id
           AND c.idempotency_key = v_job.idempotency_key
           AND c.automation_job_pk = v_job.id
         FOR UPDATE;

        SELECT count(*),
               count(*) FILTER (WHERE c.automation_job_pk = v_job.id)
          INTO v_checkpoint_count, v_exact_checkpoint_count
          FROM public.workflow_checkpoints c
         WHERE c.automation_job_id = v_job.job_id
           AND c.workspace_id = v_job.workspace_id
           AND c.brand_id = v_job.brand_id
           AND c.idempotency_key = v_job.idempotency_key;

        IF v_checkpoint_count <> 1 THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_ambiguous'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_ambiguous')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        -- The single candidate checkpoint must bind to this job by its exact
        -- primary key. A NULL, empty or otherwise mismatched automation_job_pk
        -- is a distinct identity, not a wildcard: protect the job, never archive.
        IF v_exact_checkpoint_count <> 1 THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_pk_mismatch'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_pk_mismatch')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        SELECT c.*
          INTO v_checkpoint
          FROM public.workflow_checkpoints c
         WHERE c.automation_job_id = v_job.job_id
           AND c.workspace_id = v_job.workspace_id
           AND c.brand_id = v_job.brand_id
           AND c.idempotency_key = v_job.idempotency_key
           AND c.automation_job_pk = v_job.id
         FOR UPDATE;

        IF NOT FOUND THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_changed'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_changed')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        -- Re-verify the strict pre-side-effect shape on the locked checkpoint.
        IF v_checkpoint.status <> 'in_progress'
           OR v_checkpoint.current_step_state <> 'running'
           OR COALESCE(v_checkpoint.external_action_state, '{}'::jsonb) <> '{}'::jsonb
           OR v_checkpoint.next_step IS NULL
           OR v_checkpoint.next_step = 'publish'
           OR COALESCE(v_checkpoint.completed_steps, '[]'::jsonb) ? 'publish'
           OR COALESCE(v_checkpoint.step_outputs, '{}'::jsonb) ? 'publish'
        THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_not_pre_side_effect'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_not_pre_side_effect')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        -- Cursor integrity: completed_steps must be an exact, contiguous prefix
        -- of step_order and every completed output must be restorable.
        IF jsonb_typeof(v_checkpoint.step_order) <> 'array'
           OR jsonb_typeof(v_checkpoint.completed_steps) <> 'array'
           OR jsonb_typeof(v_checkpoint.step_outputs) <> 'object'
        THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_state_invalid'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_state_invalid')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        SELECT array_agg(value ORDER BY ordinality)
          INTO v_step_order
          FROM jsonb_array_elements_text(v_checkpoint.step_order)
               WITH ORDINALITY AS t(value, ordinality);
        SELECT array_agg(value ORDER BY ordinality)
          INTO v_completed
          FROM jsonb_array_elements_text(v_checkpoint.completed_steps)
               WITH ORDINALITY AS t(value, ordinality);
        v_step_order := COALESCE(v_step_order, ARRAY[]::TEXT[]);
        v_completed := COALESCE(v_completed, ARRAY[]::TEXT[]);
        v_total := array_length(v_step_order, 1);
        v_last_idx := cardinality(v_completed) - 1;

        IF COALESCE(v_total, 0) = 0 THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_step_identity_invalid'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_step_identity_invalid')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;
        IF v_checkpoint.last_completed_index <> v_last_idx
           OR v_checkpoint.next_step_index <> v_last_idx + 1
           OR v_checkpoint.next_step_index >= v_total
           OR v_completed IS DISTINCT FROM v_step_order[1:v_last_idx + 1]
           OR v_checkpoint.next_step <> v_step_order[v_last_idx + 2]
        THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_cursor_invalid'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_cursor_invalid')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;
        IF EXISTS (
            SELECT 1
              FROM unnest(v_completed) AS s(name)
             WHERE v_checkpoint.step_outputs->s.name->>'_checkpoint_restorable' = 'false'
        ) THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_not_restorable'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_not_restorable')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;
        IF EXISTS (
            SELECT 1
              FROM jsonb_object_keys(v_checkpoint.step_outputs) AS k
             WHERE NOT (k = ANY (v_completed))
        ) THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:step_outputs_for_incomplete_step'],
                to_jsonb(COALESCE((v_reasons->>'protected:step_outputs_for_incomplete_step')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        BEGIN
            INSERT INTO public.automation_job_recovery_archive (
                job_id, idempotency_key, workspace_id, brand_id, attempt_count,
                max_attempts, last_error_code, last_error, archived_job,
                archive_reason, archive_reason_code, archived_checkpoint, checkpoint_id
            ) VALUES (
                v_job.job_id, v_job.idempotency_key, v_job.workspace_id, v_job.brand_id,
                v_job.attempt_count, v_job.max_attempts, v_job.last_error_code,
                v_job.last_error, to_jsonb(v_job),
                'abandoned_pre_side_effect_stale_job',
                'abandoned_before_external_action_no_dispatch_evidence',
                to_jsonb(v_checkpoint), v_checkpoint.checkpoint_id
            )
            ON CONFLICT (job_id) DO NOTHING;
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
        EXCEPTION WHEN unique_violation THEN
            v_inserted := 0;
        END;

        IF v_inserted <> 1 THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:archive_conflict'],
                to_jsonb(COALESCE((v_reasons->>'protected:archive_conflict')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        -- Fence any partitioned-but-alive worker before removing the live row.
        UPDATE public.workflow_checkpoints
           SET version = version + 1,
               status = 'held',
               next_step = NULL,
               current_step_state = 'failed',
               hold_code = 'recovery_archived_pre_side_effect',
               hold_reason = 'Archived by lifecycle recovery: worker vanished before any external action',
               last_error_code = 'RECOVERY_ARCHIVED_PRE_SIDE_EFFECT',
               updated_at = now()
         WHERE checkpoint_id = v_checkpoint.checkpoint_id
           AND version = v_checkpoint.version
           AND status = 'in_progress'
           AND current_step_state = 'running'
           AND COALESCE(external_action_state, '{}'::jsonb) = '{}'::jsonb;
        IF NOT FOUND THEN
            DELETE FROM public.automation_job_recovery_archive
             WHERE job_id = v_job.job_id
               AND archive_reason_code = 'abandoned_before_external_action_no_dispatch_evidence';
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_concurrent_advance'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_concurrent_advance')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        DELETE FROM public.automation_jobs
         WHERE id = v_job.id
           AND job_id = v_job.job_id
           AND idempotency_key = v_job.idempotency_key
           AND status = 'STALE'
           AND platform_post_id IS NULL;
        IF FOUND THEN
            v_archived := array_append(v_archived, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['archived:abandoned_before_external_action_no_dispatch_evidence'],
                to_jsonb(COALESCE((v_reasons->>'archived:abandoned_before_external_action_no_dispatch_evidence')::INTEGER, 0) + 1), true
            );
        END IF;
    END LOOP;

    SELECT EXISTS (
        SELECT 1
          FROM public.automation_jobs j
         WHERE j.status = 'STALE'
           AND v_cursor_updated IS NOT NULL
           AND (j.updated_at, j.id) > (v_cursor_updated, COALESCE(v_cursor_id, ''))
           AND lower(COALESCE(j.source, '')) = 'scheduled'
           AND lower(COALESCE(j.workflow_type, '')) = 'content_publish'
           AND j.last_error_code = 'STALE_JOB'
           AND j.attempt_count = 0
           AND j.platform_post_id IS NULL
           AND (j.result IS NULL
                OR (jsonb_typeof(j.result) = 'object'
                    AND NOT (j.result ?| ARRAY[
                        'publish_result', 'publish_action', 'platform_post_id', 'action_execution_id'])))
           AND NOT EXISTS (
               SELECT 1
                 FROM jsonb_array_elements(
                     CASE
                       WHEN jsonb_typeof(j.result->'failed_steps') = 'array'
                       THEN j.result->'failed_steps'
                       ELSE '[]'::jsonb
                     END
                 ) AS step
                WHERE lower(COALESCE(step->>'step', '') || ' ' ||
                            COALESCE(step->>'step_name', ''))
                      ~ '(publish|publishing|action_kernel|social_api)'
           )
           AND EXISTS (
               SELECT 1
                 FROM public.workflow_checkpoints c
                WHERE c.automation_job_id = j.job_id
                  AND c.workspace_id = j.workspace_id
                  AND c.brand_id = j.brand_id
                  AND c.idempotency_key = j.idempotency_key
                  AND c.status = 'in_progress'
                  AND c.current_step_state = 'running'
                  AND COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb
                  AND c.next_step IS NOT NULL
                  AND c.next_step <> 'publish'
                  AND NOT (COALESCE(c.completed_steps, '[]'::jsonb) ? 'publish')
                  AND NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')
           )
           AND NOT EXISTS (
               SELECT 1 FROM public.publish_outbox p
                WHERE p.workspace_id = j.workspace_id
                  AND p.brand_id = j.brand_id
                  AND (p.automation_job_id = j.job_id OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' = j.job_id
                   OR a.idempotency_key = j.idempotency_key
           )
           AND NOT EXISTS (
               SELECT 1 FROM public.external_execution_ledger e
                WHERE e.idempotency_key = j.idempotency_key
           )
    ) INTO v_has_more;

    RETURN jsonb_build_object(
        'status', 'completed',
        'archived', to_jsonb(v_archived),
        'protected', to_jsonb(v_protected),
        'archived_count', cardinality(v_archived),
        'protected_count', cardinality(v_protected),
        'scanned_count', cardinality(v_archived) + cardinality(v_protected),
        'has_more', v_has_more,
        'next_cursor', CASE
            WHEN v_cursor_updated IS NULL THEN NULL
            ELSE jsonb_build_object('updated_at', to_jsonb(v_cursor_updated), 'id', v_cursor_id)
        END,
        'reason_counts', v_reasons
    );
END;
$$;

REVOKE ALL ON FUNCTION public.sweep_abandoned_pre_side_effect_stale_jobs(INTEGER, TIMESTAMPTZ, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sweep_abandoned_pre_side_effect_stale_jobs(INTEGER, TIMESTAMPTZ, TEXT)
    TO service_role;

COMMENT ON FUNCTION public.sweep_abandoned_pre_side_effect_stale_jobs(INTEGER, TIMESTAMPTZ, TEXT) IS
'Archives STALE scheduled content jobs whose worker vanished before any external action: in-progress/running checkpoint at a non-publish step, empty external_action_state, restorable prefix, and no publish/action/ledger evidence. Never requeues, executes or republishes.';
