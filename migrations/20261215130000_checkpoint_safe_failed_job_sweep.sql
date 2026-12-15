-- Failed-job sweep: archive-only unless a durable checkpoint proves exact-step resume.
--
-- Operator policy enforced here (replaces the previous "requeue below three
-- attempts" behaviour):
--
--   1. A FAILED automation job is NEVER restarted from step 1.
--   2. A FAILED automation job is NEVER re-published.
--   3. A FAILED row is preserved only when public.workflow_checkpoints proves the
--      workflow can continue at the exact failed step without replaying a completed
--      step and without repeating an external side effect.
--   4. Rows whose external outcome may be ambiguous (provider receipt, action
--      hand-off, uncertain ledger state) are preserved for reconciliation. They are
--      never retried and never deleted.
--   5. Every other FAILED row is snapshotted into automation_job_recovery_archive
--      and removed from automation_jobs in the same transaction.
--
-- The call is bounded and keyset-paginated: it locks at most p_batch_size rows with
-- SKIP LOCKED and scans strictly forward from (p_after_updated_at, p_after_id), so a
-- prefix of protected rows cannot starve older archivable rows.

-- ── Archive audit columns ─────────────────────────────────────────────────
-- The immutable job snapshot is already archived. The checkpoint snapshot and the
-- stable reason code are added so deleting a row never destroys the resume evidence.
ALTER TABLE public.automation_job_recovery_archive
    ADD COLUMN IF NOT EXISTS archive_reason_code TEXT,
    ADD COLUMN IF NOT EXISTS archived_checkpoint JSONB,
    ADD COLUMN IF NOT EXISTS checkpoint_id TEXT;

-- Keyset cursor for the FAILED sweep (status + updated_at + id).
CREATE INDEX IF NOT EXISTS idx_automation_jobs_failed_sweep_cursor
    ON public.automation_jobs (updated_at, id)
    WHERE status = 'FAILED';

-- ── Relation shape guard ──────────────────────────────────────────────────
-- Evidence tables were created by earlier migrations and may not all be present in
-- every environment (local bootstrap, CI). A guarded statement is never planned when
-- the columns are missing, so the sweep degrades to checkpoint-only proof instead of
-- failing on a missing column.
CREATE OR REPLACE FUNCTION public.failed_job_sweep_relation_has_columns(
    p_relation REGCLASS,
    p_columns TEXT[]
) RETURNS BOOLEAN
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    SELECT p_relation IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
             FROM unnest(p_columns) AS c(name)
            WHERE NOT EXISTS (
                SELECT 1
                  FROM pg_attribute a
                 WHERE a.attrelid = p_relation
                   AND a.attname = c.name
                   AND NOT a.attisdropped
            )
       );
$$;

-- ── Checkpoint resume proof ───────────────────────────────────────────────
-- Returns NULL only when the checkpoint proves the job can continue at the exact
-- failed step. Any other value is a stable reason code (never a payload).
--
-- Mirrors workflows/checkpointing.py: WorkflowCheckpoint.integrity_issues(),
-- WorkflowCheckpointCoordinator.prepare() and before_step(), plus the durable
-- side-effect probe. The Python coordinator remains the final gate at execution
-- time; this function only decides whether a row may be handed back to a worker.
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
             WHERE o.automation_job_id = p_job->>'job_id'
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

COMMENT ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB) IS
'NULL when a durable workflow checkpoint proves exact-step resume for a FAILED automation job; otherwise a stable reason code. Read-only.';

-- ── Bounded, paginated sweep ──────────────────────────────────────────────
-- The previous single-argument definition is replaced; keeping both would leave an
-- ambiguous overload whose behaviour contradicts the operator policy.
DROP FUNCTION IF EXISTS public.sweep_failed_automation_jobs(INTEGER);

CREATE OR REPLACE FUNCTION public.sweep_failed_automation_jobs(
    p_batch_size INTEGER DEFAULT 25,
    p_after_updated_at TIMESTAMPTZ DEFAULT NULL,
    p_after_id TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_job automation_jobs%ROWTYPE;
    v_checkpoint workflow_checkpoints%ROWTYPE;
    v_has_checkpoint BOOLEAN;
    v_limit INTEGER := GREATEST(1, LEAST(COALESCE(p_batch_size, 25), 100));
    v_publish_evidence BOOLEAN;
    v_block_reason TEXT;
    v_checkpoint_count INTEGER;
    v_claimable BOOLEAN;
    v_queued TEXT[] := ARRAY[]::TEXT[];
    v_archived TEXT[] := ARRAY[]::TEXT[];
    v_protected TEXT[] := ARRAY[]::TEXT[];
    v_protected_publish TEXT[] := ARRAY[]::TEXT[];
    v_protected_no_claim TEXT[] := ARRAY[]::TEXT[];
    v_conflicts TEXT[] := ARRAY[]::TEXT[];
    v_reasons JSONB := '{}'::JSONB;
    v_scanned INTEGER := 0;
    v_cursor_updated TIMESTAMPTZ := p_after_updated_at;
    v_cursor_id TEXT := p_after_id;
    v_has_more BOOLEAN := FALSE;
BEGIN
    IF COALESCE(auth.jwt() ->> 'role', '') <> 'service_role' THEN
        RAISE EXCEPTION 'service_role_required' USING ERRCODE = '42501';
    END IF;

    FOR v_job IN
        SELECT *
          FROM public.automation_jobs
         WHERE status = 'FAILED'
           AND (
                p_after_updated_at IS NULL
                OR (updated_at, id) > (p_after_updated_at, COALESCE(p_after_id, ''))
           )
         ORDER BY updated_at ASC, id ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    LOOP
        v_scanned := v_scanned + 1;
        v_block_reason := NULL;
        v_cursor_updated := v_job.updated_at;
        v_cursor_id := v_job.id;

        -- A stale worker may have completed an external publish without persisting
        -- the provider result. Explicit persisted provider/action evidence is also
        -- protected. A publish step blocked by validation/mandate never reached the
        -- provider and is therefore not treated as publish evidence.
        v_publish_evidence :=
            v_job.last_error_code = 'STALE_JOB'
            OR COALESCE(v_job.platform_post_id, '') <> ''
            OR COALESCE(v_job.result, '{}'::jsonb) ? 'publish_result'
            OR COALESCE(v_job.result, '{}'::jsonb) ? 'publish_action'
            OR COALESCE(v_job.result, '{}'::jsonb) ? 'platform_post_id'
            OR COALESCE(v_job.result, '{}'::jsonb) ? 'action_execution_id'
            OR EXISTS (
                SELECT 1
                  FROM jsonb_array_elements(
                      CASE
                        WHEN jsonb_typeof(v_job.result->'failed_steps') = 'array'
                        THEN v_job.result->'failed_steps'
                        ELSE '[]'::jsonb
                      END
                  ) AS step
                 WHERE lower(COALESCE(step->>'step', '') || ' ' ||
                             COALESCE(step->>'step_name', ''))
                       ~ '(publish|publishing|action_kernel|social_api)'
                   AND NOT (
                       COALESCE(step->>'error_code', '') IN (
                           'publish_validation_not_approved',
                           'council_needs_revision'
                       )
                       OR (
                           COALESCE(step->>'error_code', '') = 'decision_authorization_invalid'
                           AND COALESCE(step->'detail'->>'raw_status', '') = 'approval_required'
                       )
                   )
                   AND lower(COALESCE(step->>'error', ''))
                       !~ '(blocked.*(validation|mandate|approval)|validation.*not.*approved|insufficient mandate)'
            );

        IF v_publish_evidence THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_protected_publish := array_append(v_protected_publish, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons,
                ARRAY['protected:external_action_reconciliation'],
                to_jsonb(COALESCE((v_reasons->>'protected:external_action_reconciliation')::INTEGER, 0) + 1),
                true
            );
            CONTINUE;
        END IF;

        SELECT *
          INTO v_checkpoint
          FROM public.workflow_checkpoints
         WHERE workspace_id = v_job.workspace_id
           AND automation_job_id = v_job.job_id
           AND brand_id = v_job.brand_id
         ORDER BY updated_at DESC, checkpoint_id ASC
         LIMIT 1;
        v_has_checkpoint := FOUND;

        -- More than one checkpoint for the same job means SQL cannot tell which
        -- workflow the worker will run. Fail closed and hold for reconciliation.
        IF v_has_checkpoint THEN
            SELECT count(*)
              INTO v_checkpoint_count
              FROM public.workflow_checkpoints
             WHERE workspace_id = v_job.workspace_id
               AND automation_job_id = v_job.job_id
               AND brand_id = v_job.brand_id;
            IF v_checkpoint_count > 1 THEN
                v_block_reason := 'checkpoint_ambiguous_multiple';
            END IF;
        END IF;

        IF v_block_reason IS NULL THEN
            v_block_reason := public.failed_job_checkpoint_resume_block_reason(
                to_jsonb(v_job),
                CASE WHEN v_has_checkpoint THEN to_jsonb(v_checkpoint) ELSE NULL END
            );
        END IF;

        -- ── Exact-step resume ────────────────────────────────────────────
        IF v_block_reason IS NULL THEN
            -- Only hand the row back when an existing claim path actually executes
            -- QUEUED rows and always builds the checkpoint coordinator. Scheduled
            -- content jobs are drained/archived by the scheduler, so queueing them
            -- would park resumable work in a dead-end state.
            v_claimable := (
                lower(COALESCE(v_job.source, '')) = 'manual'
                AND lower(COALESCE(v_job.workflow_type, '')) = 'manual_publish'
            );
            IF NOT v_claimable THEN
                v_protected := array_append(v_protected, v_job.job_id);
                v_protected_no_claim := array_append(v_protected_no_claim, v_job.job_id);
                v_reasons := jsonb_set(
                    v_reasons,
                    ARRAY['protected:resume_without_claim_path'],
                    to_jsonb(COALESCE((v_reasons->>'protected:resume_without_claim_path')::INTEGER, 0) + 1),
                    true
                );
                CONTINUE;
            END IF;

            UPDATE public.automation_jobs
               SET status = 'QUEUED',
                   last_error_code = 'CHECKPOINT_RESUME',
                   completed_at = NULL,
                   updated_at = NOW()
             WHERE id = v_job.id
               AND status = 'FAILED';
            IF FOUND THEN
                v_queued := array_append(v_queued, v_job.job_id);
                v_reasons := jsonb_set(
                    v_reasons,
                    ARRAY['queued:checkpoint_resume'],
                    to_jsonb(COALESCE((v_reasons->>'queued:checkpoint_resume')::INTEGER, 0) + 1),
                    true
                );
            END IF;
            CONTINUE;
        END IF;

        -- ── Protected uncertainty ────────────────────────────────────────
        -- These rows cannot be proven resumable AND cannot be proven free of an
        -- external side effect. Preserve the row and its checkpoint.
        IF v_block_reason IN (
            'checkpoint_held',
            'checkpoint_ambiguous_in_flight',
            'checkpoint_not_in_progress',
            'checkpoint_state_invalid',
            'external_action_ambiguous',
            'external_action_evidence_present',
            'checkpoint_not_restorable',
            'checkpoint_ambiguous_multiple',
            'idempotency_key_mismatch',
            'job_attempt_count_missing',
            'unsupported_checkpoint_version',
            'job_snapshot_invalid'
        ) THEN
            v_protected := array_append(v_protected, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons,
                ARRAY['protected:' || v_block_reason],
                to_jsonb(COALESCE((v_reasons->>'protected:' || v_block_reason)::INTEGER, 0) + 1),
                true
            );
            CONTINUE;
        END IF;

        -- ── Archive and remove ───────────────────────────────────────────
        BEGIN
            INSERT INTO public.automation_job_recovery_archive (
                job_id, idempotency_key, workspace_id, brand_id, attempt_count, max_attempts,
                last_error_code, last_error, archived_job,
                archive_reason, archive_reason_code, archived_checkpoint, checkpoint_id
            ) VALUES (
                v_job.job_id, v_job.idempotency_key, v_job.workspace_id, v_job.brand_id,
                v_job.attempt_count, v_job.max_attempts, v_job.last_error_code,
                v_job.last_error, to_jsonb(v_job),
                'failed_job_sweep_no_resumable_checkpoint', v_block_reason,
                CASE WHEN v_has_checkpoint THEN to_jsonb(v_checkpoint) ELSE NULL END,
                CASE WHEN v_has_checkpoint THEN v_checkpoint.checkpoint_id ELSE NULL END
            )
            ON CONFLICT (job_id) DO NOTHING;
        EXCEPTION WHEN unique_violation THEN
            -- Another archived row already owns this idempotency key. Do not delete
            -- the live row: the archive contract is one job per logical publication.
            IF NOT EXISTS (
                SELECT 1
                  FROM public.automation_job_recovery_archive
                 WHERE job_id = v_job.job_id
            ) THEN
                v_protected := array_append(v_protected, v_job.job_id);
                v_conflicts := array_append(v_conflicts, v_job.job_id);
                v_reasons := jsonb_set(
                    v_reasons,
                    ARRAY['protected:archive_conflict'],
                    to_jsonb(COALESCE((v_reasons->>'protected:archive_conflict')::INTEGER, 0) + 1),
                    true
                );
                CONTINUE;
            END IF;
        END;

        DELETE FROM public.automation_jobs
         WHERE id = v_job.id
           AND job_id = v_job.job_id
           AND status = 'FAILED';
        IF FOUND THEN
            v_archived := array_append(v_archived, v_job.job_id);
            v_reasons := jsonb_set(
                v_reasons,
                ARRAY['archived:' || v_block_reason],
                to_jsonb(COALESCE((v_reasons->>'archived:' || v_block_reason)::INTEGER, 0) + 1),
                true
            );
        END IF;
    END LOOP;

    SELECT EXISTS (
        SELECT 1
          FROM public.automation_jobs
         WHERE status = 'FAILED'
           AND v_cursor_updated IS NOT NULL
           AND (updated_at, id) > (v_cursor_updated, COALESCE(v_cursor_id, ''))
    ) INTO v_has_more;

    RETURN jsonb_build_object(
        'status', 'completed',
        'requeued', to_jsonb(v_queued),
        'archived_and_removed', to_jsonb(v_archived),
        'protected_for_publish_reconciliation', to_jsonb(v_protected_publish),
        'protected_resume_without_claim_path', to_jsonb(v_protected_no_claim),
        'archive_conflicts', to_jsonb(v_conflicts),
        'requeued_count', cardinality(v_queued),
        'archived_count', cardinality(v_archived),
        'protected_count', cardinality(v_protected),
        'scanned_count', v_scanned,
        'batch_size', v_limit,
        'has_more', v_has_more,
        'next_cursor', CASE
            WHEN v_cursor_updated IS NULL THEN NULL
            ELSE jsonb_build_object('updated_at', to_jsonb(v_cursor_updated), 'id', v_cursor_id)
        END,
        'reason_counts', v_reasons
    );
END;
$$;

REVOKE ALL ON FUNCTION public.sweep_failed_automation_jobs(INTEGER, TIMESTAMPTZ, TEXT)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sweep_failed_automation_jobs(INTEGER, TIMESTAMPTZ, TEXT)
    TO service_role;

REVOKE ALL ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.failed_job_checkpoint_resume_block_reason(JSONB, JSONB)
    TO service_role;

REVOKE ALL ON FUNCTION public.failed_job_sweep_relation_has_columns(REGCLASS, TEXT[])
    FROM PUBLIC, anon, authenticated;

COMMENT ON FUNCTION public.sweep_failed_automation_jobs(INTEGER, TIMESTAMPTZ, TEXT) IS
'Bounded, paginated FAILED-job sweep. Queues only checkpoint-proven exact-step resumes, protects ambiguous external outcomes, and archives everything else. Never restarts from step 1 and never re-publishes.';
