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
    revoked_by text,
    revocation_reason text,
    PRIMARY KEY (workspace_id, agent_id, key_thumbprint),
    UNIQUE (workspace_id, key_id),
    UNIQUE (workspace_id, key_thumbprint),
    FOREIGN KEY (workspace_id, agent_id)
        REFERENCES public.agent_identities (workspace_id, agent_id) ON DELETE RESTRICT,
    CHECK (length(workspace_id) > 0 AND length(agent_id) > 0),
    CHECK (length(key_id) > 0 AND length(key_thumbprint) > 0),
    CHECK (length(created_by) > 0 AND length(creation_reason) > 0),
    CHECK (expires_at > valid_from),
    CHECK ((status = 'active' AND revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL AND length(revoked_by) > 0 AND length(revocation_reason) > 0))
);

CREATE TABLE IF NOT EXISTS public.agent_workload_sessions (
    workspace_id text NOT NULL,
    agent_id text NOT NULL,
    session_id text NOT NULL,
    key_thumbprint text NOT NULL,
    environment text NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    valid_from timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    created_by text NOT NULL,
    creation_reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    revoked_by text,
    revocation_reason text,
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
    CHECK ((status = 'active' AND revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL)
        OR (status = 'revoked' AND revoked_at IS NOT NULL AND length(revoked_by) > 0 AND length(revocation_reason) > 0))
);

CREATE INDEX IF NOT EXISTS idx_agent_workload_keys_active
    ON public.agent_workload_key_bindings
       (workspace_id, agent_id, key_thumbprint, expires_at)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_agent_workload_sessions_active
    ON public.agent_workload_sessions
       (workspace_id, agent_id, key_thumbprint, environment, expires_at)
    WHERE status = 'active';
-- One active session per agent/key binding; the resolver still rejects
-- ambiguous state defensively if legacy/manual data violates this invariant.
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_workload_one_active_session
    ON public.agent_workload_sessions (workspace_id, agent_id, key_thumbprint)
    WHERE status = 'active';

REVOKE ALL ON TABLE public.agent_workload_key_bindings FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.agent_workload_sessions FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.agent_workload_key_bindings FROM kdo_agent_registry_writer;
REVOKE ALL ON TABLE public.agent_workload_sessions FROM kdo_agent_registry_writer;
GRANT SELECT, INSERT ON TABLE public.agent_workload_key_bindings TO kdo_agent_registry_writer;
GRANT SELECT, INSERT ON TABLE public.agent_workload_sessions TO kdo_agent_registry_writer;
-- The runtime may revoke, but cannot rewrite key/session bindings or reactivate records.
GRANT UPDATE (revoked_at) ON TABLE public.agent_workload_key_bindings TO kdo_agent_registry_writer;
GRANT UPDATE (revoked_at) ON TABLE public.agent_workload_sessions TO kdo_agent_registry_writer;

CREATE OR REPLACE FUNCTION public.kdo_v71_20_revoke_workload_binding()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    IF OLD.status <> 'active'
       OR NEW.revoked_at IS NULL
       OR nullif(current_setting('app.actor_id', true), '') IS NULL
       OR nullif(current_setting('app.revocation_reason', true), '') IS NULL
       OR (to_jsonb(NEW) - 'status' - 'revoked_at')
          IS DISTINCT FROM (to_jsonb(OLD) - 'status' - 'revoked_at') THEN
        RAISE EXCEPTION 'workload key/session records are immutable except one-way revocation';
    END IF;
    NEW.revoked_at := now();
    NEW.revoked_by := current_setting('app.actor_id', true);
    NEW.revocation_reason := current_setting('app.revocation_reason', true);
    NEW.status := 'revoked';
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS kdo_v71_20_key_binding_revoke
    ON public.agent_workload_key_bindings;
CREATE TRIGGER kdo_v71_20_key_binding_revoke
    BEFORE UPDATE ON public.agent_workload_key_bindings
    FOR EACH ROW EXECUTE FUNCTION public.kdo_v71_20_revoke_workload_binding();

DROP TRIGGER IF EXISTS kdo_v71_20_session_revoke
    ON public.agent_workload_sessions;
CREATE TRIGGER kdo_v71_20_session_revoke
    BEFORE UPDATE ON public.agent_workload_sessions
    FOR EACH ROW EXECUTE FUNCTION public.kdo_v71_20_revoke_workload_binding();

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
