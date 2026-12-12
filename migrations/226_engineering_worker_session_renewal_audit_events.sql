-- V71.36 — permit the bounded, proof-of-possession Engineering Worker session renewal audit events.
-- Preserve every existing event type; session renewal does not change identity,
-- key lifetime, or grants.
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
        'engineering_worker_identity_proposed',
        'engineering_worker_identity_activated',
        'engineering_worker_key_made_non_expiring',
        'engineering_worker_workload_session_expired',
        'engineering_worker_workload_session_renewed'
    ));
