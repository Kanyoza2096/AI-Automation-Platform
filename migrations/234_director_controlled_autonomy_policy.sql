-- Workspace-scoped autonomy ceilings consumed by the existing Action Kernel.
-- This is a policy preflight only; the Action Kernel DecisionGate remains the
-- sole approval/authorization and side-effect boundary.

CREATE TABLE IF NOT EXISTS public.director_controlled_autonomy_policies (
    workspace_id   TEXT PRIMARY KEY,
    policy         JSONB NOT NULL,
    allowed_actions JSONB NOT NULL,
    revision       INTEGER NOT NULL DEFAULT 1,
    updated_by     TEXT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_controlled_autonomy_scope_check
        CHECK (length(btrim(workspace_id)) > 0 AND length(btrim(updated_by)) > 0),
    CONSTRAINT director_controlled_autonomy_revision_check
        CHECK (revision >= 1),
    CONSTRAINT director_controlled_autonomy_policy_check
        CHECK (jsonb_typeof(policy) = 'object'),
    CONSTRAINT director_controlled_autonomy_actions_check
        CHECK (jsonb_typeof(allowed_actions) = 'array')
);

ALTER TABLE public.director_controlled_autonomy_policies ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_controlled_autonomy_policies
    FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_controlled_autonomy_policies TO service_role;
