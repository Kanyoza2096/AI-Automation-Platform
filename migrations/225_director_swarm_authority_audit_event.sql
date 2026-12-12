-- V71.35 — permit the audited, bounded Director Swarm authority upgrade.
-- Preserve every existing workload identity audit event while adding the
-- one-way Director Swarm grant event. The registry transaction still commits
-- the identity update, permission grant, and audit record atomically.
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
        'engineering_worker_identity_activated'
    ));
