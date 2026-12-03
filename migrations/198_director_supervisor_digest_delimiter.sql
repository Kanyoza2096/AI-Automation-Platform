-- Persistent Director digest parity fix.
-- The evidence digest contract is SHA-256 over sorted receipt IDs joined by a real LF byte,
-- matching services/director/supervision/contracts.py::evidence_set_digest.
-- Migration 197's first validation pass used a literal backslash+n; replace the RPC without
-- changing the tables, privileges, lifecycle, or any existing supervisor records.

CREATE OR REPLACE FUNCTION public.commit_director_supervisor_cycle(
    p_supervisor_id TEXT,
    p_scope_type TEXT,
    p_scope_id TEXT,
    p_cycle_id TEXT,
    p_expected_version BIGINT,
    p_checkpoint_id TEXT,
    p_assessment_id TEXT,
    p_assessment_status TEXT,
    p_evidence_digest TEXT,
    p_receipts JSONB,
    p_receipt_ids JSONB,
    p_assessment_payload JSONB,
    p_source_cursors JSONB DEFAULT '{}'::jsonb
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    supervisor_row public.director_supervisors%ROWTYPE;
    cycle_row public.director_supervisor_cycles%ROWTYPE;
    receipt_count INTEGER;
    receipt_id_count INTEGER;
    receipt_id_distinct_count INTEGER;
    computed_evidence_digest TEXT;
    next_version BIGINT;
BEGIN
    IF p_scope_type IS NULL OR p_scope_type NOT IN ('platform', 'workspace')
       OR NULLIF(btrim(p_scope_id), '') IS NULL
       OR NULLIF(btrim(p_supervisor_id), '') IS NULL
       OR NULLIF(btrim(p_cycle_id), '') IS NULL
       OR NULLIF(btrim(p_checkpoint_id), '') IS NULL
       OR NULLIF(btrim(p_assessment_id), '') IS NULL
       OR p_assessment_status IS NULL OR p_assessment_status NOT IN ('complete', 'partial', 'unknown', 'unavailable', 'failed')
       OR p_evidence_digest IS NULL OR p_evidence_digest !~ '^[0-9a-f]{64}$'
       OR p_receipts IS NULL OR jsonb_typeof(p_receipts) IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_receipts) > 100
       OR p_receipt_ids IS NULL OR jsonb_typeof(p_receipt_ids) IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_receipt_ids) > 100
       OR p_assessment_payload IS NULL OR jsonb_typeof(p_assessment_payload) IS DISTINCT FROM 'object'
       OR octet_length(p_assessment_payload::text) > 24000
       OR p_source_cursors IS NULL OR jsonb_typeof(p_source_cursors) IS DISTINCT FROM 'object'
       OR octet_length(p_source_cursors::text) > 8000 THEN
        RAISE EXCEPTION 'director_supervisor_cycle_commit_invalid';
    END IF;

    SELECT * INTO supervisor_row
      FROM public.director_supervisors
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_supervisor_not_found';
    END IF;
    SELECT * INTO cycle_row
      FROM public.director_supervisor_cycles
     WHERE cycle_id = p_cycle_id
       AND supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_supervisor_cycle_not_found';
    END IF;

    -- Validate the caller's receipt identity set before either a first commit
    -- or an idempotent replay. A replay must prove it is the same durable
    -- evidence, not merely reuse the same checkpoint ID and SHA digest field.
    IF jsonb_array_length(p_receipts) <> jsonb_array_length(p_receipt_ids)
       OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(p_receipts) AS item(value)
             WHERE jsonb_typeof(item.value) IS DISTINCT FROM 'object'
       )
       OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(p_receipt_ids) AS item(value)
             WHERE jsonb_typeof(item.value) IS DISTINCT FROM 'string'
                OR NULLIF(btrim(item.value #>> '{}'), '') IS NULL
                OR char_length(item.value #>> '{}') > 240
                OR position(chr(10) IN item.value #>> '{}') > 0
                OR position(chr(13) IN item.value #>> '{}') > 0
       ) THEN
        RAISE EXCEPTION 'director_supervisor_cycle_commit_receipt_input_invalid';
    END IF;

    SELECT count(*), count(DISTINCT ids.value)
      INTO receipt_id_count, receipt_id_distinct_count
      FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value);
    IF receipt_id_count <> receipt_id_distinct_count THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_duplicate_receipt_id';
    END IF;

    -- The fact rows and receipt-ID manifest must describe the same unique set.
    IF EXISTS (
        SELECT 1
          FROM jsonb_to_recordset(p_receipts) AS x(receipt_id TEXT)
         WHERE x.receipt_id IS NULL
            OR NOT (p_receipt_ids ? x.receipt_id)
    ) OR EXISTS (
        SELECT 1
          FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value)
         WHERE NOT EXISTS (
             SELECT 1
               FROM jsonb_to_recordset(p_receipts) AS x(receipt_id TEXT)
              WHERE x.receipt_id = ids.value
         )
    ) THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_receipt_set_mismatch';
    END IF;

    SELECT encode(
        extensions.digest(
            convert_to(COALESCE(string_agg(ids.value, E'\n' ORDER BY ids.value COLLATE "C"), ''), 'UTF8'),
            'sha256'
        ),
        'hex'
    ) INTO computed_evidence_digest
      FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value);
    IF computed_evidence_digest IS DISTINCT FROM p_evidence_digest THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_evidence_digest_mismatch';
    END IF;

    IF cycle_row.status = 'committed' THEN
        IF NOT EXISTS (
            SELECT 1
              FROM public.director_supervisor_checkpoints checkpoint
             WHERE checkpoint.cycle_id = p_cycle_id
               AND checkpoint.checkpoint_id = p_checkpoint_id
               AND checkpoint.evidence_digest = p_evidence_digest
               AND jsonb_array_length(checkpoint.receipt_ids) = jsonb_array_length(p_receipt_ids)
               AND NOT EXISTS (
                    SELECT 1
                      FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value)
                     WHERE NOT (checkpoint.receipt_ids ? ids.value)
               )
        ) OR NOT EXISTS (
            SELECT 1
              FROM public.director_supervisor_assessments assessment
             WHERE assessment.cycle_id = p_cycle_id
               AND assessment.assessment_id = p_assessment_id
               AND assessment.status = p_assessment_status
               AND assessment.evidence_digest = p_evidence_digest
               AND assessment.assessment_payload =
                   p_assessment_payload || jsonb_build_object(
                       'authority', 'advisory',
                       'grants_execution_authority', FALSE
                   )
        ) OR (
            SELECT count(*)
              FROM public.director_supervisor_observation_receipts receipt
             WHERE receipt.cycle_id = p_cycle_id
               AND receipt.supervisor_id = p_supervisor_id
               AND receipt.scope_type = p_scope_type
               AND receipt.scope_id = p_scope_id
        ) <> jsonb_array_length(p_receipts)
        OR EXISTS (
            SELECT 1
              FROM jsonb_to_recordset(p_receipts) AS x(
                  receipt_id TEXT, source_scope_type TEXT, source_scope_id TEXT,
                  source_workspace_id TEXT, producer_id TEXT, contract_name TEXT,
                  source_version TEXT, observed_at TIMESTAMPTZ, disposition TEXT,
                  evidence_ref TEXT, correlation_id TEXT, metadata JSONB
              )
              LEFT JOIN public.director_supervisor_observation_receipts receipt
                ON receipt.cycle_id = p_cycle_id
               AND receipt.supervisor_id = p_supervisor_id
               AND receipt.scope_type = p_scope_type
               AND receipt.scope_id = p_scope_id
               AND receipt.receipt_id = x.receipt_id
             WHERE receipt.receipt_id IS NULL
                OR receipt.source_scope_type IS DISTINCT FROM x.source_scope_type
                OR receipt.source_scope_id IS DISTINCT FROM x.source_scope_id
                OR receipt.source_workspace_id IS DISTINCT FROM x.source_workspace_id
                OR receipt.producer_id IS DISTINCT FROM x.producer_id
                OR receipt.contract_name IS DISTINCT FROM x.contract_name
                OR receipt.source_version IS DISTINCT FROM x.source_version
                OR receipt.observed_at IS DISTINCT FROM x.observed_at
                OR receipt.disposition IS DISTINCT FROM x.disposition
                OR receipt.evidence_ref IS DISTINCT FROM x.evidence_ref
                OR receipt.correlation_id IS DISTINCT FROM x.correlation_id
                OR receipt.metadata IS DISTINCT FROM COALESCE(x.metadata, '{}'::jsonb)
        ) THEN
            RAISE EXCEPTION 'director_supervisor_cycle_commit_idempotency_conflict';
        END IF;
        RETURN jsonb_build_object(
            'committed', TRUE, 'replayed', TRUE, 'cycle_id', p_cycle_id,
            'checkpoint_id', p_checkpoint_id, 'assessment_id', p_assessment_id,
            'version', supervisor_row.version, 'status', supervisor_row.status
        );
    END IF;
    IF supervisor_row.version <> p_expected_version THEN
        RETURN jsonb_build_object('conflict', TRUE, 'actual_version', supervisor_row.version);
    END IF;
    IF cycle_row.status <> 'running'
       OR supervisor_row.last_cycle_id IS DISTINCT FROM p_cycle_id
       OR supervisor_row.status <> 'running' THEN
        RAISE EXCEPTION 'director_supervisor_cycle_not_current_running';
    END IF;
    IF cycle_row.reserved_version <> p_expected_version THEN
        RAISE EXCEPTION 'director_supervisor_cycle_version_mismatch';
    END IF;

    INSERT INTO public.director_supervisor_observation_receipts (
        receipt_id, cycle_id, supervisor_id, scope_type, scope_id,
        source_scope_type, source_scope_id, source_workspace_id,
        producer_id, contract_name, source_version, observed_at,
        disposition, evidence_ref, correlation_id, metadata
    )
    SELECT
        x.receipt_id, p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        x.source_scope_type, x.source_scope_id, x.source_workspace_id,
        x.producer_id, x.contract_name, x.source_version, x.observed_at,
        x.disposition, x.evidence_ref, x.correlation_id, COALESCE(x.metadata, '{}'::jsonb)
    FROM jsonb_to_recordset(p_receipts) AS x(
        receipt_id TEXT, source_scope_type TEXT, source_scope_id TEXT,
        source_workspace_id TEXT, producer_id TEXT, contract_name TEXT,
        source_version TEXT, observed_at TIMESTAMPTZ, disposition TEXT,
        evidence_ref TEXT, correlation_id TEXT, metadata JSONB
    );

    GET DIAGNOSTICS receipt_count = ROW_COUNT;
    IF receipt_count <> jsonb_array_length(p_receipts)
       OR jsonb_array_length(p_receipt_ids) <> receipt_count THEN
        RAISE EXCEPTION 'director_supervisor_receipt_count_mismatch';
    END IF;

    SELECT count(*), count(DISTINCT ids.value)
      INTO receipt_id_count, receipt_id_distinct_count
      FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value);
    IF receipt_id_count <> receipt_id_distinct_count THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_duplicate_receipt_id';
    END IF;

    SELECT encode(
        extensions.digest(
            convert_to(COALESCE(string_agg(ids.value, E'\n' ORDER BY ids.value COLLATE "C"), ''), 'UTF8'),
            'sha256'
        ),
        'hex'
    ) INTO computed_evidence_digest
      FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value);
    IF computed_evidence_digest IS DISTINCT FROM p_evidence_digest THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_evidence_digest_mismatch';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(p_receipt_ids) AS ids(value)
        WHERE NOT EXISTS (
            SELECT 1 FROM public.director_supervisor_observation_receipts r
             WHERE r.cycle_id = p_cycle_id AND r.receipt_id = ids.value
        )
    ) OR EXISTS (
        SELECT 1 FROM public.director_supervisor_observation_receipts r
         WHERE r.cycle_id = p_cycle_id
           AND NOT (p_receipt_ids ? r.receipt_id)
    ) THEN
        RAISE EXCEPTION 'director_supervisor_checkpoint_receipt_set_mismatch';
    END IF;

    next_version := supervisor_row.version + 1;
    INSERT INTO public.director_supervisor_checkpoints (
        checkpoint_id, cycle_id, supervisor_id, scope_type, scope_id,
        aggregate_version, receipt_ids, evidence_digest
    ) VALUES (
        p_checkpoint_id, p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        next_version, p_receipt_ids, p_evidence_digest
    );

    INSERT INTO public.director_supervisor_assessments (
        assessment_id, cycle_id, supervisor_id, scope_type, scope_id,
        status, evidence_digest, assessment_payload, authority
    ) VALUES (
        p_assessment_id, p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        p_assessment_status, p_evidence_digest,
        p_assessment_payload || jsonb_build_object('authority', 'advisory', 'grants_execution_authority', false),
        'advisory'
    );

    UPDATE public.director_supervisor_cycles
       SET status = 'committed', finished_at = NOW()
     WHERE cycle_id = p_cycle_id;

    INSERT INTO public.director_supervisor_cycle_transitions (
        transition_id, cycle_id, supervisor_id, scope_type, scope_id,
        sequence_number, from_status, to_status, actor_type, actor_id
    ) VALUES (
        p_cycle_id || ':t3', p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        3, 'running', 'committed', 'system', 'persistent-director'
    );

    UPDATE public.director_supervisors
       SET version = next_version, status = p_assessment_status,
           latest_checkpoint_id = p_checkpoint_id,
           source_cursors = p_source_cursors,
           updated_at = NOW()
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id;

    RETURN jsonb_build_object(
        'committed', TRUE, 'cycle_id', p_cycle_id,
        'checkpoint_id', p_checkpoint_id, 'assessment_id', p_assessment_id,
        'version', next_version, 'status', p_assessment_status
    );
END;
$function$;
