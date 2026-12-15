-- V71.38 — allow the bounded, audited extension of an active Director
-- workload session expiry without rotating its session id.
--
-- Workload tokens carry the registry session id (sid) and the Director
-- authorization middleware rejects a token whose sid no longer matches the
-- active registry session. Extending expires_at in place keeps issued tokens,
-- DPoP nonce bindings, and concurrent readers on the same session id while
-- still bounding the session lifetime. All other session columns remain
-- immutable; revocation keeps its existing one-way semantics.

GRANT UPDATE (expires_at) ON TABLE public.agent_workload_sessions
    TO kdo_agent_registry_writer;

CREATE OR REPLACE FUNCTION public.kdo_v71_20_revoke_workload_binding()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    -- The only non-revocation key mutation permitted is a one-way promotion of
    -- an active key from a finite expiry to NULL (non-expiring). The repository
    -- writes the matching audit row in the same transaction.
    IF TG_TABLE_NAME = 'agent_workload_key_bindings'
       AND OLD.status = 'active'
       AND OLD.revoked_at IS NULL
       AND OLD.expires_at IS NOT NULL
       AND NEW.expires_at IS NULL
       AND NEW.status = OLD.status
       AND NEW.revoked_at IS NULL
       AND nullif(current_setting('app.actor_id', true), '') IS NOT NULL
       AND nullif(current_setting('app.key_lifetime_extension_reason', true), '') IS NOT NULL
       AND (to_jsonb(NEW) - 'expires_at')
           IS NOT DISTINCT FROM (to_jsonb(OLD) - 'expires_at') THEN
        RETURN NEW;
    END IF;

    -- An active session may be extended in place only forward and only within
    -- the registry's 12-hour maximum session TTL. The session id, environment,
    -- key binding, identity, and validity start stay immutable.
    IF TG_TABLE_NAME = 'agent_workload_sessions'
       AND OLD.status = 'active'
       AND OLD.revoked_at IS NULL
       AND NEW.status = 'active'
       AND NEW.revoked_at IS NULL
       AND NEW.expires_at > OLD.expires_at
       AND NEW.expires_at > now()
       AND NEW.expires_at <= now() + interval '12 hours 5 minutes'
       AND nullif(current_setting('app.actor_id', true), '') IS NOT NULL
       AND nullif(current_setting('app.session_renewal_reason', true), '') IS NOT NULL
       AND (to_jsonb(NEW) - 'expires_at')
           IS NOT DISTINCT FROM (to_jsonb(OLD) - 'expires_at') THEN
        RETURN NEW;
    END IF;

    -- Existing one-way revocation semantics remain unchanged for both keys
    -- and sessions. Every other update is rejected.
    IF OLD.status <> 'active'
       OR NEW.revoked_at IS NULL
       OR nullif(current_setting('app.actor_id', true), '') IS NULL
       OR nullif(current_setting('app.revocation_reason', true), '') IS NULL
       OR (to_jsonb(NEW) - 'status' - 'revoked_at')
          IS DISTINCT FROM (to_jsonb(OLD) - 'status' - 'revoked_at') THEN
        RAISE EXCEPTION 'workload key/session records are immutable except one-way revocation, key lifetime promotion, or bounded session expiry extension';
    END IF;
    NEW.revoked_at := now();
    NEW.revoked_by := current_setting('app.actor_id', true);
    NEW.revocation_reason := current_setting('app.revocation_reason', true);
    NEW.status := 'revoked';
    RETURN NEW;
END;
$function$;

COMMENT ON COLUMN public.agent_workload_sessions.expires_at IS
    'Active sessions may be extended forward in place up to the bounded maximum session TTL; session id and all other bindings remain immutable.';
