-- Enforce the attempt receipt state machine even for service-role table writes.
CREATE OR REPLACE FUNCTION public.guard_director_collaboration_attempt_receipt_transition()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public, pg_temp
AS $function$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_delete_forbidden';
    END IF;

    IF NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
       OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.run_id IS DISTINCT FROM OLD.run_id
       OR NEW.stage_key IS DISTINCT FROM OLD.stage_key
       OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
       OR NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'director_collaboration_attempt_identity_immutable';
    END IF;

    IF OLD.state <> 'dispatching' THEN
        RAISE EXCEPTION 'director_collaboration_attempt_terminal_immutable';
    END IF;

    IF NEW.state NOT IN ('result_persisted', 'outcome_unknown') THEN
        RAISE EXCEPTION 'director_collaboration_attempt_transition_invalid';
    END IF;

    IF NEW.state = 'result_persisted'
       AND (
           NEW.result_payload IS NULL
           OR jsonb_typeof(NEW.result_payload) IS DISTINCT FROM 'object'
           OR NEW.result_payload->>'ok' IS DISTINCT FROM 'true'
           OR NEW.result_fingerprint IS NULL
           OR NEW.result_persisted_at IS NULL
       ) THEN
        RAISE EXCEPTION 'director_collaboration_attempt_result_invalid';
    END IF;

    IF NEW.state = 'outcome_unknown'
       AND (
           NEW.result_payload IS NOT NULL
           OR NEW.result_fingerprint IS NOT NULL
           OR NEW.result_persisted_at IS NOT NULL
       ) THEN
        RAISE EXCEPTION 'director_collaboration_attempt_unknown_result_forbidden';
    END IF;

    RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.guard_director_collaboration_attempt_receipt_transition() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS trg_guard_director_collaboration_attempt_receipt_transition
    ON public.director_collaboration_attempt_receipts;

CREATE TRIGGER trg_guard_director_collaboration_attempt_receipt_transition
BEFORE UPDATE OR DELETE ON public.director_collaboration_attempt_receipts
FOR EACH ROW
EXECUTE FUNCTION public.guard_director_collaboration_attempt_receipt_transition();

COMMENT ON FUNCTION public.guard_director_collaboration_attempt_receipt_transition() IS
    'Makes attempt identity immutable and permits only dispatching-to-result_persisted or dispatching-to-outcome_unknown transitions.';
