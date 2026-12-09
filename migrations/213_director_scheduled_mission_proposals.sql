-- Durable, tenant-scoped scheduled mission proposals.
-- Processing creates a proposal only. It does not admit a mission, spawn agents,
-- grant approval, or execute external actions.

BEGIN;

ALTER TABLE public.director_scheduled_mission_requests
    DROP CONSTRAINT IF EXISTS director_scheduled_mission_requests_status_check;

ALTER TABLE public.director_scheduled_mission_requests
    ADD CONSTRAINT director_scheduled_mission_requests_status_check
    CHECK (status IN (
        'received', 'processing', 'proposal_ready', 'admitted', 'blocked', 'failed'
    ));

ALTER TABLE public.director_scheduled_mission_requests
    ADD COLUMN IF NOT EXISTS proposal_id TEXT,
    ADD COLUMN IF NOT EXISTS processing_token UUID,
    ADD COLUMN IF NOT EXISTS processing_lease_until TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_requests_claimable
    ON public.director_scheduled_mission_requests(status, processing_lease_until, created_at)
    WHERE status IN ('received', 'processing');

CREATE TABLE IF NOT EXISTS public.director_scheduled_mission_proposals (
    proposal_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE
        REFERENCES public.director_scheduled_mission_requests(request_id)
        ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL,
    brand_id TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    proposal_fingerprint TEXT NOT NULL
        CHECK (proposal_fingerprint ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL
        CHECK (status IN ('review_required', 'blocked')),
    payload JSONB NOT NULL
        CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT director_scheduled_mission_proposals_workspace_request_key
        UNIQUE (workspace_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_proposals_workspace_created
    ON public.director_scheduled_mission_proposals(workspace_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_director_scheduled_mission_proposals_workspace_status
    ON public.director_scheduled_mission_proposals(workspace_id, status, created_at DESC);

ALTER TABLE public.director_scheduled_mission_proposals ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_scheduled_mission_proposals
    FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.director_scheduled_mission_proposals TO service_role;

CREATE OR REPLACE FUNCTION public.claim_director_scheduled_mission_request(
    p_workspace_id TEXT,
    p_request_id TEXT,
    p_lease_seconds INTEGER DEFAULT 300
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_request public.director_scheduled_mission_requests%ROWTYPE;
    v_token UUID;
    v_lease_seconds INTEGER;
BEGIN
    IF p_workspace_id IS NULL
       OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR lower(btrim(p_workspace_id)) IN ('default', 'unbound', 'platform')
       OR p_request_id IS NULL
       OR length(btrim(p_request_id)) NOT BETWEEN 1 AND 128
       OR p_lease_seconds IS NULL THEN
        RETURN jsonb_build_object('claimed', false, 'error', 'scheduled_mission_claim_input_invalid');
    END IF;

    v_lease_seconds := least(600, greatest(30, p_lease_seconds));

    SELECT * INTO v_request
      FROM public.director_scheduled_mission_requests
     WHERE workspace_id = p_workspace_id
       AND request_id = p_request_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('claimed', false, 'error', 'scheduled_mission_request_not_found');
    END IF;

    IF v_request.status NOT IN ('received', 'processing') THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'status', v_request.status,
            'proposal_id', v_request.proposal_id
        );
    END IF;

    IF v_request.status = 'processing'
       AND v_request.processing_lease_until IS NOT NULL
       AND v_request.processing_lease_until > clock_timestamp() THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'status', v_request.status,
            'lease_until', v_request.processing_lease_until
        );
    END IF;

    v_token := gen_random_uuid();

    UPDATE public.director_scheduled_mission_requests
       SET status = 'processing',
           processing_token = v_token,
           processing_lease_until = clock_timestamp() + make_interval(secs => v_lease_seconds),
           updated_at = clock_timestamp()
     WHERE request_id = p_request_id
       AND workspace_id = p_workspace_id
     RETURNING * INTO v_request;

    RETURN jsonb_build_object(
        'claimed', true,
        'request_id', v_request.request_id,
        'workspace_id', v_request.workspace_id,
        'brand_id', v_request.brand_id,
        'request_fingerprint', v_request.request_fingerprint,
        'payload', v_request.payload,
        'processing_token', v_token,
        'lease_until', v_request.processing_lease_until
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.release_director_scheduled_mission_request(
    p_workspace_id TEXT,
    p_request_id TEXT,
    p_processing_token UUID
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_changed INTEGER;
BEGIN
    IF p_workspace_id IS NULL OR btrim(p_workspace_id) = ''
       OR p_request_id IS NULL OR btrim(p_request_id) = ''
       OR p_processing_token IS NULL THEN
        RETURN jsonb_build_object('released', false, 'error', 'scheduled_mission_release_input_invalid');
    END IF;

    UPDATE public.director_scheduled_mission_requests
       SET status = 'received',
           processing_token = NULL,
           processing_lease_until = NULL,
           updated_at = clock_timestamp()
     WHERE workspace_id = p_workspace_id
       AND request_id = p_request_id
       AND status = 'processing'
       AND processing_token = p_processing_token;

    GET DIAGNOSTICS v_changed = ROW_COUNT;
    RETURN jsonb_build_object('released', v_changed = 1);
END;
$function$;

CREATE OR REPLACE FUNCTION public.record_director_scheduled_mission_proposal(
    p_workspace_id TEXT,
    p_request_id TEXT,
    p_processing_token UUID,
    p_proposal_id TEXT,
    p_proposal_fingerprint TEXT,
    p_status TEXT,
    p_payload JSONB
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_request public.director_scheduled_mission_requests%ROWTYPE;
    v_existing public.director_scheduled_mission_proposals%ROWTYPE;
    v_inserted public.director_scheduled_mission_proposals%ROWTYPE;
BEGIN
    IF p_workspace_id IS NULL
       OR length(btrim(p_workspace_id)) NOT BETWEEN 1 AND 128
       OR p_request_id IS NULL
       OR length(btrim(p_request_id)) NOT BETWEEN 1 AND 128
       OR p_processing_token IS NULL
       OR p_proposal_id IS NULL
       OR length(btrim(p_proposal_id)) NOT BETWEEN 1 AND 128
       OR p_proposal_fingerprint IS NULL
       OR p_proposal_fingerprint !~ '^[0-9a-f]{64}$'
       OR p_status NOT IN ('review_required', 'blocked')
       OR jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR p_payload->>'schema_version' IS DISTINCT FROM
            'kdo.director.scheduled-content-mission-proposal.v1'
       OR p_payload->>'proposal_id' IS DISTINCT FROM p_proposal_id
       OR p_payload->>'request_id' IS DISTINCT FROM p_request_id
       OR p_payload->>'workspace_id' IS DISTINCT FROM p_workspace_id
       OR p_payload->>'status' IS DISTINCT FROM p_status
       OR p_payload->>'authority' IS DISTINCT FROM 'none'
       OR p_payload->>'advisory_only' IS DISTINCT FROM 'true'
       OR p_payload->>'execution_started' IS DISTINCT FROM 'false'
       OR p_payload->>'tasks_created' IS DISTINCT FROM 'false'
       OR p_payload->>'mission_admitted' IS DISTINCT FROM 'false'
       OR p_payload->>'agents_spawned' IS DISTINCT FROM 'false'
       OR p_payload->>'external_actions_authorized' IS DISTINCT FROM 'false' THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'scheduled_mission_proposal_contract_invalid');
    END IF;

    SELECT * INTO v_request
      FROM public.director_scheduled_mission_requests
     WHERE workspace_id = p_workspace_id
       AND request_id = p_request_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'scheduled_mission_request_not_found');
    END IF;

    SELECT * INTO v_existing
      FROM public.director_scheduled_mission_proposals
     WHERE request_id = p_request_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF FOUND THEN
        IF v_existing.request_fingerprint <> v_request.request_fingerprint
           OR v_existing.brand_id <> v_request.brand_id THEN
            RETURN jsonb_build_object('persisted', false, 'error', 'scheduled_mission_proposal_idempotency_conflict');
        END IF;
        RETURN jsonb_build_object(
            'persisted', true, 'replayed', true,
            'proposal_id', v_existing.proposal_id, 'status', v_existing.status
        );
    END IF;

    IF v_request.status <> 'processing'
       OR v_request.processing_token IS DISTINCT FROM p_processing_token THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'scheduled_mission_processing_lease_lost');
    END IF;

    IF p_status = 'review_required' AND NOT EXISTS (
        SELECT 1 FROM public.brands b
         WHERE b.id::text = v_request.brand_id
           AND b.workspace_id::text = p_workspace_id
    ) THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'brand_workspace_mismatch');
    END IF;

    INSERT INTO public.director_scheduled_mission_proposals (
        proposal_id, request_id, workspace_id, brand_id,
        request_fingerprint, proposal_fingerprint, status, payload
    ) VALUES (
        p_proposal_id, p_request_id, p_workspace_id, v_request.brand_id,
        v_request.request_fingerprint, p_proposal_fingerprint, p_status, p_payload
    )
    ON CONFLICT (request_id) DO NOTHING
    RETURNING * INTO v_inserted;

    IF FOUND THEN
        UPDATE public.director_scheduled_mission_requests
           SET status = CASE WHEN p_status = 'blocked' THEN 'blocked' ELSE 'proposal_ready' END,
               proposal_id = p_proposal_id,
               processing_token = NULL,
               processing_lease_until = NULL,
               updated_at = clock_timestamp()
         WHERE request_id = p_request_id
           AND workspace_id = p_workspace_id;

        RETURN jsonb_build_object(
            'persisted', true, 'replayed', false,
            'proposal_id', v_inserted.proposal_id, 'status', v_inserted.status
        );
    END IF;

    SELECT * INTO v_existing
      FROM public.director_scheduled_mission_proposals
     WHERE request_id = p_request_id
       AND workspace_id = p_workspace_id
     FOR UPDATE;

    IF NOT FOUND
       OR v_existing.request_fingerprint <> v_request.request_fingerprint
       OR v_existing.brand_id <> v_request.brand_id THEN
        RETURN jsonb_build_object('persisted', false, 'error', 'scheduled_mission_proposal_idempotency_conflict');
    END IF;

    UPDATE public.director_scheduled_mission_requests
       SET status = CASE WHEN v_existing.status = 'blocked' THEN 'blocked' ELSE 'proposal_ready' END,
           proposal_id = v_existing.proposal_id,
           processing_token = NULL,
           processing_lease_until = NULL,
           updated_at = clock_timestamp()
     WHERE request_id = p_request_id
       AND workspace_id = p_workspace_id;

    RETURN jsonb_build_object(
        'persisted', true, 'replayed', true,
        'proposal_id', v_existing.proposal_id, 'status', v_existing.status
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.claim_director_scheduled_mission_request(TEXT, TEXT, INTEGER)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_director_scheduled_mission_request(TEXT, TEXT, UUID)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.record_director_scheduled_mission_proposal(TEXT, TEXT, UUID, TEXT, TEXT, TEXT, JSONB)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.claim_director_scheduled_mission_request(TEXT, TEXT, INTEGER)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.release_director_scheduled_mission_request(TEXT, TEXT, UUID)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.record_director_scheduled_mission_proposal(TEXT, TEXT, UUID, TEXT, TEXT, TEXT, JSONB)
    TO service_role;

COMMENT ON TABLE public.director_scheduled_mission_proposals IS
    'Tenant-scoped advisory proposals created from scheduled requests. Records require human review and grant no mission or external-action authority.';

COMMIT;
