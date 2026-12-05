BEGIN;

CREATE TABLE IF NOT EXISTS public.director_admission_approvals (
    approval_id UUID PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN (
        'mission_admission', 'strategic_plan_approval', 'sensitive_action'
    )),
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    subject_id TEXT NOT NULL CHECK (length(btrim(subject_id)) BETWEEN 1 AND 128),
    requested_by TEXT NOT NULL CHECK (length(btrim(requested_by)) BETWEEN 1 AND 128),
    approved_by TEXT NOT NULL CHECK (length(btrim(approved_by)) BETWEEN 1 AND 128),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
    issued_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    revoked_by TEXT,
    revocation_reason TEXT,
    CONSTRAINT director_admission_distinct_actors
        CHECK (requested_by <> approved_by),
    CONSTRAINT director_admission_ttl_bounds
        CHECK (
            expires_at > issued_at
            AND expires_at <= issued_at + INTERVAL '7 days'
            AND expires_at >= issued_at + INTERVAL '60 seconds'
        )
);

CREATE INDEX IF NOT EXISTS director_admission_active_lookup
    ON public.director_admission_approvals
       (workspace_id, scope, subject_id, expires_at DESC)
    WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS public.director_admission_audit (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS director_admission_audit_workspace_order
    ON public.director_admission_audit (workspace_id, id DESC);

ALTER TABLE public.director_admission_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_admission_audit ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_admission_approvals
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_admission_audit
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.director_admission_approvals TO service_role;
GRANT SELECT, INSERT, DELETE ON TABLE public.director_admission_audit TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.director_admission_audit_id_seq TO service_role;

CREATE OR REPLACE FUNCTION public.grant_director_admission_approval(
    p_approval_id UUID,
    p_scope TEXT,
    p_workspace_id TEXT,
    p_subject_id TEXT,
    p_requested_by TEXT,
    p_approved_by TEXT,
    p_reason TEXT,
    p_issued_at TIMESTAMPTZ,
    p_expires_at TIMESTAMPTZ
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    approval_row public.director_admission_approvals%ROWTYPE;
BEGIN
    IF p_approval_id IS NULL
       OR p_scope NOT IN ('mission_admission', 'strategic_plan_approval', 'sensitive_action')
       OR p_workspace_id IS NULL OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_subject_id IS NULL OR length(btrim(p_subject_id)) NOT BETWEEN 1 AND 128
       OR p_requested_by IS NULL OR length(btrim(p_requested_by)) NOT BETWEEN 1 AND 128
       OR p_approved_by IS NULL OR length(btrim(p_approved_by)) NOT BETWEEN 1 AND 128
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 500
       OR p_requested_by = p_approved_by
       OR p_issued_at IS NULL OR p_expires_at IS NULL
       OR p_expires_at < p_issued_at + INTERVAL '60 seconds'
       OR p_expires_at > p_issued_at + INTERVAL '7 days' THEN
        RAISE EXCEPTION 'admission_approval_input_invalid';
    END IF;

    INSERT INTO public.director_admission_approvals (
        approval_id, scope, workspace_id, subject_id, requested_by,
        approved_by, reason, issued_at, expires_at
    ) VALUES (
        p_approval_id, p_scope, p_workspace_id, p_subject_id, p_requested_by,
        p_approved_by, p_reason, p_issued_at, p_expires_at
    )
    RETURNING * INTO approval_row;

    INSERT INTO public.director_admission_audit (workspace_id, payload)
    VALUES (
        p_workspace_id,
        jsonb_build_object(
            'event', 'approval.granted',
            'approval_id', approval_row.approval_id,
            'scope', approval_row.scope,
            'workspace_id', approval_row.workspace_id,
            'subject_id', approval_row.subject_id,
            'requested_by', approval_row.requested_by,
            'approved_by', approval_row.approved_by,
            'reason', approval_row.reason,
            'issued_at', approval_row.issued_at,
            'expires_at', approval_row.expires_at
        )
    );

    DELETE FROM public.director_admission_audit
     WHERE workspace_id = p_workspace_id
       AND id NOT IN (
           SELECT id FROM public.director_admission_audit
            WHERE workspace_id = p_workspace_id
            ORDER BY id DESC LIMIT 2000
       );

    RETURN to_jsonb(approval_row);
END;
$$;

CREATE OR REPLACE FUNCTION public.revoke_director_admission_approval(
    p_approval_id UUID,
    p_workspace_id TEXT,
    p_revoked_by TEXT,
    p_reason TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    approval_row public.director_admission_approvals%ROWTYPE;
    changed BOOLEAN := FALSE;
BEGIN
    IF p_approval_id IS NULL
       OR p_workspace_id IS NULL OR length(btrim(p_workspace_id)) = 0
       OR p_revoked_by IS NULL OR length(btrim(p_revoked_by)) NOT BETWEEN 1 AND 128
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'admission_revocation_input_invalid';
    END IF;

    SELECT * INTO approval_row
      FROM public.director_admission_approvals
     WHERE approval_id = p_approval_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    IF approval_row.revoked_at IS NULL THEN
        UPDATE public.director_admission_approvals
           SET revoked_at = clock_timestamp(),
               revoked_by = p_revoked_by,
               revocation_reason = p_reason
         WHERE approval_id = p_approval_id
           AND workspace_id = p_workspace_id
         RETURNING * INTO approval_row;
        changed := TRUE;
    END IF;

    IF changed THEN
        INSERT INTO public.director_admission_audit (workspace_id, payload)
        VALUES (
            p_workspace_id,
            jsonb_build_object(
                'event', 'approval.revoked',
                'approval_id', approval_row.approval_id,
                'scope', approval_row.scope,
                'workspace_id', approval_row.workspace_id,
                'subject_id', approval_row.subject_id,
                'revoked_by', approval_row.revoked_by,
                'reason', approval_row.revocation_reason,
                'revoked_at', approval_row.revoked_at
            )
        );

        DELETE FROM public.director_admission_audit
         WHERE workspace_id = p_workspace_id
           AND id NOT IN (
               SELECT id FROM public.director_admission_audit
                WHERE workspace_id = p_workspace_id
                ORDER BY id DESC LIMIT 2000
           );
    END IF;

    RETURN to_jsonb(approval_row);
END;
$$;

CREATE OR REPLACE FUNCTION public.revoke_director_admission_subject(
    p_scope TEXT,
    p_workspace_id TEXT,
    p_subject_id TEXT,
    p_revoked_by TEXT,
    p_reason TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    revoked_rows JSONB;
BEGIN
    IF p_scope NOT IN ('mission_admission', 'strategic_plan_approval', 'sensitive_action')
       OR p_subject_id IS NULL OR length(btrim(p_subject_id)) NOT BETWEEN 1 AND 128
       OR (p_workspace_id IS NOT NULL AND length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128)
       OR p_revoked_by IS NULL OR length(btrim(p_revoked_by)) NOT BETWEEN 1 AND 128
       OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'admission_subject_revocation_input_invalid';
    END IF;

    WITH changed AS (
        UPDATE public.director_admission_approvals
           SET revoked_at = clock_timestamp(),
               revoked_by = p_revoked_by,
               revocation_reason = p_reason
         WHERE scope = p_scope
           AND subject_id = p_subject_id
           AND revoked_at IS NULL
           AND (p_workspace_id IS NULL OR workspace_id = p_workspace_id)
        RETURNING *
    ), logged AS (
        INSERT INTO public.director_admission_audit (workspace_id, payload)
        SELECT workspace_id,
               jsonb_build_object(
                   'event', 'approval.revoked',
                   'approval_id', approval_id,
                   'scope', scope,
                   'workspace_id', workspace_id,
                   'subject_id', subject_id,
                   'revoked_by', revoked_by,
                   'reason', revocation_reason,
                   'revoked_at', revoked_at
               )
          FROM changed
        RETURNING id
    )
    SELECT coalesce(jsonb_agg(to_jsonb(changed)), '[]'::jsonb)
      INTO revoked_rows
      FROM changed;

    DELETE FROM public.director_admission_audit a
     WHERE (p_workspace_id IS NULL OR a.workspace_id = p_workspace_id)
       AND a.id NOT IN (
           SELECT recent.id
             FROM public.director_admission_audit recent
            WHERE recent.workspace_id = a.workspace_id
            ORDER BY recent.id DESC LIMIT 2000
       );

    RETURN coalesce(revoked_rows, '[]'::jsonb);
END;
$$;

CREATE OR REPLACE FUNCTION public.check_director_admission_approval(
    p_scope TEXT,
    p_workspace_id TEXT,
    p_subject_id TEXT
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    selected public.director_admission_approvals%ROWTYPE;
    candidate_exists BOOLEAN := FALSE;
    has_revoked BOOLEAN := FALSE;
    decision_reason TEXT;
    decision JSONB;
BEGIN
    IF p_scope NOT IN ('mission_admission', 'strategic_plan_approval', 'sensitive_action')
       OR p_workspace_id IS NULL OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_subject_id IS NULL OR length(btrim(p_subject_id)) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'admission_check_input_invalid';
    END IF;

    SELECT * INTO selected
      FROM public.director_admission_approvals
     WHERE scope = p_scope
       AND workspace_id = p_workspace_id
       AND subject_id = p_subject_id
       AND revoked_at IS NULL
       AND expires_at > clock_timestamp()
     ORDER BY expires_at DESC
     LIMIT 1;

    IF FOUND THEN
        decision_reason := 'approval_active';
        decision := jsonb_build_object(
            'allowed', TRUE,
            'reason', decision_reason,
            'scope', p_scope,
            'subject_id', p_subject_id,
            'approval_id', selected.approval_id,
            'expires_at', selected.expires_at,
            'audit_required', TRUE,
            'execution_authority_granted', FALSE
        );
    ELSE
        SELECT EXISTS (
            SELECT 1 FROM public.director_admission_approvals
             WHERE scope = p_scope
               AND workspace_id = p_workspace_id
               AND subject_id = p_subject_id
        ), EXISTS (
            SELECT 1 FROM public.director_admission_approvals
             WHERE scope = p_scope
               AND workspace_id = p_workspace_id
               AND subject_id = p_subject_id
               AND revoked_at IS NOT NULL
        )
        INTO candidate_exists, has_revoked;

        decision_reason := CASE
            WHEN has_revoked THEN 'approval_revoked'
            WHEN candidate_exists THEN 'approval_expired'
            ELSE 'approval_missing'
        END;
        decision := jsonb_build_object(
            'allowed', FALSE,
            'reason', decision_reason,
            'scope', p_scope,
            'subject_id', p_subject_id,
            'approval_id', NULL,
            'expires_at', NULL,
            'audit_required', TRUE,
            'execution_authority_granted', FALSE
        );
    END IF;

    INSERT INTO public.director_admission_audit (workspace_id, payload)
    VALUES (
        p_workspace_id,
        jsonb_build_object(
            'event', 'admission.checked',
            'scope', p_scope,
            'workspace_id', p_workspace_id,
            'subject_id', p_subject_id,
            'allowed', (decision->>'allowed')::BOOLEAN,
            'reason', decision_reason,
            'approval_id', decision->'approval_id',
            'checked_at', clock_timestamp()
        )
    );

    DELETE FROM public.director_admission_audit
     WHERE workspace_id = p_workspace_id
       AND id NOT IN (
           SELECT id FROM public.director_admission_audit
            WHERE workspace_id = p_workspace_id
            ORDER BY id DESC LIMIT 2000
       );

    RETURN decision;
END;
$$;

-- A final transactional guard closes the gap between the API's approval
-- checks and the staging RPC. Row locks serialize staging against revocation.
CREATE OR REPLACE FUNCTION public.require_director_mission_admission_approvals()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $admission$
DECLARE
    matched_approval UUID;
BEGIN
    SELECT approval_id INTO matched_approval
      FROM public.director_admission_approvals
     WHERE scope = 'strategic_plan_approval'
       AND workspace_id = NEW.workspace_id
       AND subject_id = NEW.plan_id
       AND revoked_at IS NULL
       AND expires_at > clock_timestamp()
     ORDER BY expires_at DESC
     LIMIT 1
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'strategic_plan_approval_required';
    END IF;

    SELECT approval_id INTO matched_approval
      FROM public.director_admission_approvals
     WHERE scope = 'mission_admission'
       AND workspace_id = NEW.workspace_id
       AND subject_id = NEW.plan_id
       AND revoked_at IS NULL
       AND expires_at > clock_timestamp()
     ORDER BY expires_at DESC
     LIMIT 1
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'mission_admission_approval_required';
    END IF;

    RETURN NEW;
END;
$admission$;

DROP TRIGGER IF EXISTS director_mission_admission_requires_approvals
    ON public.director_mission_admissions;
CREATE TRIGGER director_mission_admission_requires_approvals
    BEFORE INSERT ON public.director_mission_admissions
    FOR EACH ROW
    EXECUTE FUNCTION public.require_director_mission_admission_approvals();

REVOKE ALL ON FUNCTION public.require_director_mission_admission_approvals()
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.require_director_mission_admission_approvals()
    TO service_role;

REVOKE ALL ON FUNCTION public.grant_director_admission_approval(UUID, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.revoke_director_admission_approval(UUID, TEXT, TEXT, TEXT)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.revoke_director_admission_subject(TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.check_director_admission_approval(TEXT, TEXT, TEXT)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.grant_director_admission_approval(UUID, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, TIMESTAMPTZ)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.revoke_director_admission_approval(UUID, TEXT, TEXT, TEXT)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.revoke_director_admission_subject(TEXT, TEXT, TEXT, TEXT, TEXT)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.check_director_admission_approval(TEXT, TEXT, TEXT)
    TO service_role;

COMMENT ON TABLE public.director_admission_approvals IS
    'Durable, workspace-scoped and time-bounded Director approval ledger; never conveys execution authority.';
COMMENT ON TABLE public.director_admission_audit IS
    'Append-only Director admission audit records, bounded to the latest 2000 events per workspace.';

COMMIT;
