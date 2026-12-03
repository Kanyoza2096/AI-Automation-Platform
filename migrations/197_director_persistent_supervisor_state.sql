-- Persistent Director supervisory aggregate, cycle journal and evidence checkpoints.
-- This is separate from mission state and collaboration provider-attempt receipts.
-- All writes are performed by narrow, service-role-only transactional RPCs.

CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;

CREATE TABLE public.director_supervisors (
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('platform', 'workspace')),
    scope_id TEXT NOT NULL,
    workspace_id TEXT,
    policy_version TEXT NOT NULL,
    version BIGINT NOT NULL DEFAULT 0 CHECK (version >= 0),
    status TEXT NOT NULL DEFAULT 'idle'
        CHECK (status IN ('idle', 'running', 'outcome_unknown', 'available', 'degraded', 'unavailable', 'complete', 'partial', 'unknown', 'failed')),
    latest_checkpoint_id TEXT,
    last_cycle_id TEXT,
    source_cursors JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(source_cursors) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (supervisor_id, scope_type, scope_id),
    CONSTRAINT director_supervisors_scope_contract CHECK (
        (scope_type = 'platform' AND scope_id = 'platform' AND workspace_id IS NULL)
        OR
        (scope_type = 'workspace' AND scope_id <> 'platform'
         AND workspace_id IS NOT NULL AND workspace_id = scope_id)
    ),
    CONSTRAINT director_supervisors_policy_version_length
        CHECK (char_length(policy_version) BETWEEN 1 AND 80)
);

CREATE TABLE public.director_supervisor_cycles (
    cycle_id TEXT PRIMARY KEY,
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    workspace_id TEXT,
    idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    policy_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'committed', 'outcome_unknown', 'failed')),
    reserved_version BIGINT NOT NULL CHECK (reserved_version > 0),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    reason_code TEXT,
    CONSTRAINT director_supervisor_cycles_scope_fk
        FOREIGN KEY (supervisor_id, scope_type, scope_id)
        REFERENCES public.director_supervisors(supervisor_id, scope_type, scope_id)
        ON DELETE RESTRICT,
    CONSTRAINT director_supervisor_cycles_scope_contract CHECK (
        (scope_type = 'platform' AND scope_id = 'platform' AND workspace_id IS NULL)
        OR
        (scope_type = 'workspace' AND scope_id <> 'platform'
         AND workspace_id IS NOT NULL AND workspace_id = scope_id)
    ),
    CONSTRAINT director_supervisor_cycles_idempotency_length
        CHECK (char_length(idempotency_key) BETWEEN 1 AND 160),
    CONSTRAINT director_supervisor_cycles_terminal_time CHECK (
        (status = 'running' AND finished_at IS NULL)
        OR
        (status <> 'running' AND finished_at IS NOT NULL)
    ),
    CONSTRAINT director_supervisor_cycles_scope_idempotency_unique
        UNIQUE (supervisor_id, scope_type, scope_id, idempotency_key),
    CONSTRAINT director_supervisor_cycles_identity_unique
        UNIQUE (cycle_id, supervisor_id, scope_type, scope_id)
);

CREATE INDEX director_supervisor_cycles_scope_started_idx
    ON public.director_supervisor_cycles (scope_type, scope_id, started_at DESC);

ALTER TABLE public.director_supervisors
    ADD CONSTRAINT director_supervisors_last_cycle_fk
    FOREIGN KEY (last_cycle_id, supervisor_id, scope_type, scope_id)
    REFERENCES public.director_supervisor_cycles(cycle_id, supervisor_id, scope_type, scope_id)
    ON DELETE RESTRICT;

CREATE TABLE public.director_supervisor_cycle_transitions (
    transition_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    sequence_number BIGINT NOT NULL CHECK (sequence_number > 0),
    from_status TEXT,
    to_status TEXT NOT NULL CHECK (to_status IN ('reserved', 'running', 'committed', 'outcome_unknown', 'failed')),
    actor_type TEXT NOT NULL CHECK (actor_type IN ('director', 'operator', 'system')),
    actor_id TEXT NOT NULL,
    reason_code TEXT,
    reconciliation_evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(reconciliation_evidence_refs) = 'array'),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_supervisor_transitions_cycle_fk
        FOREIGN KEY (cycle_id, supervisor_id, scope_type, scope_id)
        REFERENCES public.director_supervisor_cycles(cycle_id, supervisor_id, scope_type, scope_id)
        ON DELETE RESTRICT,
    CONSTRAINT director_supervisor_transitions_sequence_unique UNIQUE (cycle_id, sequence_number),
    CONSTRAINT director_supervisor_transitions_identity_unique UNIQUE (transition_id, cycle_id)
);

CREATE INDEX director_supervisor_transitions_cycle_timeline_idx
    ON public.director_supervisor_cycle_transitions (cycle_id, sequence_number);

CREATE TABLE public.director_supervisor_observation_receipts (
    receipt_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL,
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    source_scope_type TEXT NOT NULL CHECK (source_scope_type IN ('platform', 'workspace')),
    source_scope_id TEXT NOT NULL,
    source_workspace_id TEXT,
    producer_id TEXT NOT NULL,
    contract_name TEXT NOT NULL,
    source_version TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('accepted', 'rejected', 'quarantined')),
    evidence_ref TEXT,
    correlation_id TEXT,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(metadata) = 'object'),
    CONSTRAINT director_supervisor_receipts_cycle_fk
        FOREIGN KEY (cycle_id, supervisor_id, scope_type, scope_id)
        REFERENCES public.director_supervisor_cycles(cycle_id, supervisor_id, scope_type, scope_id)
        ON DELETE RESTRICT,
    CONSTRAINT director_supervisor_receipts_source_scope CHECK (
        (source_scope_type = 'platform' AND source_scope_id = 'platform' AND source_workspace_id IS NULL)
        OR
        (source_scope_type = 'workspace' AND source_scope_id <> 'platform'
         AND source_workspace_id IS NOT NULL AND source_workspace_id = source_scope_id)
    ),
    CONSTRAINT director_supervisor_receipts_source_access_scope CHECK (
        (scope_type = 'platform' AND source_scope_type = 'platform')
        OR
        (scope_type = 'workspace' AND (
            source_scope_type = 'platform'
            OR (source_scope_type = 'workspace' AND source_scope_id = scope_id)
        ))
    ),
    CONSTRAINT director_supervisor_receipts_fields_length CHECK (
        char_length(receipt_id) BETWEEN 1 AND 240
        AND position(chr(10) IN receipt_id) = 0
        AND position(chr(13) IN receipt_id) = 0
        AND char_length(producer_id) BETWEEN 1 AND 160
        AND char_length(contract_name) BETWEEN 1 AND 160
        AND char_length(source_version) BETWEEN 1 AND 160
        AND (evidence_ref IS NULL OR char_length(evidence_ref) <= 512)
        AND (correlation_id IS NULL OR char_length(correlation_id) <= 160)
        AND octet_length(metadata::text) <= 12000
    ),
    CONSTRAINT director_supervisor_receipts_cycle_id_unique UNIQUE (cycle_id, receipt_id)
);

CREATE INDEX director_supervisor_receipts_scope_observed_idx
    ON public.director_supervisor_observation_receipts (scope_type, scope_id, observed_at DESC);

CREATE TABLE public.director_supervisor_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL UNIQUE,
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    aggregate_version BIGINT NOT NULL CHECK (aggregate_version > 0),
    receipt_ids JSONB NOT NULL CHECK (jsonb_typeof(receipt_ids) = 'array'),
    evidence_digest TEXT NOT NULL CHECK (evidence_digest ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_supervisor_checkpoints_cycle_fk
        FOREIGN KEY (cycle_id, supervisor_id, scope_type, scope_id)
        REFERENCES public.director_supervisor_cycles(cycle_id, supervisor_id, scope_type, scope_id)
        ON DELETE RESTRICT,
    CONSTRAINT director_supervisor_checkpoints_receipt_count CHECK (jsonb_array_length(receipt_ids) <= 100),
    CONSTRAINT director_supervisor_checkpoints_identity_unique
        UNIQUE (checkpoint_id, supervisor_id, scope_type, scope_id)
);

ALTER TABLE public.director_supervisors
    ADD CONSTRAINT director_supervisors_latest_checkpoint_fk
    FOREIGN KEY (latest_checkpoint_id, supervisor_id, scope_type, scope_id)
    REFERENCES public.director_supervisor_checkpoints(checkpoint_id, supervisor_id, scope_type, scope_id)
    ON DELETE RESTRICT;

CREATE TABLE public.director_supervisor_assessments (
    assessment_id TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL UNIQUE,
    supervisor_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('complete', 'partial', 'unknown', 'unavailable', 'failed')),
    evidence_digest TEXT NOT NULL CHECK (evidence_digest ~ '^[0-9a-f]{64}$'),
    assessment_payload JSONB NOT NULL CHECK (jsonb_typeof(assessment_payload) = 'object'),
    authority TEXT NOT NULL DEFAULT 'advisory' CHECK (authority = 'advisory'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_supervisor_assessments_cycle_fk
        FOREIGN KEY (cycle_id, supervisor_id, scope_type, scope_id)
        REFERENCES public.director_supervisor_cycles(cycle_id, supervisor_id, scope_type, scope_id)
        ON DELETE RESTRICT,
    CONSTRAINT director_supervisor_assessments_payload_size CHECK (octet_length(assessment_payload::text) <= 24000)
);

ALTER TABLE public.director_supervisors ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_supervisor_cycles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_supervisor_cycle_transitions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_supervisor_observation_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_supervisor_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_supervisor_assessments ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_supervisors FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_supervisor_cycles FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_supervisor_cycle_transitions FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_supervisor_observation_receipts FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_supervisor_checkpoints FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_supervisor_assessments FROM PUBLIC, anon, authenticated, service_role;

GRANT SELECT ON TABLE public.director_supervisors TO service_role;
GRANT SELECT ON TABLE public.director_supervisor_cycles TO service_role;
GRANT SELECT ON TABLE public.director_supervisor_cycle_transitions TO service_role;
GRANT SELECT ON TABLE public.director_supervisor_observation_receipts TO service_role;
GRANT SELECT ON TABLE public.director_supervisor_checkpoints TO service_role;
GRANT SELECT ON TABLE public.director_supervisor_assessments TO service_role;

CREATE OR REPLACE FUNCTION public.reserve_director_supervisor_cycle(
    p_supervisor_id TEXT,
    p_scope_type TEXT,
    p_scope_id TEXT,
    p_workspace_id TEXT,
    p_policy_version TEXT,
    p_expected_version BIGINT,
    p_cycle_id TEXT,
    p_idempotency_key TEXT,
    p_request_fingerprint TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    supervisor_row public.director_supervisors%ROWTYPE;
    existing_cycle public.director_supervisor_cycles%ROWTYPE;
    next_version BIGINT;
BEGIN
    IF NULLIF(btrim(p_supervisor_id), '') IS NULL
       OR p_scope_type IS NULL OR p_scope_type NOT IN ('platform', 'workspace')
       OR NULLIF(btrim(p_scope_id), '') IS NULL
       OR (p_scope_type = 'platform' AND (p_scope_id <> 'platform' OR p_workspace_id IS NOT NULL))
       OR (p_scope_type = 'workspace' AND (p_scope_id = 'platform' OR p_workspace_id IS DISTINCT FROM p_scope_id))
       OR NULLIF(btrim(p_policy_version), '') IS NULL OR char_length(p_policy_version) > 80
       OR p_expected_version IS NULL OR p_expected_version < 0
       OR NULLIF(btrim(p_cycle_id), '') IS NULL OR char_length(p_cycle_id) > 240
       OR NULLIF(btrim(p_idempotency_key), '') IS NULL OR char_length(p_idempotency_key) > 160
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'director_supervisor_cycle_reservation_invalid';
    END IF;

    INSERT INTO public.director_supervisors (
        supervisor_id, scope_type, scope_id, workspace_id, policy_version
    ) VALUES (
        p_supervisor_id, p_scope_type, p_scope_id, p_workspace_id, p_policy_version
    ) ON CONFLICT (supervisor_id, scope_type, scope_id) DO NOTHING;

    SELECT * INTO supervisor_row
      FROM public.director_supervisors
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
       AND workspace_id IS NOT DISTINCT FROM p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_supervisor_scope_not_found';
    END IF;
    IF supervisor_row.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'director_supervisor_policy_version_conflict';
    END IF;

    SELECT * INTO existing_cycle
      FROM public.director_supervisor_cycles
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
       AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF existing_cycle.request_fingerprint IS DISTINCT FROM p_request_fingerprint THEN
            RAISE EXCEPTION 'director_supervisor_cycle_idempotency_conflict';
        END IF;
        RETURN jsonb_build_object(
            'replayed', TRUE, 'cycle_id', existing_cycle.cycle_id,
            'status', existing_cycle.status, 'version', supervisor_row.version
        );
    END IF;

    IF supervisor_row.version <> p_expected_version THEN
        RETURN jsonb_build_object(
            'conflict', TRUE, 'expected_version', p_expected_version,
            'actual_version', supervisor_row.version
        );
    END IF;
    IF supervisor_row.status = 'running' THEN
        RETURN jsonb_build_object('conflict', TRUE, 'reason', 'supervisor_cycle_already_running');
    END IF;
    IF supervisor_row.status = 'outcome_unknown' THEN
        RETURN jsonb_build_object('conflict', TRUE, 'reason', 'supervisor_outcome_unknown_requires_reconciliation');
    END IF;

    next_version := supervisor_row.version + 1;
    INSERT INTO public.director_supervisor_cycles (
        cycle_id, supervisor_id, scope_type, scope_id, workspace_id,
        idempotency_key, request_fingerprint, policy_version, status, reserved_version
    ) VALUES (
        p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id, p_workspace_id,
        p_idempotency_key, p_request_fingerprint, p_policy_version, 'running', next_version
    );

    INSERT INTO public.director_supervisor_cycle_transitions (
        transition_id, cycle_id, supervisor_id, scope_type, scope_id,
        sequence_number, from_status, to_status, actor_type, actor_id
    ) VALUES
      (p_cycle_id || ':t1', p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
       1, NULL, 'reserved', 'system', 'persistent-director'),
      (p_cycle_id || ':t2', p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
       2, 'reserved', 'running', 'system', 'persistent-director');

    UPDATE public.director_supervisors
       SET version = next_version, status = 'running',
           last_cycle_id = p_cycle_id, updated_at = NOW()
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id;

    RETURN jsonb_build_object(
        'replayed', FALSE, 'cycle_id', p_cycle_id,
        'status', 'running', 'version', next_version
    );
END;
$function$;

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
            convert_to(COALESCE(string_agg(ids.value, E'\\n' ORDER BY ids.value COLLATE "C"), ''), 'UTF8'),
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

CREATE OR REPLACE FUNCTION public.mark_director_supervisor_cycle_unknown(
    p_supervisor_id TEXT,
    p_scope_type TEXT,
    p_scope_id TEXT,
    p_cycle_id TEXT,
    p_expected_version BIGINT,
    p_reason_code TEXT DEFAULT 'process_interrupted'
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    supervisor_row public.director_supervisors%ROWTYPE;
    cycle_row public.director_supervisor_cycles%ROWTYPE;
    next_version BIGINT;
BEGIN
    IF NULLIF(btrim(p_supervisor_id), '') IS NULL
       OR p_scope_type IS NULL OR p_scope_type NOT IN ('platform', 'workspace')
       OR NULLIF(btrim(p_scope_id), '') IS NULL
       OR NULLIF(btrim(p_cycle_id), '') IS NULL
       OR p_expected_version IS NULL OR p_expected_version < 0 THEN
        RAISE EXCEPTION 'director_supervisor_cycle_unknown_request_invalid';
    END IF;

    SELECT * INTO supervisor_row
      FROM public.director_supervisors
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_supervisor_cycle_version_conflict';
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
    IF cycle_row.status = 'outcome_unknown'
       AND supervisor_row.status = 'outcome_unknown'
       AND supervisor_row.last_cycle_id = p_cycle_id THEN
        RETURN jsonb_build_object(
            'cycle_id', p_cycle_id, 'status', 'outcome_unknown',
            'version', supervisor_row.version, 'replayed', TRUE
        );
    END IF;
    IF supervisor_row.version <> p_expected_version THEN
        RAISE EXCEPTION 'director_supervisor_cycle_version_conflict';
    END IF;
    IF cycle_row.status <> 'running'
       OR supervisor_row.last_cycle_id IS DISTINCT FROM p_cycle_id
       OR supervisor_row.status <> 'running' THEN
        RAISE EXCEPTION 'director_supervisor_cycle_not_running';
    END IF;

    next_version := supervisor_row.version + 1;
    UPDATE public.director_supervisor_cycles
       SET status = 'outcome_unknown', finished_at = NOW(),
           reason_code = NULLIF(left(p_reason_code, 120), '')
     WHERE cycle_id = p_cycle_id;

    INSERT INTO public.director_supervisor_cycle_transitions (
        transition_id, cycle_id, supervisor_id, scope_type, scope_id,
        sequence_number, from_status, to_status, actor_type, actor_id, reason_code
    ) VALUES (
        p_cycle_id || ':t3', p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        3, 'running', 'outcome_unknown', 'system', 'persistent-director',
        NULLIF(left(p_reason_code, 120), '')
    );

    UPDATE public.director_supervisors
       SET version = next_version, status = 'outcome_unknown', updated_at = NOW()
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id;

    RETURN jsonb_build_object('cycle_id', p_cycle_id, 'status', 'outcome_unknown', 'version', next_version);
END;
$function$;

CREATE OR REPLACE FUNCTION public.reconcile_director_supervisor_unknown_cycle(
    p_supervisor_id TEXT,
    p_scope_type TEXT,
    p_scope_id TEXT,
    p_cycle_id TEXT,
    p_expected_version BIGINT,
    p_idempotency_key TEXT,
    p_actor_id TEXT,
    p_evidence_refs JSONB,
    p_reason_code TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    supervisor_row public.director_supervisors%ROWTYPE;
    cycle_row public.director_supervisor_cycles%ROWTYPE;
    prior_transition public.director_supervisor_cycle_transitions%ROWTYPE;
    transition_key TEXT;
    evidence_count INTEGER;
    evidence_distinct_count INTEGER;
    next_version BIGINT;
BEGIN
    IF NULLIF(btrim(p_supervisor_id), '') IS NULL
       OR p_scope_type IS NULL OR p_scope_type NOT IN ('platform', 'workspace')
       OR NULLIF(btrim(p_scope_id), '') IS NULL
       OR NULLIF(btrim(p_cycle_id), '') IS NULL
       OR p_expected_version IS NULL OR p_expected_version < 0
       OR NULLIF(btrim(p_idempotency_key), '') IS NULL
       OR char_length(p_idempotency_key) > 128
       OR position(chr(10) IN p_idempotency_key) > 0
       OR position(chr(13) IN p_idempotency_key) > 0
       OR NULLIF(btrim(p_actor_id), '') IS NULL OR char_length(p_actor_id) > 160
       OR NULLIF(btrim(p_reason_code), '') IS NULL OR char_length(p_reason_code) > 120
       OR p_evidence_refs IS NULL
       OR jsonb_typeof(p_evidence_refs) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_request_invalid';
    END IF;
    IF jsonb_array_length(p_evidence_refs) < 1
       OR jsonb_array_length(p_evidence_refs) > 20 THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_evidence_count_invalid';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM jsonb_array_elements(p_evidence_refs) AS item(value)
         WHERE jsonb_typeof(item.value) IS DISTINCT FROM 'string'
            OR NULLIF(btrim(item.value #>> '{}'), '') IS NULL
            OR char_length(item.value #>> '{}') > 512
            OR (item.value #>> '{}') IS DISTINCT FROM btrim(item.value #>> '{}')
    ) THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_evidence_invalid';
    END IF;
    SELECT count(*), count(DISTINCT item.value)
      INTO evidence_count, evidence_distinct_count
      FROM jsonb_array_elements_text(p_evidence_refs) AS item(value);
    IF evidence_count <> evidence_distinct_count THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_evidence_duplicate';
    END IF;

    transition_key := encode(
        extensions.digest(
            convert_to(
                p_supervisor_id || E'\n' || p_scope_type || E'\n' || p_scope_id
                || E'\n' || p_cycle_id || E'\n' || p_idempotency_key,
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );

    -- Serialize retries sharing the same operator idempotency key before
    -- inspecting the append-only journal, preventing a concurrent double insert.
    PERFORM pg_advisory_xact_lock(hashtextextended(transition_key, 0));

    SELECT * INTO prior_transition
      FROM public.director_supervisor_cycle_transitions
     WHERE transition_id = transition_key;
    IF FOUND THEN
        IF prior_transition.cycle_id = p_cycle_id
           AND prior_transition.supervisor_id = p_supervisor_id
           AND prior_transition.scope_type = p_scope_type
           AND prior_transition.scope_id = p_scope_id
           AND prior_transition.from_status = 'outcome_unknown'
           AND prior_transition.to_status = 'failed'
           AND prior_transition.actor_type = 'operator'
           AND prior_transition.actor_id = p_actor_id
           AND prior_transition.reason_code = p_reason_code
           AND prior_transition.reconciliation_evidence_refs = p_evidence_refs THEN
            SELECT version INTO next_version
              FROM public.director_supervisors
             WHERE supervisor_id = p_supervisor_id
               AND scope_type = p_scope_type
               AND scope_id = p_scope_id;
            RETURN jsonb_build_object(
                'cycle_id', p_cycle_id, 'status', 'failed',
                'version', next_version, 'replayed', TRUE
            );
        END IF;
        RAISE EXCEPTION 'director_supervisor_reconciliation_idempotency_conflict';
    END IF;

    SELECT * INTO supervisor_row
      FROM public.director_supervisors
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_scope_not_found';
    END IF;
    IF supervisor_row.version <> p_expected_version THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_version_conflict';
    END IF;
    IF supervisor_row.status <> 'outcome_unknown'
       OR supervisor_row.last_cycle_id IS DISTINCT FROM p_cycle_id THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_not_current_unknown';
    END IF;

    SELECT * INTO cycle_row
      FROM public.director_supervisor_cycles
     WHERE cycle_id = p_cycle_id
       AND supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id
     FOR UPDATE;
    IF NOT FOUND OR cycle_row.status <> 'outcome_unknown' THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_cycle_not_unknown';
    END IF;

    -- A supervisor commit is one database transaction. If any receipt,
    -- checkpoint or assessment exists for an unknown cycle, refuse to guess
    -- or overwrite inconsistent/partially migrated state.
    IF EXISTS (
        SELECT 1 FROM public.director_supervisor_observation_receipts
         WHERE cycle_id = p_cycle_id
           AND supervisor_id = p_supervisor_id
           AND scope_type = p_scope_type AND scope_id = p_scope_id
    ) OR EXISTS (
        SELECT 1 FROM public.director_supervisor_checkpoints
         WHERE cycle_id = p_cycle_id
           AND supervisor_id = p_supervisor_id
           AND scope_type = p_scope_type AND scope_id = p_scope_id
    ) OR EXISTS (
        SELECT 1 FROM public.director_supervisor_assessments
         WHERE cycle_id = p_cycle_id
           AND supervisor_id = p_supervisor_id
           AND scope_type = p_scope_type AND scope_id = p_scope_id
    ) THEN
        RAISE EXCEPTION 'director_supervisor_reconciliation_partial_commit_artifacts';
    END IF;

    next_version := supervisor_row.version + 1;
    UPDATE public.director_supervisor_cycles
       SET status = 'failed', reason_code = p_reason_code
     WHERE cycle_id = p_cycle_id
       AND supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id;

    INSERT INTO public.director_supervisor_cycle_transitions (
        transition_id, cycle_id, supervisor_id, scope_type, scope_id,
        sequence_number, from_status, to_status, actor_type, actor_id,
        reason_code, reconciliation_evidence_refs
    ) VALUES (
        transition_key, p_cycle_id, p_supervisor_id, p_scope_type, p_scope_id,
        4, 'outcome_unknown', 'failed', 'operator', p_actor_id,
        p_reason_code, p_evidence_refs
    );

    UPDATE public.director_supervisors
       SET version = next_version, status = 'failed', updated_at = NOW()
     WHERE supervisor_id = p_supervisor_id
       AND scope_type = p_scope_type
       AND scope_id = p_scope_id;

    RETURN jsonb_build_object(
        'cycle_id', p_cycle_id, 'status', 'failed',
        'version', next_version, 'replayed', FALSE
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.reserve_director_supervisor_cycle(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.commit_director_supervisor_cycle(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, TEXT, TEXT, JSONB, JSONB, JSONB, JSONB) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_director_supervisor_cycle_unknown(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.reconcile_director_supervisor_unknown_cycle(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, JSONB, TEXT) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.reserve_director_supervisor_cycle(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.commit_director_supervisor_cycle(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, TEXT, TEXT, JSONB, JSONB, JSONB, JSONB) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_director_supervisor_cycle_unknown(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.reconcile_director_supervisor_unknown_cycle(TEXT, TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, JSONB, TEXT) TO service_role;

COMMENT ON TABLE public.director_supervisors IS
    'Persistent Director supervisory aggregate. Separate from mission state and provider collaboration attempts.';
COMMENT ON TABLE public.director_supervisor_cycle_transitions IS
    'Append-only, sequenced supervisory lifecycle journal. Every cycle transition is transactionally committed.';
COMMENT ON TABLE public.director_supervisor_observation_receipts IS
    'Immutable observation provenance receipts; supervisor scope and source scope are stored independently.';
COMMENT ON TABLE public.director_supervisor_checkpoints IS
    'Immutable checkpoints binding one cycle, aggregate version, exact observation receipt set and evidence digest.';
COMMENT ON TABLE public.director_supervisor_assessments IS
    'Immutable advisory-only Director assessments. These records grant no execution authority.';
