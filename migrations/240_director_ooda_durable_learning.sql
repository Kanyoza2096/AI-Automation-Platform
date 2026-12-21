-- Migration 240: durable, workspace-scoped OODA learning and proposal history.
--
-- Only independently verified signals may be inserted by the Director runtime.
-- Policy proposals are persisted, but they remain inert advisory records:
-- activating a proposal does not mutate policy, capabilities, permissions,
-- execution authority, or publication authority.
--
-- All writes and reads use SECURITY DEFINER RPCs. Tables are not directly
-- readable or writable by API roles, including service_role.
--
-- Rollback (only before any learning history is relied upon):
--   DROP FUNCTION IF EXISTS public.transition_director_ooda_policy_proposal(TEXT,TEXT,TEXT,TEXT,TEXT,TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.get_director_ooda_policy_proposal(TEXT);
--   DROP FUNCTION IF EXISTS public.record_director_ooda_policy_proposal(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.list_director_ooda_learning_signals(TEXT,INTEGER);
--   DROP FUNCTION IF EXISTS public.get_director_ooda_learning_signal(TEXT);
--   DROP FUNCTION IF EXISTS public.record_director_ooda_learning_signal(JSONB,TEXT);
--   DROP TABLE IF EXISTS public.director_ooda_policy_proposal_events;
--   DROP TABLE IF EXISTS public.director_ooda_policy_proposals;
--   DROP TABLE IF EXISTS public.director_ooda_learning_signals;

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_ooda_learning_signals (
    signal_id TEXT PRIMARY KEY CHECK (signal_id ~ '^signal:[0-9a-f]{32}$'),
    cycle_id TEXT NOT NULL CHECK (length(cycle_id) BETWEEN 1 AND 256),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(mission_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (length(task_id) BETWEEN 1 AND 128),
    request_fingerprint TEXT NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT director_ooda_signal_cycle_unique UNIQUE (workspace_id, cycle_id)
);

CREATE INDEX IF NOT EXISTS director_ooda_learning_workspace_timeline
    ON public.director_ooda_learning_signals (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_ooda_policy_proposals (
    proposal_id TEXT PRIMARY KEY CHECK (proposal_id ~ '^proposal:[0-9a-f]{32}$'),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    signal_id TEXT NOT NULL REFERENCES public.director_ooda_learning_signals(signal_id) ON DELETE RESTRICT,
    request_fingerprint TEXT NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL CHECK (status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'ACTIVE', 'ROLLED_BACK')),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS director_ooda_policy_workspace_timeline
    ON public.director_ooda_policy_proposals (workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS public.director_ooda_policy_proposal_events (
    event_id TEXT PRIMARY KEY CHECK (length(event_id) BETWEEN 1 AND 160),
    proposal_id TEXT NOT NULL REFERENCES public.director_ooda_policy_proposals(proposal_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    from_status TEXT NOT NULL DEFAULT '',
    to_status TEXT NOT NULL CHECK (to_status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'ACTIVE', 'ROLLED_BACK')),
    actor_id TEXT NOT NULL CHECK (length(actor_id) BETWEEN 1 AND 128),
    reason TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 1000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

ALTER TABLE public.director_ooda_learning_signals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_ooda_policy_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_ooda_policy_proposal_events ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_ooda_learning_signals FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_ooda_policy_proposals FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_ooda_policy_proposal_events FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.record_director_ooda_learning_signal(
    p_signal JSONB,
    p_request_fingerprint TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_ooda_learning_signals%ROWTYPE;
    v_workspace TEXT;
    v_mission_id TEXT;
    v_task_id TEXT;
    v_cycle_id TEXT;
    v_signal_id TEXT;
BEGIN
    IF p_signal IS NULL OR jsonb_typeof(p_signal) <> 'object'
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_signal->>'schema_version' <> 'kdo.director.ooda-learning-signal.v1'
       OR p_signal->>'execution_authority_granted' IS DISTINCT FROM 'false'
       OR jsonb_typeof(p_signal->'verification_record') IS DISTINCT FROM 'object'
       OR p_signal->'verification_record'->>'schema_version' IS DISTINCT FROM 'kdo.verification-record.v1'
       OR p_signal->'verification_record'->>'result' IS DISTINCT FROM 'PASS'
       OR p_signal->'verification_record'->>'independent' IS DISTINCT FROM 'true'
       OR p_signal->'verification_record'->>'signature' IS NULL
       OR length(p_signal->'verification_record'->>'signature') < 16
       OR p_signal->'verification_record'->>'signer_key_id' IS NULL
       OR p_signal->'verification_record'->>'signature' NOT LIKE 'ed25519:%'
       OR p_signal->'verification_record'->>'workspace_id' IS DISTINCT FROM p_signal->>'workspace_id'
       OR p_signal->'verification_record'->>'mission_id' IS DISTINCT FROM p_signal->>'mission_id'
       OR p_signal->'verification_record'->>'task_id' IS DISTINCT FROM p_signal->>'task_id'
       OR p_signal->'verification_record'->>'verification_id' IS DISTINCT FROM p_signal->>'verification_id'
       OR p_signal->'verification_record'->>'verifier_id' IS DISTINCT FROM p_signal->>'verifier_id'
       OR p_signal->'verification_record'->>'producer_id' IS DISTINCT FROM p_signal->>'producer_id'
       OR p_signal->>'verifier_id' IS NOT DISTINCT FROM p_signal->>'producer_id'
       OR p_signal->'verification_record'->'evidence_refs' IS DISTINCT FROM p_signal->'evidence_refs'
       OR jsonb_typeof(p_signal->'verification_record'->'checked_evidence_hashes') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_signal->'verification_record'->'checked_evidence_hashes') < 1
       OR EXISTS (
            SELECT 1
              FROM jsonb_array_elements(p_signal->'verification_record'->'checked_evidence_hashes') AS hashes(value)
             WHERE jsonb_typeof(hashes.value) IS DISTINCT FROM 'string'
                OR length(hashes.value #>> '{}') <> 71
                OR left(hashes.value #>> '{}', 7) <> 'sha256:'
       )
       OR p_signal->>'signal_id' IS NULL
       OR p_signal->>'signal_id' !~ '^signal:[0-9a-f]{32}$'
       OR p_signal->>'cycle_id' IS NULL OR length(p_signal->>'cycle_id') NOT BETWEEN 1 AND 256
       OR p_signal->>'workspace_id' IS NULL OR length(p_signal->>'workspace_id') NOT BETWEEN 1 AND 128
       OR p_signal->>'mission_id' IS NULL OR length(p_signal->>'mission_id') NOT BETWEEN 1 AND 128
       OR p_signal->>'task_id' IS NULL OR length(p_signal->>'task_id') NOT BETWEEN 1 AND 128
       OR p_signal->>'capability' IS NULL OR length(p_signal->>'capability') NOT BETWEEN 1 AND 256
       OR p_signal->>'verification_id' IS NULL OR length(p_signal->>'verification_id') NOT BETWEEN 1 AND 160
       OR p_signal->>'verifier_id' IS NULL OR length(p_signal->>'verifier_id') NOT BETWEEN 1 AND 128
       OR p_signal->>'producer_id' IS NULL OR length(p_signal->>'producer_id') NOT BETWEEN 1 AND 128
       OR jsonb_typeof(p_signal->'value') IS DISTINCT FROM 'number'
       OR (p_signal->>'value')::NUMERIC NOT BETWEEN 0 AND 1
       OR jsonb_typeof(p_signal->'evidence_refs') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_signal->'evidence_refs') NOT BETWEEN 1 AND 20
       OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(p_signal->'evidence_refs') AS items(value)
             WHERE jsonb_typeof(items.value) <> 'string'
                OR length(trim(items.value #>> '{}')) NOT BETWEEN 1 AND 512
       ) THEN
        RAISE EXCEPTION 'director_ooda_signal_request_invalid';
    END IF;

    v_workspace := p_signal->>'workspace_id';
    v_mission_id := p_signal->>'mission_id';
    v_task_id := p_signal->>'task_id';
    v_cycle_id := p_signal->>'cycle_id';
    v_signal_id := p_signal->>'signal_id';

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = v_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = v_workspace
     FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_ooda_mission_scope_not_found';
    END IF;
    IF NOT (v_mission.task_ids @> jsonb_build_array(v_task_id)) THEN
        RAISE EXCEPTION 'director_ooda_task_outside_mission';
    END IF;

    INSERT INTO public.director_ooda_learning_signals (
        signal_id, cycle_id, workspace_id, mission_id, task_id,
        request_fingerprint, payload
    ) VALUES (
        v_signal_id, v_cycle_id, v_workspace, v_mission_id, v_task_id,
        p_request_fingerprint, p_signal
    ) ON CONFLICT (workspace_id, cycle_id) DO NOTHING;

    SELECT * INTO v_existing
      FROM public.director_ooda_learning_signals
     WHERE workspace_id = v_workspace AND cycle_id = v_cycle_id;
    IF NOT FOUND
       OR v_existing.signal_id <> v_signal_id
       OR v_existing.mission_id <> v_mission_id
       OR v_existing.task_id <> v_task_id
       OR v_existing.request_fingerprint <> p_request_fingerprint THEN
        RAISE EXCEPTION 'director_ooda_signal_replay_conflict';
    END IF;

    RETURN v_existing.payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.get_director_ooda_learning_signal(
    p_signal_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_payload JSONB;
BEGIN
    IF p_signal_id IS NULL OR length(p_signal_id) NOT BETWEEN 1 AND 160 THEN
        RAISE EXCEPTION 'director_ooda_signal_lookup_invalid';
    END IF;
    SELECT payload INTO v_payload
      FROM public.director_ooda_learning_signals
     WHERE signal_id = p_signal_id;
    RETURN v_payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.list_director_ooda_learning_signals(
    p_workspace_id TEXT,
    p_limit INTEGER DEFAULT 100
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_payload JSONB;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'director_ooda_signal_list_request_invalid';
    END IF;
    SELECT COALESCE(jsonb_agg(item.payload ORDER BY item.created_at DESC), '[]'::JSONB)
      INTO v_payload
      FROM (
          SELECT payload, created_at
            FROM public.director_ooda_learning_signals
           WHERE workspace_id = p_workspace_id
           ORDER BY created_at DESC
           LIMIT p_limit
      ) AS item;
    RETURN v_payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.record_director_ooda_policy_proposal(
    p_proposal JSONB,
    p_request_fingerprint TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_existing public.director_ooda_policy_proposals%ROWTYPE;
    v_workspace TEXT;
    v_proposal_id TEXT;
    v_signal_id TEXT;
BEGIN
    IF p_proposal IS NULL OR jsonb_typeof(p_proposal) <> 'object'
       OR p_request_fingerprint IS NULL OR p_request_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_proposal->>'schema_version' <> 'kdo.policy-proposal.v1'
       OR p_proposal->>'execution_authority_granted' IS DISTINCT FROM 'false'
       OR p_proposal->>'status' <> 'PROPOSED'
       OR p_proposal->>'proposal_id' IS NULL
       OR p_proposal->>'proposal_id' !~ '^proposal:[0-9a-f]{32}$'
       OR p_proposal->>'workspace_id' IS NULL OR length(p_proposal->>'workspace_id') NOT BETWEEN 1 AND 128
       OR p_proposal->>'signal_id' IS NULL OR length(p_proposal->>'signal_id') NOT BETWEEN 1 AND 160
       OR p_proposal->>'change' IS NULL OR length(trim(p_proposal->>'change')) NOT BETWEEN 1 AND 2000 THEN
        RAISE EXCEPTION 'director_ooda_proposal_request_invalid';
    END IF;

    v_workspace := p_proposal->>'workspace_id';
    v_proposal_id := p_proposal->>'proposal_id';
    v_signal_id := p_proposal->>'signal_id';

    IF NOT EXISTS (
        SELECT 1 FROM public.director_ooda_learning_signals
         WHERE signal_id = v_signal_id AND workspace_id = v_workspace
    ) THEN
        RAISE EXCEPTION 'director_ooda_proposal_signal_scope_not_found';
    END IF;

    INSERT INTO public.director_ooda_policy_proposals (
        proposal_id, workspace_id, signal_id, request_fingerprint, status, payload
    ) VALUES (
        v_proposal_id, v_workspace, v_signal_id, p_request_fingerprint, 'PROPOSED', p_proposal
    ) ON CONFLICT (proposal_id) DO NOTHING;

    SELECT * INTO v_existing
      FROM public.director_ooda_policy_proposals
     WHERE proposal_id = v_proposal_id
     FOR UPDATE;
    IF NOT FOUND
       OR v_existing.workspace_id <> v_workspace
       OR v_existing.signal_id <> v_signal_id
       OR v_existing.request_fingerprint <> p_request_fingerprint THEN
        RAISE EXCEPTION 'director_ooda_proposal_replay_conflict';
    END IF;
    IF v_existing.status <> 'PROPOSED' THEN
        RETURN v_existing.payload;
    END IF;

    INSERT INTO public.director_ooda_policy_proposal_events (
        event_id, proposal_id, workspace_id, from_status, to_status, actor_id, reason
    ) VALUES (
        'created:' || v_proposal_id, v_proposal_id, v_workspace, '', 'PROPOSED',
        'director', 'proposal created from verified learning signal'
    ) ON CONFLICT (event_id) DO NOTHING;

    RETURN p_proposal;
END;
$function$;

CREATE OR REPLACE FUNCTION public.get_director_ooda_policy_proposal(
    p_proposal_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_payload JSONB;
BEGIN
    IF p_proposal_id IS NULL OR length(p_proposal_id) NOT BETWEEN 1 AND 160 THEN
        RAISE EXCEPTION 'director_ooda_proposal_lookup_invalid';
    END IF;
    SELECT payload INTO v_payload
      FROM public.director_ooda_policy_proposals
     WHERE proposal_id = p_proposal_id;
    RETURN v_payload;
END;
$function$;

CREATE OR REPLACE FUNCTION public.transition_director_ooda_policy_proposal(
    p_workspace_id TEXT,
    p_proposal_id TEXT,
    p_event_id TEXT,
    p_expected_status TEXT,
    p_new_status TEXT,
    p_actor_id TEXT,
    p_reason TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_proposal public.director_ooda_policy_proposals%ROWTYPE;
    v_event public.director_ooda_policy_proposal_events%ROWTYPE;
    v_payload JSONB;
    v_allowed BOOLEAN := FALSE;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_proposal_id IS NULL OR length(p_proposal_id) NOT BETWEEN 1 AND 160
       OR p_event_id IS NULL OR length(p_event_id) NOT BETWEEN 1 AND 160
       OR p_expected_status IS NULL OR p_expected_status NOT IN ('PROPOSED', 'APPROVED', 'REJECTED', 'ACTIVE', 'ROLLED_BACK')
       OR p_new_status IS NULL OR p_new_status NOT IN ('APPROVED', 'REJECTED', 'ACTIVE', 'ROLLED_BACK')
       OR p_actor_id IS NULL OR length(trim(p_actor_id)) NOT BETWEEN 1 AND 128
       OR p_reason IS NULL OR length(p_reason) > 1000 THEN
        RAISE EXCEPTION 'director_ooda_proposal_transition_invalid';
    END IF;

    v_allowed := (p_expected_status = 'PROPOSED' AND p_new_status IN ('APPROVED', 'REJECTED'))
        OR (p_expected_status = 'APPROVED' AND p_new_status = 'ACTIVE')
        OR (p_expected_status = 'ACTIVE' AND p_new_status = 'ROLLED_BACK');
    IF NOT v_allowed THEN
        RAISE EXCEPTION 'director_ooda_proposal_transition_not_allowed';
    END IF;

    SELECT * INTO v_proposal
      FROM public.director_ooda_policy_proposals
     WHERE proposal_id = p_proposal_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_ooda_proposal_not_found';
    END IF;

    SELECT * INTO v_event
      FROM public.director_ooda_policy_proposal_events
     WHERE event_id = p_event_id;
    IF FOUND THEN
        IF v_event.proposal_id <> p_proposal_id
           OR v_event.workspace_id <> p_workspace_id
           OR v_event.from_status <> p_expected_status
           OR v_event.to_status <> p_new_status
           OR v_event.actor_id <> p_actor_id
           OR v_event.reason <> p_reason THEN
            RAISE EXCEPTION 'director_ooda_proposal_event_replay_conflict';
        END IF;
        RETURN v_proposal.payload;
    END IF;

    IF v_proposal.status <> p_expected_status THEN
        RAISE EXCEPTION 'director_ooda_proposal_status_conflict';
    END IF;

    v_payload := v_proposal.payload || jsonb_build_object('status', p_new_status);
    IF p_expected_status = 'PROPOSED' THEN
        v_payload := v_payload || jsonb_build_object(
            'reviewed_by', p_actor_id,
            'review_reason', p_reason
        );
    ELSIF p_expected_status = 'APPROVED' AND p_new_status = 'ACTIVE' THEN
        v_payload := v_payload || jsonb_build_object('activated_by', p_actor_id);
    ELSIF p_new_status = 'ROLLED_BACK' THEN
        v_payload := v_payload || jsonb_build_object(
            'review_reason', p_reason,
            'rolled_back_by', p_actor_id
        );
    END IF;

    UPDATE public.director_ooda_policy_proposals
       SET status = p_new_status,
           payload = v_payload,
           updated_at = clock_timestamp()
     WHERE proposal_id = p_proposal_id
       AND workspace_id = p_workspace_id
       AND status = p_expected_status;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_ooda_proposal_status_conflict';
    END IF;

    INSERT INTO public.director_ooda_policy_proposal_events (
        event_id, proposal_id, workspace_id, from_status, to_status, actor_id, reason
    ) VALUES (
        p_event_id, p_proposal_id, p_workspace_id, p_expected_status, p_new_status,
        p_actor_id, p_reason
    );

    RETURN v_payload;
END;
$function$;

REVOKE ALL ON FUNCTION public.record_director_ooda_learning_signal(JSONB, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_director_ooda_learning_signal(TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.list_director_ooda_learning_signals(TEXT, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.record_director_ooda_policy_proposal(JSONB, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_director_ooda_policy_proposal(TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.transition_director_ooda_policy_proposal(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;

GRANT USAGE ON SCHEMA public TO service_role;

GRANT EXECUTE ON FUNCTION public.record_director_ooda_learning_signal(JSONB, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_director_ooda_learning_signal(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.list_director_ooda_learning_signals(TEXT, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.record_director_ooda_policy_proposal(JSONB, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_director_ooda_policy_proposal(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.transition_director_ooda_policy_proposal(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO service_role;

COMMIT;
