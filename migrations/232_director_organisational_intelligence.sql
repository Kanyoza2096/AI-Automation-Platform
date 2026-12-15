-- Durable, evidence-bound organisational memory and measurable goal outcomes.
-- These records are backend-only and workspace/tenant scoped. A row is admitted
-- only after the Director verifies its evidence against WP-04's trusted registry.

CREATE TABLE IF NOT EXISTS public.director_organisational_memory (
    record_id       TEXT NOT NULL,
    tenant_id       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    mission_id      TEXT NOT NULL,
    task_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    evidence_refs   JSONB NOT NULL,
    verified        BOOLEAN NOT NULL DEFAULT FALSE,
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, record_id),
    CONSTRAINT director_organisational_memory_scope_check
        CHECK (
            length(btrim(tenant_id)) > 0
            AND length(btrim(workspace_id)) > 0
            AND length(btrim(mission_id)) > 0
            AND length(btrim(task_id)) > 0
            AND length(btrim(record_id)) > 0
        ),
    CONSTRAINT director_organisational_memory_kind_check
        CHECK (kind IN ('context', 'goal', 'knowledge', 'outcome')),
    CONSTRAINT director_organisational_memory_hash_check
        CHECK (content_hash ~ '^sha256:[0-9a-f]{64}$'),
    CONSTRAINT director_organisational_memory_evidence_check
        CHECK (jsonb_typeof(evidence_refs) = 'array'),
    CONSTRAINT director_organisational_memory_verified_check
        CHECK (verified IS TRUE),
    CONSTRAINT director_organisational_memory_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_director_organisational_memory_scope_created
    ON public.director_organisational_memory
       (tenant_id, workspace_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_director_organisational_memory_kind_scope
    ON public.director_organisational_memory
       (tenant_id, workspace_id, kind, created_at DESC);


CREATE TABLE IF NOT EXISTS public.director_organisational_goals (
    goal_id          TEXT NOT NULL,
    tenant_id        TEXT NOT NULL,
    workspace_id     TEXT NOT NULL,
    mission_id       TEXT NOT NULL,
    task_id          TEXT NOT NULL,
    metric           TEXT NOT NULL,
    evidence_refs    JSONB NOT NULL,
    verified         BOOLEAN NOT NULL DEFAULT FALSE,
    payload          JSONB NOT NULL,
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, goal_id),
    CONSTRAINT director_organisational_goals_scope_check
        CHECK (
            length(btrim(tenant_id)) > 0
            AND length(btrim(workspace_id)) > 0
            AND length(btrim(mission_id)) > 0
            AND length(btrim(task_id)) > 0
            AND length(btrim(goal_id)) > 0
        ),
    CONSTRAINT director_organisational_goals_metric_check
        CHECK (length(btrim(metric)) > 0),
    CONSTRAINT director_organisational_goals_evidence_check
        CHECK (jsonb_typeof(evidence_refs) = 'array'),
    CONSTRAINT director_organisational_goals_verified_check
        CHECK (verified IS TRUE),
    CONSTRAINT director_organisational_goals_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_director_organisational_goals_scope_recorded
    ON public.director_organisational_goals
       (tenant_id, workspace_id, recorded_at DESC);

-- No browser role can read or mutate organisational intelligence. The
-- trusted backend applies tenant/workspace predicates on every operation.
ALTER TABLE public.director_organisational_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_organisational_goals ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_organisational_memory
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_organisational_goals
    FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.director_organisational_memory TO service_role;
GRANT ALL ON TABLE public.director_organisational_goals TO service_role;

-- Domain onboarding profiles are durable workspace proposals. Confirmation is
-- an accountable human attestation; shadow certification remains evidence-
-- gated and never grants execution authority.
CREATE TABLE IF NOT EXISTS public.director_domain_profiles (
    workspace_id    TEXT NOT NULL,
    domain_key      TEXT NOT NULL,
    profile         JSONB NOT NULL,
    revision        INTEGER NOT NULL DEFAULT 1,
    updated_by      TEXT NOT NULL DEFAULT '',
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, domain_key),
    CONSTRAINT director_domain_profiles_scope_check
        CHECK (
            length(btrim(workspace_id)) > 0
            AND length(btrim(domain_key)) > 0
        ),
    CONSTRAINT director_domain_profiles_revision_check
        CHECK (revision >= 1),
    CONSTRAINT director_domain_profiles_payload_check
        CHECK (jsonb_typeof(profile) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_director_domain_profiles_workspace_updated
    ON public.director_domain_profiles (workspace_id, updated_at DESC);

ALTER TABLE public.director_domain_profiles ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_domain_profiles
    FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_domain_profiles TO service_role;

-- Append-only certification receipt for cross-domain missions. A mission has
-- one idempotent certification decision; changed evidence requires a new
-- mission/revision rather than overwriting a prior audit result.
CREATE TABLE IF NOT EXISTS public.director_cross_domain_certifications (
    certification_id    TEXT NOT NULL,
    workspace_id        TEXT NOT NULL,
    mission_id           TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    certified            BOOLEAN NOT NULL,
    payload              JSONB NOT NULL,
    created_by           TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, mission_id),
    CONSTRAINT director_cross_domain_certification_scope_check
        CHECK (
            length(btrim(certification_id)) > 0
            AND length(btrim(workspace_id)) > 0
            AND length(btrim(mission_id)) > 0
            AND length(btrim(created_by)) > 0
        ),
    CONSTRAINT director_cross_domain_certification_fingerprint_check
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT director_cross_domain_certification_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_director_cross_domain_certifications_scope_created
    ON public.director_cross_domain_certifications
       (workspace_id, created_at DESC);

ALTER TABLE public.director_cross_domain_certifications ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_cross_domain_certifications
    FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_cross_domain_certifications TO service_role;

