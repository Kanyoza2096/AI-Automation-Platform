-- AI Brain Phase 5 durable stores on PostgreSQL/Supabase.
-- Version 244 follows the current staging migration sequence through 243.
--
-- The Phase 5 evidence graph, AI receipt journal, decision replay snapshots and
-- recoverable AI chain manifests previously lived only in a local SQLite file.
-- A local file is not durable on Render's ephemeral filesystem and is not
-- shared between instances. These tables give the same append-only contracts a
-- shared PostgreSQL home using the existing service-role Supabase client.
--
-- Invariants:
--   * every row is workspace-scoped and indexed by workspace_id;
--   * node/edge identity is unique and fingerprints are unique;
--   * evidence edges carry a composite foreign key to their nodes, so an edge
--     can never bind nodes from another workspace;
--   * JSONB payloads are bounded;
--   * evidence snapshot insertion is a single transactional RPC that validates
--     workspace identity before writing and is idempotent on node_id/edge_id;
--   * UPDATE and DELETE are rejected by trigger for every role, including the
--     service role. The backend only ever appends.
--
-- No public Data API role may read these tables. RLS is enabled and anon /
-- authenticated are revoked. The backend uses only the server service client.

-- ── evidence graph ───────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.intelligence_evidence_nodes (
    node_id         TEXT PRIMARY KEY,
    node_type       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL CHECK (workspace_id <> ''),
    payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
    provenance      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TEXT NOT NULL,
    schema_version  TEXT NOT NULL,
    fingerprint     TEXT NOT NULL UNIQUE,
    inserted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT intelligence_evidence_nodes_payload_bound
        CHECK (pg_column_size(payload) <= 262144),
    CONSTRAINT intelligence_evidence_nodes_provenance_bound
        CHECK (pg_column_size(provenance) <= 262144),
    -- Composite identity lets evidence edges enforce workspace identity in the
    -- database rather than relying on application discipline alone.
    UNIQUE (workspace_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_ieg_nodes_workspace_created
    ON public.intelligence_evidence_nodes (workspace_id, created_at, node_id);
CREATE INDEX IF NOT EXISTS idx_ieg_nodes_workspace_type_created
    ON public.intelligence_evidence_nodes (workspace_id, node_type, created_at, node_id);

CREATE TABLE IF NOT EXISTS public.intelligence_evidence_edges (
    edge_id         TEXT PRIMARY KEY,
    source_node_id  TEXT NOT NULL,
    target_node_id  TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    target_type     TEXT NOT NULL,
    workspace_id    TEXT NOT NULL CHECK (workspace_id <> ''),
    relation        TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    schema_version  TEXT NOT NULL,
    inserted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (workspace_id, source_node_id)
        REFERENCES public.intelligence_evidence_nodes (workspace_id, node_id),
    FOREIGN KEY (workspace_id, target_node_id)
        REFERENCES public.intelligence_evidence_nodes (workspace_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_ieg_edges_workspace_created
    ON public.intelligence_evidence_edges (workspace_id, created_at, edge_id);
CREATE INDEX IF NOT EXISTS idx_ieg_edges_target
    ON public.intelligence_evidence_edges (workspace_id, target_node_id);

-- ── append-only AI receipt journal ───────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_receipts (
    receipt_fingerprint  TEXT NOT NULL,
    workspace_id         TEXT NOT NULL CHECK (workspace_id <> ''),
    provider             TEXT NOT NULL,
    model                TEXT NOT NULL,
    correlation_id       TEXT NOT NULL,
    request_fingerprint  TEXT NOT NULL,
    status               TEXT NOT NULL,
    -- Stored as exact serialized JSON so the receipt fingerprint projection is
    -- byte-for-byte reproducible across storage backends.
    receipt_json         TEXT NOT NULL,
    schema_version       TEXT NOT NULL,
    position             BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    inserted_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ai_receipts_workspace_fingerprint_pk
        PRIMARY KEY (workspace_id, receipt_fingerprint),
    CONSTRAINT ai_receipts_payload_bound
        CHECK (octet_length(receipt_json) <= 1048576)
);

CREATE INDEX IF NOT EXISTS idx_ai_receipts_workspace_position
    ON public.ai_receipts (workspace_id, position DESC);
CREATE INDEX IF NOT EXISTS idx_ai_receipts_workspace_status_position
    ON public.ai_receipts (workspace_id, status, position DESC);

-- ── durable decision replay snapshots ────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.intelligence_decision_replays (
    replay_id                              TEXT PRIMARY KEY,
    workspace_id                           TEXT NOT NULL CHECK (workspace_id <> ''),
    decision_fingerprint                   TEXT NOT NULL UNIQUE,
    learning_context_id                    TEXT,
    learning_source_fingerprints           JSONB NOT NULL DEFAULT '[]'::jsonb,
    ai_receipt_fingerprint                 TEXT,
    ai_provider                            TEXT,
    ai_model                               TEXT,
    ai_correlation_id                      TEXT,
    ai_request_fingerprint                 TEXT,
    ai_status                              TEXT,
    ai_interpretation_semantic_fingerprint TEXT,
    decision                               JSONB NOT NULL,
    recommendation                         JSONB NOT NULL,
    interpretation                         JSONB NOT NULL DEFAULT '{}'::jsonb,
    schema_version                         TEXT NOT NULL,
    position                               BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    inserted_at                            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT intelligence_decision_replays_decision_bound
        CHECK (pg_column_size(decision) <= 262144),
    CONSTRAINT intelligence_decision_replays_recommendation_bound
        CHECK (pg_column_size(recommendation) <= 262144),
    CONSTRAINT intelligence_decision_replays_interpretation_bound
        CHECK (pg_column_size(interpretation) <= 262144),
    CONSTRAINT intelligence_decision_replays_sources_bound
        CHECK (pg_column_size(learning_source_fingerprints) <= 65536)
);

CREATE INDEX IF NOT EXISTS idx_intelligence_decision_replays_workspace_position
    ON public.intelligence_decision_replays (workspace_id, position DESC);

-- ── recoverable AI chain manifests ───────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.intelligence_ai_chain_manifests (
    chain_id                            TEXT PRIMARY KEY,
    workspace_id                        TEXT NOT NULL CHECK (workspace_id <> ''),
    signal_node_id                      TEXT NOT NULL,
    interpretation_node_id              TEXT NOT NULL,
    decision_node_id                    TEXT NOT NULL,
    recommendation_node_id              TEXT NOT NULL,
    signal_fingerprint                  TEXT NOT NULL,
    interpretation_fingerprint          TEXT NOT NULL,
    decision_fingerprint                TEXT NOT NULL,
    recommendation_fingerprint          TEXT NOT NULL,
    ai_receipt_fingerprint              TEXT NOT NULL,
    interpretation_semantic_fingerprint TEXT NOT NULL,
    decision_replay_id                  TEXT NOT NULL,
    manifest_fingerprint                TEXT NOT NULL UNIQUE,
    schema_version                      TEXT NOT NULL,
    position                            BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    inserted_at                         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_chain_workspace_position
    ON public.intelligence_ai_chain_manifests (workspace_id, position DESC);

-- ── append-only enforcement ──────────────────────────────────────────────

CREATE OR REPLACE FUNCTION public.intelligence_brain_append_only()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'intelligence_brain_append_only:%', TG_TABLE_NAME;
END;
$$;

DO $$
DECLARE
    table_name TEXT;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'intelligence_evidence_nodes',
        'intelligence_evidence_edges',
        'ai_receipts',
        'intelligence_decision_replays',
        'intelligence_ai_chain_manifests'
    ] LOOP
        EXECUTE format(
            'DROP TRIGGER IF EXISTS trg_%1$s_no_update ON public.%1$s',
            table_name
        );
        EXECUTE format(
            'CREATE TRIGGER trg_%1$s_no_update BEFORE UPDATE ON public.%1$s '
            'FOR EACH ROW EXECUTE FUNCTION public.intelligence_brain_append_only()',
            table_name
        );
        EXECUTE format(
            'DROP TRIGGER IF EXISTS trg_%1$s_no_delete ON public.%1$s',
            table_name
        );
        EXECUTE format(
            'CREATE TRIGGER trg_%1$s_no_delete BEFORE DELETE ON public.%1$s '
            'FOR EACH ROW EXECUTE FUNCTION public.intelligence_brain_append_only()',
            table_name
        );
    END LOOP;
END;
$$;

-- ── transactional, idempotent evidence snapshot append ───────────────────

CREATE OR REPLACE FUNCTION public.intelligence_append_evidence_snapshot(
    p_nodes JSONB,
    p_edges JSONB
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    IF jsonb_typeof(COALESCE(p_nodes, '[]'::jsonb)) <> 'array'
       OR jsonb_typeof(COALESCE(p_edges, '[]'::jsonb)) <> 'array' THEN
        RAISE EXCEPTION 'evidence_snapshot_must_be_arrays';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_array_elements(COALESCE(p_nodes, '[]'::jsonb)) AS n
        WHERE COALESCE(n->>'workspace_id', '') = ''
    ) THEN
        RAISE EXCEPTION 'evidence_node_workspace_required';
    END IF;

    INSERT INTO public.intelligence_evidence_nodes (
        node_id, node_type, workspace_id, payload, provenance,
        created_at, schema_version, fingerprint
    )
    SELECT
        n->>'node_id',
        n->>'node_type',
        n->>'workspace_id',
        COALESCE(n->'payload', '{}'::jsonb),
        COALESCE(n->'provenance', '{}'::jsonb),
        n->>'created_at',
        n->>'schema_version',
        n->>'fingerprint'
    FROM jsonb_array_elements(COALESCE(p_nodes, '[]'::jsonb)) AS n
    ON CONFLICT (node_id) DO NOTHING;

    -- Every edge must bind two persisted nodes in the edge's own workspace.
    IF EXISTS (
        SELECT 1
        FROM jsonb_array_elements(COALESCE(p_edges, '[]'::jsonb)) AS e
        LEFT JOIN public.intelligence_evidence_nodes AS s
            ON s.node_id = e->>'source_node_id'
        LEFT JOIN public.intelligence_evidence_nodes AS t
            ON t.node_id = e->>'target_node_id'
        WHERE s.node_id IS NULL
           OR t.node_id IS NULL
           OR s.workspace_id <> COALESCE(e->>'workspace_id', '')
           OR t.workspace_id <> COALESCE(e->>'workspace_id', '')
    ) THEN
        RAISE EXCEPTION 'evidence_edge_workspace_mismatch';
    END IF;

    INSERT INTO public.intelligence_evidence_edges (
        edge_id, source_node_id, target_node_id, source_type, target_type,
        workspace_id, relation, created_at, schema_version
    )
    SELECT
        e->>'edge_id',
        e->>'source_node_id',
        e->>'target_node_id',
        e->>'source_type',
        e->>'target_type',
        e->>'workspace_id',
        e->>'relation',
        e->>'created_at',
        e->>'schema_version'
    FROM jsonb_array_elements(COALESCE(p_edges, '[]'::jsonb)) AS e
    ON CONFLICT (edge_id) DO NOTHING;
END;
$$;

REVOKE ALL ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) FROM PUBLIC;

-- ── private access ───────────────────────────────────────────────────────

ALTER TABLE public.intelligence_evidence_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.intelligence_evidence_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ai_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.intelligence_decision_replays ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.intelligence_ai_chain_manifests ENABLE ROW LEVEL SECURITY;

-- Supabase-specific roles are absent in plain PostgreSQL (local bootstrap and
-- CI). Apply least-privilege grants only where the roles exist.
DO $$
DECLARE
    role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL ON TABLE public.intelligence_evidence_nodes, '
                'public.intelligence_evidence_edges, '
                'public.ai_receipts, '
                'public.intelligence_decision_replays, '
                'public.intelligence_ai_chain_manifests FROM %I',
                role_name
            );
        END IF;
    END LOOP;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT SELECT, INSERT ON TABLE public.intelligence_evidence_nodes TO service_role;
        GRANT SELECT, INSERT ON TABLE public.intelligence_evidence_edges TO service_role;
        GRANT SELECT, INSERT ON TABLE public.ai_receipts TO service_role;
        GRANT SELECT, INSERT ON TABLE public.intelligence_decision_replays TO service_role;
        GRANT SELECT, INSERT ON TABLE public.intelligence_ai_chain_manifests TO service_role;
        GRANT EXECUTE ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) TO service_role;
    END IF;
END;
$$;

COMMENT ON TABLE public.intelligence_evidence_nodes IS
'Append-only Phase 5 evidence graph nodes. Workspace-scoped; fingerprints unique; UPDATE and DELETE rejected by trigger.';
COMMENT ON TABLE public.intelligence_evidence_edges IS
'Append-only Phase 5 evidence graph edges. Composite foreign keys bind both endpoints to the edge workspace.';
COMMENT ON TABLE public.ai_receipts IS
'Append-only Phase 5.7 AI receipt journal. Fingerprints retain their historical workspace-independent semantics; the composite key permits identical provider receipts in separate workspaces.';
COMMENT ON TABLE public.intelligence_decision_replays IS
'Durable Phase 5.6 decision snapshots with deterministic replay verification. Append-only.';
COMMENT ON TABLE public.intelligence_ai_chain_manifests IS
'Recoverable Phase 5.9 AI chain manifests binding receipt, interpretation, decision and recommendation identity. Append-only.';
COMMENT ON FUNCTION public.intelligence_append_evidence_snapshot(JSONB, JSONB) IS
'Transactional, idempotent evidence snapshot append. Validates every edge binds two persisted nodes in the edge workspace.';
