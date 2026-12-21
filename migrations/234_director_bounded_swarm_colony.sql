-- Bounded adaptive swarm colony: durable mission blackboard, coordination
-- signals and atomic expiring work claims.
--
-- Additive only. No existing table, function, grant or policy is altered.
-- Colony coordination can decide HOW an already-admitted mission is executed.
-- It cannot admit a mission, spawn an agent, grant a capability, approve a
-- task, verify work or publish anything.
--
-- Rollback (manual, only if this migration must be withdrawn before any colony
-- history exists; dropping these objects deletes colony history):
--   DROP FUNCTION IF EXISTS public.claim_director_colony_work(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER);
--   DROP FUNCTION IF EXISTS public.renew_director_colony_work(UUID, TEXT, INTEGER);
--   DROP FUNCTION IF EXISTS public.release_director_colony_work(UUID, TEXT);
--   DROP FUNCTION IF EXISTS public.expire_director_colony_claims(TEXT, TEXT);
--   DROP FUNCTION IF EXISTS public.publish_director_colony_artifact(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT, TEXT, JSONB);
--   DROP FUNCTION IF EXISTS public.publish_director_colony_signal(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT);
--   DROP TABLE IF EXISTS public.director_colony_claims;
--   DROP TABLE IF EXISTS public.director_colony_signals;
--   DROP TABLE IF EXISTS public.director_colony_blackboard;
--
-- Compatibility: the Python dispatch path fails closed while these RPCs are
-- absent, so the migration must be applied before the application revision
-- that uses it is rolled out.

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_colony_blackboard (
    entry_id TEXT PRIMARY KEY CHECK (entry_id ~ '^[0-9a-f]{64}$'),
    mission_id TEXT NOT NULL REFERENCES public.director_missions(mission_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    kind TEXT NOT NULL CHECK (kind IN ('draft', 'critique', 'finding', 'revision', 'verdict', 'source')),
    author_role TEXT NOT NULL CHECK (length(author_role) BETWEEN 1 AND 128),
    author_agent_id TEXT NOT NULL DEFAULT '' CHECK (length(author_agent_id) <= 128),
    task_id TEXT NOT NULL CHECK (length(task_id) BETWEEN 1 AND 128),
    version INTEGER NOT NULL CHECK (version BETWEEN 1 AND 1000),
    content_ref TEXT NOT NULL DEFAULT '' CHECK (length(content_ref) <= 512),
    content_summary TEXT NOT NULL DEFAULT '' CHECK (length(content_summary) <= 4000),
    content_digest TEXT NOT NULL CHECK (content_digest ~ '^[0-9a-f]{64}$'),
    supersedes TEXT NOT NULL DEFAULT '' CHECK (supersedes = '' OR supersedes ~ '^[0-9a-f]{64}$'),
    provenance JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(provenance) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_colony_blackboard_stream_version
        UNIQUE (mission_id, kind, author_role, task_id, version),
    CONSTRAINT director_colony_blackboard_scope_identity
        UNIQUE (entry_id, mission_id)
);

CREATE INDEX IF NOT EXISTS director_colony_blackboard_mission_timeline
    ON public.director_colony_blackboard (workspace_id, mission_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_colony_signals (
    signal_id TEXT PRIMARY KEY CHECK (signal_id ~ '^[0-9a-f]{64}$'),
    mission_id TEXT NOT NULL REFERENCES public.director_missions(mission_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    kind TEXT NOT NULL CHECK (kind IN ('discovery', 'blocker', 'resolution')),
    task_id TEXT NOT NULL DEFAULT '' CHECK (length(task_id) <= 128),
    author_role TEXT NOT NULL DEFAULT '' CHECK (length(author_role) <= 128),
    author_agent_id TEXT NOT NULL DEFAULT '' CHECK (length(author_agent_id) <= 128),
    summary TEXT NOT NULL CHECK (length(summary) BETWEEN 1 AND 2000),
    resolves_signal_id TEXT NOT NULL DEFAULT ''
        CHECK (resolves_signal_id = '' OR resolves_signal_id ~ '^[0-9a-f]{64}$'),
    evidence_ref TEXT NOT NULL DEFAULT '' CHECK (length(evidence_ref) <= 512),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT director_colony_signals_scope_identity UNIQUE (signal_id, mission_id)
);

-- A blocker may be resolved at most once. The resolution is itself an
-- append-only signal; this partial index prevents double resolution races.
CREATE UNIQUE INDEX IF NOT EXISTS director_colony_signals_one_resolution
    ON public.director_colony_signals (mission_id, resolves_signal_id)
    WHERE kind = 'resolution';

CREATE INDEX IF NOT EXISTS director_colony_signals_mission_open
    ON public.director_colony_signals (workspace_id, mission_id, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_colony_claims (
    claim_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    mission_id TEXT NOT NULL REFERENCES public.director_missions(mission_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    task_id TEXT NOT NULL CHECK (length(task_id) BETWEEN 1 AND 128),
    work_key TEXT NOT NULL CHECK (length(work_key) BETWEEN 1 AND 300),
    owner_id TEXT NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 128),
    attempt_id TEXT NOT NULL CHECK (length(attempt_id) BETWEEN 1 AND 200),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired')),
    lease_expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_at TIMESTAMPTZ,
    CONSTRAINT director_colony_claims_attempt_unique UNIQUE (attempt_id)
);

-- The durable duplicate-work mutex. Expired rows are moved out of 'active'
-- inside the claim transaction, so a crashed worker cannot hold work forever.
CREATE UNIQUE INDEX IF NOT EXISTS director_colony_claims_one_active_per_work
    ON public.director_colony_claims (mission_id, work_key)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS director_colony_claims_active_expiry
    ON public.director_colony_claims (workspace_id, mission_id, lease_expires_at)
    WHERE status = 'active';

ALTER TABLE public.director_colony_blackboard ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_colony_signals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_colony_claims ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_colony_blackboard FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_colony_signals FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_colony_claims FROM PUBLIC, anon, authenticated, service_role;

GRANT SELECT ON TABLE public.director_colony_blackboard TO service_role;
GRANT SELECT ON TABLE public.director_colony_signals TO service_role;
GRANT SELECT ON TABLE public.director_colony_claims TO service_role;

CREATE OR REPLACE FUNCTION public.publish_director_colony_artifact(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_entry_id TEXT,
    p_kind TEXT,
    p_author_role TEXT,
    p_author_agent_id TEXT,
    p_task_id TEXT,
    p_version INTEGER,
    p_content_ref TEXT,
    p_content_summary TEXT,
    p_content_digest TEXT,
    p_supersedes TEXT,
    p_provenance JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_colony_blackboard%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_entry_id IS NULL OR p_entry_id !~ '^[0-9a-f]{64}$'
       OR p_kind IS NULL OR p_kind NOT IN ('draft', 'critique', 'finding', 'revision', 'verdict', 'source')
       OR p_author_role IS NULL OR length(trim(p_author_role)) NOT BETWEEN 1 AND 128
       OR p_author_agent_id IS NULL OR length(p_author_agent_id) > 128
       OR p_task_id IS NULL OR length(trim(p_task_id)) NOT BETWEEN 1 AND 128
       OR p_version IS NULL OR p_version NOT BETWEEN 1 AND 1000
       OR p_content_ref IS NULL OR length(p_content_ref) > 512
       OR p_content_summary IS NULL OR length(p_content_summary) > 4000
       OR p_content_digest IS NULL OR p_content_digest !~ '^[0-9a-f]{64}$'
       OR p_supersedes IS NULL OR (p_supersedes <> '' AND p_supersedes !~ '^[0-9a-f]{64}$')
       OR p_provenance IS NULL OR jsonb_typeof(p_provenance) <> 'array'
       OR jsonb_array_length(p_provenance) > 20 THEN
        RAISE EXCEPTION 'director_colony_artifact_request_invalid';
    END IF;

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    IF NOT (v_mission.task_ids @> jsonb_build_array(p_task_id)) THEN
        RAISE EXCEPTION 'director_colony_task_outside_mission';
    END IF;

    SELECT * INTO v_existing
      FROM public.director_colony_blackboard
     WHERE entry_id = p_entry_id;
    IF FOUND THEN
        IF v_existing.mission_id <> p_mission_id
           OR v_existing.workspace_id <> p_workspace_id
           OR v_existing.kind <> p_kind
           OR v_existing.author_role <> p_author_role
           OR v_existing.task_id <> p_task_id
           OR v_existing.version <> p_version
           OR v_existing.content_digest <> p_content_digest
           OR v_existing.supersedes <> p_supersedes THEN
            RAISE EXCEPTION 'director_colony_artifact_id_conflict';
        END IF;
        RETURN jsonb_build_object(
            'entry_id', v_existing.entry_id,
            'version', v_existing.version,
            'replayed', TRUE
        );
    END IF;

    IF p_version = 1 THEN
        IF EXISTS (
            SELECT 1 FROM public.director_colony_blackboard
             WHERE mission_id = p_mission_id
               AND kind = p_kind
               AND author_role = p_author_role
               AND task_id = p_task_id
        ) THEN
            RAISE EXCEPTION 'director_colony_artifact_version_conflict';
        END IF;
    ELSE
        IF NOT EXISTS (
            SELECT 1 FROM public.director_colony_blackboard
             WHERE mission_id = p_mission_id
               AND kind = p_kind
               AND author_role = p_author_role
               AND task_id = p_task_id
               AND version = p_version - 1
        ) THEN
            RAISE EXCEPTION 'director_colony_artifact_version_gap';
        END IF;
    END IF;

    IF p_supersedes <> '' THEN
        SELECT * INTO v_existing
          FROM public.director_colony_blackboard
         WHERE entry_id = p_supersedes
           AND mission_id = p_mission_id
           AND workspace_id = p_workspace_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_colony_artifact_supersedes_unknown';
        END IF;
        IF v_existing.task_id <> p_task_id THEN
            RAISE EXCEPTION 'director_colony_artifact_supersedes_cross_task';
        END IF;
    END IF;

    INSERT INTO public.director_colony_blackboard (
        entry_id, mission_id, workspace_id, kind, author_role, author_agent_id,
        task_id, version, content_ref, content_summary, content_digest,
        supersedes, provenance
    ) VALUES (
        p_entry_id, p_mission_id, p_workspace_id, p_kind, p_author_role, p_author_agent_id,
        p_task_id, p_version, p_content_ref, p_content_summary, p_content_digest,
        p_supersedes, p_provenance
    );

    RETURN jsonb_build_object(
        'entry_id', p_entry_id,
        'version', p_version,
        'replayed', FALSE
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.publish_director_colony_signal(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_signal_id TEXT,
    p_kind TEXT,
    p_task_id TEXT,
    p_author_role TEXT,
    p_author_agent_id TEXT,
    p_summary TEXT,
    p_resolves_signal_id TEXT,
    p_evidence_ref TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_colony_signals%ROWTYPE;
    v_target public.director_colony_signals%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_signal_id IS NULL OR p_signal_id !~ '^[0-9a-f]{64}$'
       OR p_kind IS NULL OR p_kind NOT IN ('discovery', 'blocker', 'resolution')
       OR p_task_id IS NULL OR length(p_task_id) > 128
       OR p_author_role IS NULL OR length(p_author_role) > 128
       OR p_author_agent_id IS NULL OR length(p_author_agent_id) > 128
       OR p_summary IS NULL OR length(trim(p_summary)) NOT BETWEEN 1 AND 2000
       OR p_resolves_signal_id IS NULL
       OR (p_resolves_signal_id <> '' AND p_resolves_signal_id !~ '^[0-9a-f]{64}$')
       OR p_evidence_ref IS NULL OR length(p_evidence_ref) > 512 THEN
        RAISE EXCEPTION 'director_colony_signal_request_invalid';
    END IF;

    IF p_kind = 'resolution' AND p_resolves_signal_id = '' THEN
        RAISE EXCEPTION 'director_colony_resolution_target_required';
    END IF;
    IF p_kind <> 'resolution' AND p_resolves_signal_id <> '' THEN
        RAISE EXCEPTION 'director_colony_only_resolution_may_resolve';
    END IF;

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    IF p_task_id <> '' AND NOT (v_mission.task_ids @> jsonb_build_array(p_task_id)) THEN
        RAISE EXCEPTION 'director_colony_task_outside_mission';
    END IF;

    SELECT * INTO v_existing
      FROM public.director_colony_signals
     WHERE signal_id = p_signal_id;
    IF FOUND THEN
        IF v_existing.mission_id <> p_mission_id
           OR v_existing.workspace_id <> p_workspace_id
           OR v_existing.kind <> p_kind
           OR v_existing.task_id <> p_task_id
           OR v_existing.author_role <> p_author_role
           OR v_existing.author_agent_id <> p_author_agent_id
           OR v_existing.summary <> p_summary
           OR v_existing.resolves_signal_id <> p_resolves_signal_id
           OR v_existing.evidence_ref <> p_evidence_ref THEN
            RAISE EXCEPTION 'director_colony_signal_id_conflict';
        END IF;
        RETURN jsonb_build_object('signal_id', v_existing.signal_id, 'replayed', TRUE);
    END IF;

    IF p_kind = 'resolution' THEN
        SELECT * INTO v_target
          FROM public.director_colony_signals
         WHERE signal_id = p_resolves_signal_id
           AND mission_id = p_mission_id
           AND kind = 'blocker';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'director_colony_resolution_target_unknown';
        END IF;
        IF EXISTS (
            SELECT 1 FROM public.director_colony_signals
             WHERE mission_id = p_mission_id
               AND kind = 'resolution'
               AND resolves_signal_id = p_resolves_signal_id
        ) THEN
            RAISE EXCEPTION 'director_colony_blocker_already_resolved';
        END IF;
    END IF;

    INSERT INTO public.director_colony_signals (
        signal_id, mission_id, workspace_id, kind, task_id, author_role,
        author_agent_id, summary, resolves_signal_id, evidence_ref
    ) VALUES (
        p_signal_id, p_mission_id, p_workspace_id, p_kind, p_task_id, p_author_role,
        p_author_agent_id, p_summary, p_resolves_signal_id, p_evidence_ref
    );

    RETURN jsonb_build_object('signal_id', p_signal_id, 'replayed', FALSE);
END;
$function$;

CREATE OR REPLACE FUNCTION public.claim_director_colony_work(
    p_workspace_id TEXT,
    p_mission_id TEXT,
    p_task_id TEXT,
    p_work_key TEXT,
    p_owner_id TEXT,
    p_attempt_id TEXT,
    p_lease_seconds INTEGER
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_existing public.director_colony_claims%ROWTYPE;
    v_claim_id UUID;
    v_expires_at TIMESTAMPTZ;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128
       OR p_task_id IS NULL OR length(trim(p_task_id)) NOT BETWEEN 1 AND 128
       OR p_work_key IS NULL OR length(trim(p_work_key)) NOT BETWEEN 1 AND 300
       OR p_owner_id IS NULL OR length(trim(p_owner_id)) NOT BETWEEN 1 AND 128
       OR p_attempt_id IS NULL OR length(trim(p_attempt_id)) NOT BETWEEN 1 AND 200
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 1 AND 900 THEN
        RAISE EXCEPTION 'director_colony_claim_request_invalid';
    END IF;

    -- One row lock per mission serialises claims with wave admission, which
    -- uses the same lock order (mission -> colony/wave rows).
    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    IF NOT (v_mission.task_ids @> jsonb_build_array(p_task_id)) THEN
        RAISE EXCEPTION 'director_colony_task_outside_mission';
    END IF;

    -- A crashed owner must not hold work forever. Expiry is a status change
    -- only; it never re-dispatches or retries anything.
    UPDATE public.director_colony_claims
       SET status = 'expired', updated_at = NOW()
     WHERE mission_id = p_mission_id
       AND work_key = p_work_key
       AND status = 'active'
       AND lease_expires_at <= NOW();

    SELECT * INTO v_existing
      FROM public.director_colony_claims
     WHERE mission_id = p_mission_id
       AND work_key = p_work_key
       AND status = 'active';
    IF FOUND THEN
        RETURN jsonb_build_object(
            'claimed', FALSE,
            'claim_id', v_existing.claim_id,
            'owner_id', v_existing.owner_id,
            'lease_expires_at', v_existing.lease_expires_at
        );
    END IF;

    v_expires_at := NOW() + make_interval(secs => p_lease_seconds);
    INSERT INTO public.director_colony_claims (
        mission_id, workspace_id, task_id, work_key, owner_id, attempt_id,
        status, lease_expires_at
    ) VALUES (
        p_mission_id, p_workspace_id, p_task_id, p_work_key, p_owner_id, p_attempt_id,
        'active', v_expires_at
    )
    RETURNING claim_id INTO v_claim_id;

    RETURN jsonb_build_object(
        'claimed', TRUE,
        'claim_id', v_claim_id,
        'owner_id', p_owner_id,
        'lease_expires_at', v_expires_at
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.renew_director_colony_work(
    p_claim_id UUID,
    p_owner_id TEXT,
    p_lease_seconds INTEGER
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_claim public.director_colony_claims%ROWTYPE;
    v_expires_at TIMESTAMPTZ;
BEGIN
    IF p_claim_id IS NULL
       OR p_owner_id IS NULL OR length(trim(p_owner_id)) NOT BETWEEN 1 AND 128
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 1 AND 900 THEN
        RAISE EXCEPTION 'director_colony_renew_request_invalid';
    END IF;

    SELECT * INTO v_claim
      FROM public.director_colony_claims
     WHERE claim_id = p_claim_id
     FOR UPDATE;
    IF NOT FOUND OR v_claim.owner_id <> p_owner_id THEN
        RETURN jsonb_build_object('renewed', FALSE, 'reason', 'claim_not_owned');
    END IF;
    IF v_claim.status <> 'active' OR v_claim.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('renewed', FALSE, 'reason', 'claim_not_active');
    END IF;

    v_expires_at := NOW() + make_interval(secs => p_lease_seconds);
    UPDATE public.director_colony_claims
       SET lease_expires_at = v_expires_at, updated_at = NOW()
     WHERE claim_id = p_claim_id;

    RETURN jsonb_build_object('renewed', TRUE, 'lease_expires_at', v_expires_at);
END;
$function$;

CREATE OR REPLACE FUNCTION public.release_director_colony_work(
    p_claim_id UUID,
    p_owner_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_claim public.director_colony_claims%ROWTYPE;
BEGIN
    IF p_claim_id IS NULL
       OR p_owner_id IS NULL OR length(trim(p_owner_id)) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_colony_release_request_invalid';
    END IF;

    SELECT * INTO v_claim
      FROM public.director_colony_claims
     WHERE claim_id = p_claim_id
     FOR UPDATE;
    IF NOT FOUND OR v_claim.owner_id <> p_owner_id THEN
        RETURN jsonb_build_object('released', FALSE, 'reason', 'claim_not_owned');
    END IF;
    IF v_claim.status = 'released' THEN
        RETURN jsonb_build_object('released', TRUE, 'status', 'released', 'replayed', TRUE);
    END IF;

    UPDATE public.director_colony_claims
       SET status = 'released', released_at = NOW(), updated_at = NOW()
     WHERE claim_id = p_claim_id;

    RETURN jsonb_build_object('released', TRUE, 'status', 'released', 'replayed', FALSE);
END;
$function$;

CREATE OR REPLACE FUNCTION public.expire_director_colony_claims(
    p_workspace_id TEXT,
    p_mission_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_mission public.director_missions%ROWTYPE;
    v_expired INTEGER;
BEGIN
    IF p_workspace_id IS NULL OR length(trim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_mission_id IS NULL OR length(trim(p_mission_id)) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'director_colony_expiry_request_invalid';
    END IF;

    SELECT * INTO v_mission
      FROM public.director_missions
     WHERE mission_id = p_mission_id
       AND scope_type = 'workspace'
       AND workspace_id = p_workspace_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'director_colony_mission_not_found';
    END IF;

    UPDATE public.director_colony_claims
       SET status = 'expired', updated_at = NOW()
     WHERE mission_id = p_mission_id
       AND workspace_id = p_workspace_id
       AND status = 'active'
       AND lease_expires_at <= NOW();
    GET DIAGNOSTICS v_expired = ROW_COUNT;

    RETURN jsonb_build_object(
        'expired', v_expired,
        'automatic_retry_permitted', FALSE
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.publish_director_colony_artifact(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT, TEXT, JSONB) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.publish_director_colony_signal(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.claim_director_colony_work(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.renew_director_colony_work(UUID, TEXT, INTEGER) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.release_director_colony_work(UUID, TEXT) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.expire_director_colony_claims(TEXT, TEXT) FROM PUBLIC, anon, authenticated, service_role;

GRANT EXECUTE ON FUNCTION public.publish_director_colony_artifact(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, TEXT, TEXT, TEXT, TEXT, JSONB) TO service_role;
GRANT EXECUTE ON FUNCTION public.publish_director_colony_signal(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.claim_director_colony_work(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.renew_director_colony_work(UUID, TEXT, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_director_colony_work(UUID, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.expire_director_colony_claims(TEXT, TEXT) TO service_role;

COMMIT;
