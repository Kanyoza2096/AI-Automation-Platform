-- Private Supabase Storage bucket for durable KDO engineering workspace artifacts.
-- Access is server-side only through the KDO service-role client. No anon/authenticated
-- Storage policies are created here; tenant/workspace/task access is enforced by the
-- trusted backend metadata repository before any object is read.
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
