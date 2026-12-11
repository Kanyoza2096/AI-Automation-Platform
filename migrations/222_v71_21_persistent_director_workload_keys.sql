-- V71.21 — persistent Director workload public-key bindings.
-- A browser-held public key remains valid until explicitly revoked.
-- Workload sessions and issued access tokens remain short-lived and bounded.

ALTER TABLE public.agent_workload_key_bindings
    ALTER COLUMN expires_at DROP NOT NULL;

CREATE OR REPLACE FUNCTION public.kdo_v71_20_revoke_workload_binding()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    -- The only non-revocation mutation permitted is a one-way promotion of an
    -- active key from a finite expiry to NULL (non-expiring). The repository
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

    -- Existing one-way revocation semantics remain unchanged for both keys
    -- and sessions. Every other update is rejected.
    IF OLD.status <> 'active'
       OR NEW.revoked_at IS NULL
       OR nullif(current_setting('app.actor_id', true), '') IS NULL
       OR nullif(current_setting('app.revocation_reason', true), '') IS NULL
       OR (to_jsonb(NEW) - 'status' - 'revoked_at')
          IS DISTINCT FROM (to_jsonb(OLD) - 'status' - 'revoked_at') THEN
        RAISE EXCEPTION 'workload key/session records are immutable except one-way revocation or key lifetime promotion';
    END IF;
    NEW.revoked_at := now();
    NEW.revoked_by := current_setting('app.actor_id', true);
    NEW.revocation_reason := current_setting('app.revocation_reason', true);
    NEW.status := 'revoked';
    RETURN NEW;
END;
$function$;

-- The trigger permits only finite -> NULL with both transaction-local
-- attribution values present. All other key columns remain immutable.
GRANT UPDATE (expires_at) ON TABLE public.agent_workload_key_bindings
    TO kdo_agent_registry_writer;

COMMENT ON COLUMN public.agent_workload_key_bindings.expires_at IS
    'NULL means the registered public key remains active until explicitly revoked; workload sessions still expire independently.';
