-- V71.20 — persistent Director workload key bindings and sessions.
-- Extends the existing V71 Agent Registry; no parallel identity or permission registry.
-- No LOGIN, password, signing secret, HTTP route, or production credential is created here.
-- The same restricted KDO_AGENT_REGISTRY_DATABASE_URL writer role is used.
-- Workspace GUC RLS remains defense-in-depth, not independent tenant authentication.

CREATE TABLE IF NOT EXISTS public.agent_workload_key_bindings (
    workspace_id text NOT NULL,
    agent_id text NOT NULL,
    key_id text NOT NULL,
    key_thumbprint text NOT NULL,
    public_jwk jsonb NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    valid_from timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    created_by text NOT NULL,
    creation_reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    PRIMARY KEY (workspace_id, agent_id, key_thumbprint),
    UNIQUE (workspace_id, key_id),
    FOREIGN KEY (workspace_id, agent_id)
        REFERENCES public.agent_identities (workspace_id, agent_id) ON DELETE RESTRICT,
    CHECK (length(workspace_id) > 0 AND length(agent_id) > 0),
    CHECK (length(key_id) > 0 AND length(key_thumbprint) > 0),
    CHECK (length(created_by) > 0 AND length(creation_reason) > 0),
    CHECK (expires_at > valid_from),
    CHECK ((status = 'active' AND revoked_at IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS public.agent_workload_sessions (
    workspace_id text NOT NULL,
    agent_id text NOT NULL,
    session_id text NOT NULL,
    key_thumbprint text NOT NULL,
    environment text NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'closed')),
    valid_from timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    created_by text NOT NULL,
    creation_reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    PRIMARY KEY (workspace_id, session_id),
    UNIQUE (workspace_id, agent_id, session_id),
    FOREIGN KEY (workspace_id, agent_id, key_thumbprint)
        REFERENCES public.agent_workload_key_bindings
            (workspace_id, agent_id, key_thumbprint) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, agent_id)
        REFERENCES public.agent_identities (workspace_id, agent_id) ON DELETE RESTRICT,
    CHECK (length(workspace_id) > 0 AND length(agent_id) > 0),
    CHECK (length(session_id) > 0 AND length(key_thumbprint) > 0),
    CHECK (length(environment) > 0),
    CHECK (length(created_by) > 0 AND length(creation_reason) > 0),
    CHECK (expires_at > valid_from),
    CHECK ((status = 'active' AND revoked_at IS NULL)
        OR (status <> 'active' AND revoked_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_agent_workload_keys_active
    ON public.agent_workload_key_bindings
       (workspace_id, agent_id, key_thumbprint, expires_at)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_agent_workload_sessions_active
    ON public.agent_workload_sessions
       (workspace_id, agent_id, key_thumbprint, environment, expires_at)
    WHERE status = 'active';

REVOKE ALL ON TABLE public.agent_workload_key_bindings FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.agent_workload_sessions FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.agent_workload_key_bindings FROM kdo_agent_registry_writer;
REVOKE ALL ON TABLE public.agent_workload_sessions FROM kdo_agent_registry_writer;
GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_workload_key_bindings TO kdo_agent_registry_writer;
GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_workload_sessions TO kdo_agent_registry_writer;

ALTER TABLE public.agent_workload_key_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_workload_key_bindings FORCE ROW LEVEL SECURITY;
ALTER TABLE public.agent_workload_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_workload_sessions FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS kdo_registry_writer_workspace_workload_keys ON public.agent_workload_key_bindings;
CREATE POLICY kdo_registry_writer_workspace_workload_keys
    ON public.agent_workload_key_bindings FOR ALL TO kdo_agent_registry_writer
    USING (workspace_id = current_setting('app.workspace_id', true))
    WITH CHECK (workspace_id = current_setting('app.workspace_id', true));
DROP POLICY IF EXISTS kdo_registry_writer_workspace_workload_sessions ON public.agent_workload_sessions;
CREATE POLICY kdo_registry_writer_workspace_workload_sessions
    ON public.agent_workload_sessions FOR ALL TO kdo_agent_registry_writer
    USING (workspace_id = current_setting('app.workspace_id', true))
    WITH CHECK (workspace_id = current_setting('app.workspace_id', true));

COMMENT ON TABLE public.agent_workload_key_bindings IS
    'V71.20 registered Ed25519 public-key bindings; private keys are never stored here.';
COMMENT ON TABLE public.agent_workload_sessions IS
    'V71.20 revocable agent workload sessions bound to one registered public key and environment.';
