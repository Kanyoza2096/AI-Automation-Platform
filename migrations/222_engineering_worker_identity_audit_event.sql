-- V71.32 — permit a distinct append-only audit event for proposed Engineering Worker identities.
-- Preserve the existing Director provisioning event; no table or privilege expansion.
ALTER TABLE public.agent_workload_identity_audit
    DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check;

ALTER TABLE public.agent_workload_identity_audit
    ADD CONSTRAINT agent_workload_identity_audit_event_type_check
    CHECK (event_type IN (
        'director_identity_provisioned',
        'engineering_worker_identity_proposed'
    ));
