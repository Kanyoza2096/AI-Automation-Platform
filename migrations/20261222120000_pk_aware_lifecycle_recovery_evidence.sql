-- Additive: make job-lifecycle recovery evidence PK-aware.
--
-- The Director publish handoff records ``publish_outbox.automation_job_id`` and
-- ``action_outbox.parameters->>'automation_job_id'`` as ``automation_jobs.id``
-- (the primary key), while the workflow publishers record the public
-- ``automation_jobs.job_id``. The recovery/sweep evidence predicates only
-- matched the public id, so a PK-bound hand-off row could be invisible to the
-- "does this job already have side-effect evidence?" checks.
--
-- This migration only re-creates the affected functions with the corrected
-- predicate ``IN (job_id, id)``. It changes no table, status filter, data, or
-- authority. It is additive and safe to apply after the originals.
--
-- NOTE: This file is proposed for review. The agent that authored it did not
-- apply it to any database.

-- Re-created from 20261215130000_checkpoint_safe_failed_job_sweep.sql
CREATE OR REPLACE FUNCTION public.failed_job_checkpoint_resume_block_reason(
    p_job JSONB,
    p_checkpoint JSONB
) RETURNS TEXT
LANGUAGE plpgsql
STABLE
SET search_path = public, pg_temp
AS $$
DECLARE
    v_step_order TEXT[];
    v_completed TEXT[];
    v_total INTEGER;
    v_last_idx INTEGER;
    v_next_idx INTEGER;
    v_step TEXT;
    v_unknown TEXT;
    v_evidence BOOLEAN;
    v_attempts INTEGER;
    v_max_attempts INTEGER;
BEGIN
    IF p_job IS NULL OR jsonb_typeof(p_job) <> 'object' THEN
        RETURN 'job_snapshot_invalid';
    END IF;
    IF p_checkpoint IS NULL OR jsonb_typeof(p_checkpoint) <> 'object' THEN
        RETURN 'checkpoint_absent';
    END IF;

    -- ── Ambiguity first ──────────────────────────────────────────────────
    -- Never archive/delete a row while an external action may be in flight.
    IF jsonb_typeof(p_checkpoint->'external_action_state') <> 'object' THEN
        RETURN 'checkpoint_state_invalid';
    END IF;
    IF jsonb_typeof(p_checkpoint->'completed_steps') = 'array' THEN
        SELECT array_agg(value ORDER BY ordinality)
          INTO v_completed
          FROM jsonb_array_elements_text(p_checkpoint->'completed_steps')
               WITH ORDINALITY AS t(value, ordinality);
        v_completed := COALESCE(v_completed, ARRAY[]::TEXT[]);
        SELECT e.name
          INTO v_unknown
          FROM jsonb_each_text(p_checkpoint->'external_action_state') AS e(name, state)
         WHERE COALESCE(e.state, '') NOT IN ('none', 'failed_not_executed')
           AND NOT (
               COALESCE(e.state, '') = 'confirmed'
               AND e.name = ANY (v_completed)
           )
         LIMIT 1;
    ELSE
        -- Cannot tell which steps are durably complete: any recorded side-effect
        -- state is treated as ambiguous.
        SELECT e.name
          INTO v_unknown
          FROM jsonb_each_text(p_checkpoint->'external_action_state') AS e(name, state)
         LIMIT 1;
    END IF;
    IF v_unknown IS NOT NULL THEN
        RETURN 'external_action_ambiguous';
    END IF;

    -- Durable ledger/outbox evidence means a side effect may already have happened.
    -- Each probe is a separate statement so a partially-migrated environment (missing
    -- column) skips it instead of failing the whole sweep at plan time.
    IF public.failed_job_sweep_relation_has_columns(
           to_regclass('public.publish_outbox'),
           ARRAY['automation_job_id', 'idempotency_key']
       ) THEN
        SELECT EXISTS (
            SELECT 1
              FROM public.publish_outbox o
             WHERE o.automation_job_id IN (p_job->>'job_id', p_job->>'id')
                OR o.idempotency_key = p_job->>'idempotency_key'
        ) INTO v_evidence;
        IF v_evidence THEN
            RETURN 'external_action_evidence_present';
        END IF;
    END IF;
    IF public.failed_job_sweep_relation_has_columns(
           to_regclass('public.action_outbox'),
           ARRAY['parameters', 'idempotency_key']
       ) THEN
        SELECT EXISTS (
            SELECT 1
              FROM public.action_outbox a
             WHERE a.parameters->>'automation_job_id' = p_job->>'job_id'
                OR a.idempotency_key = p_job->>'idempotency_key'
        ) INTO v_evidence;
        IF v_evidence THEN
            RETURN 'external_action_evidence_present';
        END IF;
    END IF;
    IF public.failed_job_sweep_relation_has_columns(
           to_regclass('public.external_execution_ledger'),
           ARRAY['idempotency_key']
       ) THEN
        SELECT EXISTS (
            SELECT 1
              FROM public.external_execution_ledger l
             WHERE l.idempotency_key = p_job->>'idempotency_key'
        ) INTO v_evidence;
        IF v_evidence THEN
            RETURN 'external_action_evidence_present';
        END IF;
    END IF;

    -- ── Identity / tenancy ───────────────────────────────────────────────
    IF COALESCE(p_checkpoint->>'automation_job_id', '') <> COALESCE(p_job->>'job_id', '') THEN
        RETURN 'automation_job_id_mismatch';
    END IF;
    IF COALESCE(p_checkpoint->>'workspace_id', '') <> COALESCE(p_job->>'workspace_id', '') THEN
        RETURN 'workspace_id_mismatch';
    END IF;
    IF COALESCE(p_checkpoint->>'brand_id', '') <> COALESCE(p_job->>'brand_id', '') THEN
        RETURN 'brand_id_mismatch';
    END IF;
    IF COALESCE(p_checkpoint->>'automation_job_pk', '') <> ''
       AND (p_checkpoint->>'automation_job_pk') <> COALESCE(p_job->>'id', '') THEN
        RETURN 'automation_job_pk_mismatch';
    END IF;
    -- A checkpoint that carries a different logical publication key belongs to a
    -- different job identity; treat it as contaminated rather than resumable.
    IF COALESCE(p_checkpoint->>'idempotency_key', '') <> ''
       AND (p_checkpoint->>'idempotency_key') <> COALESCE(p_job->>'idempotency_key', '') THEN
        RETURN 'idempotency_key_mismatch';
    END IF;

    -- ── Schema version / compare-and-set ─────────────────────────────────
    IF COALESCE(p_checkpoint->>'checkpoint_version', '') <> '1' THEN
        RETURN 'unsupported_checkpoint_version';
    END IF;
    IF COALESCE(p_checkpoint->>'version', '') !~ '^[0-9]+$'
       OR (p_checkpoint->>'version')::INTEGER < 1 THEN
        RETURN 'invalid_version';
    END IF;

    -- ── Lifecycle state ──────────────────────────────────────────────────
    IF COALESCE(p_checkpoint->>'status', '') = 'held' THEN
        RETURN 'checkpoint_held';
    END IF;
    IF COALESCE(p_checkpoint->>'status', '') <> 'in_progress' THEN
        RETURN 'checkpoint_not_in_progress';
    END IF;
    IF COALESCE(p_checkpoint->>'current_step_state', '') = 'running' THEN
        RETURN 'checkpoint_ambiguous_in_flight';
    END IF;
    IF COALESCE(p_checkpoint->>'current_step_state', '') <> 'failed' THEN
        RETURN 'checkpoint_step_state_not_failed';
    END IF;

    -- ── Ordered step identity and cursor ─────────────────────────────────
    IF jsonb_typeof(p_checkpoint->'step_order') <> 'array'
       OR jsonb_typeof(p_checkpoint->'step_outputs') <> 'object' THEN
        RETURN 'checkpoint_state_invalid';
    END IF;
    SELECT array_agg(value ORDER BY ordinality)
      INTO v_step_order
      FROM jsonb_array_elements_text(p_checkpoint->'step_order')
           WITH ORDINALITY AS t(value, ordinality);
    v_step_order := COALESCE(v_step_order, ARRAY[]::TEXT[]);
    v_total := array_length(v_step_order, 1);
    IF COALESCE(v_total, 0) = 0 THEN
        RETURN 'checkpoint_step_identity_invalid';
    END IF;
    IF EXISTS (SELECT 1 FROM unnest(v_step_order) AS s(name) WHERE COALESCE(name, '') = '') THEN
        RETURN 'checkpoint_step_identity_invalid';
    END IF;

    IF COALESCE(p_checkpoint->>'last_completed_index', '') !~ '^-?[0-9]+$'
       OR COALESCE(p_checkpoint->>'next_step_index', '') !~ '^[0-9]+$' THEN
        RETURN 'checkpoint_cursor_invalid';
    END IF;
    v_last_idx := (p_checkpoint->>'last_completed_index')::INTEGER;
    v_next_idx := (p_checkpoint->>'next_step_index')::INTEGER;

    IF v_last_idx < -1 OR v_last_idx >= v_total THEN
        RETURN 'last_completed_index_out_of_range';
    END IF;
    IF v_next_idx <> v_last_idx + 1 THEN
        RETURN 'cursor_not_contiguous';
    END IF;
    IF v_next_idx >= v_total THEN
        RETURN 'checkpoint_cursor_at_end';
    END IF;

    IF v_completed IS DISTINCT FROM v_step_order[1:v_last_idx + 1] THEN
        RETURN 'completed_steps_not_prefix';
    END IF;
    IF v_last_idx >= 0
       AND COALESCE(p_checkpoint->>'last_completed_step', '') <> v_step_order[v_last_idx + 1] THEN
        RETURN 'last_completed_step_mismatch';
    END IF;
    IF v_last_idx < 0
       AND COALESCE(p_checkpoint->>'last_completed_step', '') <> '' THEN
        RETURN 'last_completed_step_mismatch';
    END IF;

    v_step := v_step_order[v_next_idx + 1];
    IF COALESCE(p_checkpoint->>'next_step', '') <> v_step THEN
        RETURN 'next_step_mismatch';
    END IF;

    SELECT k
      INTO v_unknown
      FROM jsonb_object_keys(p_checkpoint->'step_outputs') AS k
     WHERE NOT (k = ANY (v_completed))
     LIMIT 1;
    IF v_unknown IS NOT NULL THEN
        RETURN 'step_outputs_for_incomplete_step';
    END IF;

    SELECT k
      INTO v_unknown
      FROM jsonb_object_keys(p_checkpoint->'external_action_state') AS k
     WHERE NOT (k = ANY (v_step_order))
     LIMIT 1;
    IF v_unknown IS NOT NULL THEN
        RETURN 'external_action_state_for_unknown_step';
    END IF;

    IF EXISTS (
        SELECT 1
          FROM unnest(v_completed) AS s(name)
         WHERE p_checkpoint->'step_outputs'->s.name->>'_checkpoint_restorable' = 'false'
    ) THEN
        RETURN 'checkpoint_not_restorable';
    END IF;

    -- ── Resume mode and attempt budget ───────────────────────────────────
    -- The claim path passes resume=true only when attempt_count > 0. Without it a
    -- vanished checkpoint could restart the workflow at step 1.
    IF COALESCE(p_job->>'attempt_count', '') !~ '^[0-9]+$'
       OR (p_job->>'attempt_count')::INTEGER < 1 THEN
        RETURN 'job_attempt_count_missing';
    END IF;
    v_attempts := (p_job->>'attempt_count')::INTEGER;
    v_max_attempts := CASE
        WHEN COALESCE(p_job->>'max_attempts', '') ~ '^[0-9]+$'
        THEN (p_job->>'max_attempts')::INTEGER
        ELSE 3
    END;
    IF v_attempts >= v_max_attempts THEN
        RETURN 'job_attempt_budget_exhausted';
    END IF;

    RETURN NULL;
END;
$$;

REVOKE ALL ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)
    TO service_role;

-- Re-created from 20261215170000_autonomous_job_lifecycle_health_recovery.sql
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
    v_inserted INTEGER := 0;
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
            'protected_count', 1,
            'scanned_count', 1,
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
                  AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id)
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
            GET DIAGNOSTICS v_inserted = ROW_COUNT;
        EXCEPTION WHEN unique_violation THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons, ARRAY['protected:archive_conflict'],
                to_jsonb(COALESCE((v_reasons->>'protected:archive_conflict')::INTEGER, 0) + 1), true
            );
            CONTINUE;
        END;

        -- A pre-existing archive row is not proof that this exact snapshot
        -- was persisted by this transaction. Never delete on conflict.
        IF v_inserted <> 1 THEN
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
           AND NOT EXISTS (SELECT 1 FROM public.publish_outbox p WHERE p.workspace_id=j.workspace_id AND p.brand_id=j.brand_id AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key=j.idempotency_key))
           AND NOT EXISTS (SELECT 1 FROM public.action_outbox a WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id) OR a.idempotency_key=j.idempotency_key)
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

-- Re-created from 20261215190000_reconcile_unrestorable_held_publish_jobs.sql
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
                  AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id)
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
               AND (p.automation_job_id IN (v_job.job_id, v_job.id) OR p.idempotency_key = v_job.idempotency_key)
        ) OR EXISTS (
            SELECT 1 FROM public.action_outbox a
             WHERE a.parameters->>'automation_job_id' IN (v_job.job_id, v_job.id)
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
           AND NOT EXISTS (SELECT 1 FROM public.publish_outbox p WHERE p.workspace_id=j.workspace_id AND p.brand_id=j.brand_id AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key=j.idempotency_key))
           AND NOT EXISTS (SELECT 1 FROM public.action_outbox a WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id) OR a.idempotency_key=j.idempotency_key)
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

-- Re-created from 20261222090000_sweep_abandoned_pre_side_effect_stale_jobs.sql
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
                  AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id)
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
                  AND (p.automation_job_id IN (j.job_id, j.id) OR p.idempotency_key = j.idempotency_key)
           )
           AND NOT EXISTS (
               SELECT 1 FROM public.action_outbox a
                WHERE a.parameters->>'automation_job_id' IN (j.job_id, j.id)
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

