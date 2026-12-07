-- Private Supabase Storage plus scoped, immutable KDO engineering artifact manifests.
-- This migration is self-contained because the legacy 139 artifact migration was
-- not present in the current production migration ledger.
CREATE TABLE IF NOT EXISTS public.kdo_engineering_artifacts (
    artifact_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'repository_snapshot', 'patch', 'test_log', 'build_log', 'review_report'
    )),
    filename TEXT NOT NULL,
    relative_path TEXT,
    base_revision TEXT,
    sha256 CHAR(64) NOT NULL CHECK (sha256 ~ '^[0-9a-fA-F]{64}$'),
    size_bytes BIGINT NOT NULL CHECK (size_bytes BETWEEN 0 AND 15000000),
    storage_ref TEXT NOT NULL UNIQUE,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_kdo_engineering_artifacts_scope_task
    ON public.kdo_engineering_artifacts (tenant_id, workspace_id, task_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kdo_engineering_artifacts_digest
    ON public.kdo_engineering_artifacts (tenant_id, workspace_id, sha256);

-- The trusted backend uses its service-role database connection. No browser
-- role receives access, and no broad Storage object policy is created.
ALTER TABLE public.kdo_engineering_artifacts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.kdo_engineering_artifacts FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE public.kdo_engineering_artifacts TO service_role;

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
    'kdo-engineering-artifacts',
    'kdo-engineering-artifacts',
    false,
    15000000,
    ARRAY['application/gzip', 'application/octet-stream', 'text/x-diff', 'text/plain', 'application/json']
)
ON CONFLICT (id) DO UPDATE
SET name = EXCLUDED.name,
    public = false,
    file_size_limit = EXCLUDED.file_size_limit,
    allowed_mime_types = EXCLUDED.allowed_mime_types;

COMMENT ON TABLE public.kdo_engineering_artifacts IS
'Tenant/workspace/task-scoped immutable engineering artifact manifests. Blob bytes are held in the private kdo-engineering-artifacts Supabase Storage bucket; storage_ref is never a public URL.';
