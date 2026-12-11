-- V71.33 — record the explicit, human-authorized Engineering Worker activation.
-- Activation is one atomic registry transaction; no other capability is admitted.
ALTER TABLE public.agent_workload_identity_audit
    DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check;

ALTER TABLE public.agent_workload_identity_audit
    ADD CONSTRAINT agent_workload_identity_audit_event_type_check
    CHECK (event_type IN (
        'director_identity_provisioned',
        'engineering_worker_identity_proposed',
        'engineering_worker_identity_activated'
    ));
