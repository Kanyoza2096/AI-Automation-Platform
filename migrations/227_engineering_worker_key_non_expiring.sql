-- V71.37 — make the already-registered Engineering Worker key non-expiring.
-- The key remains revocable/rotatable; workload sessions remain short-lived.
-- This targets only the verified Engineering Worker identity in its workspace.
SELECT
    set_config('app.actor_id', 'kdo-engineering-worker-key-lifecycle-migration', true),
    set_config(
        'app.key_lifetime_extension_reason',
        'Engineering Worker signing key is stable until explicit owner-authorized revocation or rotation; sessions remain bounded and independently renewed',
        true
    );

WITH promoted AS (
    UPDATE public.agent_workload_key_bindings
       SET expires_at = NULL
     WHERE workspace_id = 'ws-e6eb6528d5b9'
       AND agent_id = 'kdo-engineering-worker-91b6620baef460d54d3d'
       AND status = 'active'
       AND revoked_at IS NULL
       AND expires_at IS NOT NULL
     RETURNING workspace_id, agent_id, key_id, key_thumbprint, expires_at
)
INSERT INTO public.agent_workload_identity_audit
    (workspace_id, agent_id, actor_id, event_type, reason, details)
SELECT
    workspace_id,
    agent_id,
    'kdo-engineering-worker-key-lifecycle-migration',
    'engineering_worker_key_made_non_expiring',
    'Engineering Worker signing key is stable until explicit owner-authorized revocation or rotation; sessions remain bounded and independently renewed',
    jsonb_build_object(
        'key_id', key_id,
        'key_thumbprint', key_thumbprint,
        'previous_expires_at', expires_at,
        'expires_at', NULL,
        'authority_added', false,
        'session_lifetime_unchanged', true
    )
FROM promoted;
