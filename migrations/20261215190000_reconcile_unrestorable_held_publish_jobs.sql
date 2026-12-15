-- Reconcile stale publish-stage checkpoints that cannot be restored.
-- This archives only when the publish step is still pending, the checkpoint
-- explicitly records that media bytes were not persisted, external action state
-- is empty, and every durable hand-off evidence surface is queryable and empty.

CREATE OR REPLACE FUNCTION public.sweep_unrestorable_held_publish_jobs(
    p_batch_size INTEGER DEFAULT 25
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
    v_has_more BOOLEAN := FALSE;
BEGIN
    IF COALESCE(auth.jwt() ->> 'role', '') <> 'service_role' THEN
        RAISE EXCEPTION 'service_role_required' USING ERRCODE = '42501';
    END IF;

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
            ARRAY['automation_job_id', 'workspace_id', 'brand_id', 'idempotency_key',
                  'status', 'next_step', 'current_step_state', 'external_action_state',
                  'completed_steps', 'step_outputs', 'hold_code']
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
           AND j.platform_post_id IS NULL
           AND j.result IS NULL
           AND EXISTS (
               SELECT 1
                 FROM public.workflow_checkpoints c
                WHERE c.automation_job_id = j.job_id
                  AND c.workspace_id = j.workspace_id
                  AND c.brand_id = j.brand_id
                  AND c.idempotency_key = j.idempotency_key
                  AND c.status = 'held'
                  AND c.hold_code = 'external_action_evidence_unavailable'
                  AND c.next_step = 'publish'
                  AND c.current_step_state = 'pending'
                  AND c.last_completed_step = 'render_image'
                  AND COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb
                  AND COALESCE(c.completed_steps, '[]'::jsonb) ? 'render_image'
                  AND NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')
                  AND c.step_outputs->'render_image'->>'_checkpoint_restorable' = 'false'
                  AND COALESCE(c.step_outputs->'render_image'->'_checkpoint_lossy_reasons', '[]'::jsonb)
                      ? 'media_bytes_not_persisted'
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
        SELECT c.* INTO v_checkpoint
          FROM public.workflow_checkpoints c
         WHERE c.automation_job_id = v_job.job_id
           AND c.workspace_id = v_job.workspace_id
           AND c.brand_id = v_job.brand_id
           AND c.idempotency_key = v_job.idempotency_key
           AND c.status = 'held'
           AND c.hold_code = 'external_action_evidence_unavailable'
           AND c.next_step = 'publish'
           AND c.current_step_state = 'pending'
           AND c.last_completed_step = 'render_image'
           AND COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb
           AND COALESCE(c.completed_steps, '[]'::jsonb) ? 'render_image'
           AND NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')
           AND c.step_outputs->'render_image'->>'_checkpoint_restorable' = 'false'
           AND COALESCE(c.step_outputs->'render_image'->'_checkpoint_lossy_reasons', '[]'::jsonb)
               ? 'media_bytes_not_persisted'
         ORDER BY c.updated_at DESC
         LIMIT 1
         FOR UPDATE;

        IF NOT FOUND THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:checkpoint_changed'],
                to_jsonb(COALESCE((v_reasons->>'protected:checkpoint_changed')::INTEGER, 0) + 1), true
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
                'stale_publish_checkpoint_unrestorable_and_no_dispatch_evidence',
                'stale_publish_checkpoint_unrestorable_no_dispatch_evidence',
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

        -- Recheck all evidence surfaces at deletion time. The row lock prevents
        -- a concurrent job-state change; any newly visible hand-off preserves it.
        IF EXISTS (
            SELECT 1 FROM public.publish_outbox p
             WHERE p.workspace_id = v_job.workspace_id
               AND p.brand_id = v_job.brand_id
               AND (p.automation_job_id = v_job.job_id OR p.idempotency_key = v_job.idempotency_key)
        ) OR EXISTS (
            SELECT 1 FROM public.action_outbox a
             WHERE a.parameters->>'automation_job_id' = v_job.job_id
                OR a.idempotency_key = v_job.idempotency_key
        ) OR EXISTS (
            SELECT 1 FROM public.external_execution_ledger e
             WHERE e.idempotency_key = v_job.idempotency_key
        ) THEN
            DELETE FROM public.automation_job_recovery_archive
             WHERE job_id = v_job.job_id
               AND archive_reason_code = 'stale_publish_checkpoint_unrestorable_no_dispatch_evidence';
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:dispatch_evidence_appeared'],
                to_jsonb(COALESCE((v_reasons->>'protected:dispatch_evidence_appeared')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END IF;

        -- Invalidate any worker holding the previous checkpoint version before
        -- removing the stale job. The held row remains as a terminal audit marker.
        UPDATE public.workflow_checkpoints
           SET version = version + 1,
               status = 'held',
               next_step = NULL,
               current_step_state = 'failed',
               hold_code = 'recovery_archived_no_dispatch',
               hold_reason = 'Archived by lifecycle recovery: checkpoint media is unrestorable and no publish dispatch evidence exists',
               last_error_code = 'RECOVERY_ARCHIVED_NO_DISPATCH',
               updated_at = now()
         WHERE checkpoint_id = v_checkpoint.checkpoint_id
           AND version = v_checkpoint.version
           AND status = 'held'
           AND next_step = 'publish'
           AND current_step_state = 'pending'
           AND COALESCE(external_action_state, '{}'::jsonb) = '{}'::jsonb;
        IF NOT FOUND THEN
            DELETE FROM public.automation_job_recovery_archive
             WHERE job_id = v_job.job_id
               AND archive_reason_code = 'stale_publish_checkpoint_unrestorable_no_dispatch_evidence';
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
                v_reasons, ARRAY['archived:stale_publish_checkpoint_unrestorable_no_dispatch_evidence'],
                to_jsonb(COALESCE((v_reasons->>'archived:stale_publish_checkpoint_unrestorable_no_dispatch_evidence')::INTEGER, 0) + 1), true
            );
        END IF;
    END LOOP;

    SELECT EXISTS (
        SELECT 1
          FROM public.automation_jobs j
         WHERE j.status = 'STALE'
           AND j.platform_post_id IS NULL
           AND j.result IS NULL
           AND EXISTS (
               SELECT 1 FROM public.workflow_checkpoints c
                WHERE c.automation_job_id = j.job_id
                  AND c.workspace_id = j.workspace_id
                  AND c.brand_id = j.brand_id
                  AND c.idempotency_key = j.idempotency_key
                  AND c.status = 'held'
                  AND c.hold_code = 'external_action_evidence_unavailable'
                  AND c.next_step = 'publish'
                  AND c.current_step_state = 'pending'
                  AND c.last_completed_step = 'render_image'
                  AND COALESCE(c.external_action_state, '{}'::jsonb) = '{}'::jsonb
                  AND COALESCE(c.completed_steps, '[]'::jsonb) ? 'render_image'
                  AND NOT (COALESCE(c.step_outputs, '{}'::jsonb) ? 'publish')
                  AND c.step_outputs->'render_image'->>'_checkpoint_restorable' = 'false'
                  AND COALESCE(c.step_outputs->'render_image'->'_checkpoint_lossy_reasons', '[]'::jsonb)
                      ? 'media_bytes_not_persisted'
           )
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

REVOKE ALL ON FUNCTION public.sweep_unrestorable_held_publish_jobs(INTEGER)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sweep_unrestorable_held_publish_jobs(INTEGER)
    TO service_role;

COMMENT ON FUNCTION public.sweep_unrestorable_held_publish_jobs(INTEGER) IS
'Archives only STALE jobs held immediately before publish when checkpoint proves media cannot be restored, external action state is empty, and every durable publish/action/ledger evidence surface is queryable and empty. Never retries or deletes ambiguous dispatches.';
