-- V71.38 — audit the separately provisioned Director publish-handoff capability.
-- This does not grant the capability; it only permits the trusted registry grant event.
BEGIN;

ALTER TABLE public.agent_workload_identity_audit
    DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check;

ALTER TABLE public.agent_workload_identity_audit
    ADD CONSTRAINT agent_workload_identity_audit_event_type_check
    CHECK (event_type IN (
        'director_identity_provisioned',
        'director_workload_key_made_non_expiring',
        'director_workload_session_expired_on_renewal',
        'director_workload_session_renewed',
        'director_swarm_authority_granted',
        'director_publish_handoff_authority_granted',
        'engineering_worker_identity_proposed',
        'engineering_worker_identity_activated',
        'engineering_worker_key_made_non_expiring',
        'engineering_worker_workload_session_expired',
        'engineering_worker_workload_session_renewed'
    ));

COMMIT;
