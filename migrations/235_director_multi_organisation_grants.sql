-- Durable workspace registration and expiring cross-tenant grant records.
-- These rows are policy evidence only. A grant cannot bypass the canonical
-- IdentityAccessHardening session verifier or TenantWorkspaceIsolation binding.

CREATE TABLE IF NOT EXISTS public.director_tenant_workspaces (
    tenant_id       TEXT NOT NULL,
    workspace_id    TEXT NOT NULL,
    policy_version  TEXT NOT NULL,
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    registered_by   TEXT NOT NULL,
    registered_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, workspace_id),
    UNIQUE (workspace_id),
    CONSTRAINT director_tenant_workspace_values_check
        CHECK (
            length(btrim(tenant_id)) > 0
            AND length(btrim(workspace_id)) > 0
            AND length(btrim(policy_version)) > 0
            AND length(btrim(registered_by)) > 0
        )
);

CREATE TABLE IF NOT EXISTS public.director_cross_tenant_grants (
    grant_id             TEXT PRIMARY KEY,
    source_tenant_id     TEXT NOT NULL,
    source_workspace_id  TEXT NOT NULL,
    target_tenant_id     TEXT NOT NULL,
    target_workspace_id  TEXT NOT NULL,
    resource_type        TEXT NOT NULL,
    resource_id          TEXT NOT NULL,
    granted_by           TEXT NOT NULL,
    reason               TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at           TIMESTAMPTZ NOT NULL,
    revoked_at           TIMESTAMPTZ,
    revoked_by           TEXT,
    revocation_reason    TEXT,
    CONSTRAINT director_cross_tenant_grants_scope_check
        CHECK (
            length(btrim(source_tenant_id)) > 0
            AND length(btrim(source_workspace_id)) > 0
            AND length(btrim(target_tenant_id)) > 0
            AND length(btrim(target_workspace_id)) > 0
            AND length(btrim(resource_type)) > 0
            AND length(btrim(resource_id)) > 0
            AND length(btrim(granted_by)) > 0
            AND length(btrim(reason)) > 0
            AND (source_tenant_id <> target_tenant_id
                 OR source_workspace_id <> target_workspace_id)
            AND expires_at > created_at
        ),
    CONSTRAINT director_cross_tenant_grants_revocation_check
        CHECK (
            (revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL)
            OR
            (revoked_at IS NOT NULL AND length(btrim(revoked_by)) > 0
             AND length(btrim(revocation_reason)) > 0)
        )
);

CREATE INDEX IF NOT EXISTS idx_director_cross_tenant_grants_source
    ON public.director_cross_tenant_grants
       (source_tenant_id, source_workspace_id, expires_at DESC);
CREATE INDEX IF NOT EXISTS idx_director_cross_tenant_grants_target
    ON public.director_cross_tenant_grants
       (target_tenant_id, target_workspace_id, resource_type, resource_id);

CREATE TABLE IF NOT EXISTS public.director_cross_tenant_audit (
    audit_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_type     TEXT NOT NULL,
    grant_id       TEXT,
    source_tenant_id TEXT,
    source_workspace_id TEXT,
    target_tenant_id TEXT,
    target_workspace_id TEXT,
    actor_id       TEXT NOT NULL,
    reason         TEXT NOT NULL,
    payload        JSONB NOT NULL DEFAULT '{}'::jsonb,
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_cross_tenant_audit_values_check
        CHECK (
            length(btrim(event_type)) > 0
            AND length(btrim(actor_id)) > 0
            AND length(btrim(reason)) > 0
            AND jsonb_typeof(payload) = 'object'
        )
);

CREATE INDEX IF NOT EXISTS idx_director_cross_tenant_audit_grant_time
    ON public.director_cross_tenant_audit (grant_id, recorded_at DESC);

ALTER TABLE public.director_tenant_workspaces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_cross_tenant_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_cross_tenant_audit ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_tenant_workspaces
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_cross_tenant_grants
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_cross_tenant_audit
    FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.director_tenant_workspaces TO service_role;
GRANT ALL ON TABLE public.director_cross_tenant_grants TO service_role;
GRANT ALL ON TABLE public.director_cross_tenant_audit TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.director_cross_tenant_audit_audit_id_seq TO service_role;
