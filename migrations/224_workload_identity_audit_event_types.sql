-- V71.34 — preserve all Director and Engineering Worker workload audit events.
-- Migration 223 added the Engineering Worker activation event; this migration
-- restores the Director session/key lifecycle events already emitted by the
-- workload repository so existing Director renewal remains valid.
ALTER TABLE public.agent_workload_identity_audit
    DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check;

ALTER TABLE public.agent_workload_identity_audit
    ADD CONSTRAINT agent_workload_identity_audit_event_type_check
    CHECK (event_type IN (
        'director_identity_provisioned',
        'director_workload_key_made_non_expiring',
        'director_workload_session_expired_on_renewal',
        'director_workload_session_renewed',
        'engineering_worker_identity_proposed',
        'engineering_worker_identity_activated'
    ));
