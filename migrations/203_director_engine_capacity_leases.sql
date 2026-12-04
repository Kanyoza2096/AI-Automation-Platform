BEGIN;

CREATE TABLE IF NOT EXISTS public.director_engine_capacity_policies (
    engine_id text PRIMARY KEY,
    max_concurrency integer NOT NULL CHECK (max_concurrency BETWEEN 1 AND 64),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.director_engine_capacity_leases (
    lease_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    engine_id text NOT NULL REFERENCES public.director_engine_capacity_policies(engine_id),
    scope_type text NOT NULL CHECK (scope_type IN ('workspace', 'platform')),
    workspace_id text,
    mission_id text NOT NULL,
    task_id text NOT NULL,
    attempt_id text NOT NULL,
    lease_token uuid NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'released', 'expired')),
    lease_expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    CONSTRAINT director_engine_capacity_lease_scope_guard CHECK (
        (scope_type = 'workspace' AND workspace_id IS NOT NULL AND btrim(workspace_id) <> '')
        OR (scope_type = 'platform' AND workspace_id IS NULL)
    ),
    CONSTRAINT director_engine_capacity_lease_identity_guard CHECK (
        btrim(engine_id) <> '' AND btrim(mission_id) <> '' AND
        btrim(task_id) <> '' AND btrim(attempt_id) <> ''
    ),
    CONSTRAINT director_engine_capacity_lease_attempt_unique UNIQUE (engine_id, attempt_id)
);

CREATE INDEX IF NOT EXISTS director_engine_capacity_active_expiry_idx
    ON public.director_engine_capacity_leases (engine_id, lease_expires_at)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS director_engine_capacity_scope_idx
    ON public.director_engine_capacity_leases (scope_type, workspace_id, mission_id);

ALTER TABLE public.director_engine_capacity_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_engine_capacity_leases ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_engine_capacity_policies FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_engine_capacity_leases FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.reserve_director_engine_capacity(
    p_engine_id text,
    p_scope_type text,
    p_workspace_id text,
    p_mission_id text,
    p_task_id text,
    p_attempt_id text,
    p_max_concurrency integer,
    p_lease_token uuid,
    p_lease_seconds integer
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    policy_row public.director_engine_capacity_policies%ROWTYPE;
    existing_row public.director_engine_capacity_leases%ROWTYPE;
    lease_row public.director_engine_capacity_leases%ROWTYPE;
    active_count integer;
BEGIN
    IF p_engine_id IS NULL OR btrim(p_engine_id) = ''
       OR p_mission_id IS NULL OR btrim(p_mission_id) = ''
       OR p_task_id IS NULL OR btrim(p_task_id) = ''
       OR p_attempt_id IS NULL OR btrim(p_attempt_id) = ''
       OR p_lease_token IS NULL
       OR p_max_concurrency IS NULL OR p_max_concurrency < 1 OR p_max_concurrency > 64
       OR p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 900 THEN
        RAISE EXCEPTION 'director_engine_capacity_request_invalid';
    END IF;

    IF p_scope_type IS NULL
       OR p_scope_type NOT IN ('workspace', 'platform')
       OR (p_scope_type = 'workspace' AND (p_workspace_id IS NULL OR btrim(p_workspace_id) = ''))
       OR (p_scope_type = 'platform' AND p_workspace_id IS NOT NULL) THEN
        RAISE EXCEPTION 'director_engine_capacity_scope_invalid';
    END IF;

    -- Serialize reservations per engine across all backend processes and workspaces.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('director-engine-capacity:' || p_engine_id, 0::bigint)
    );

    INSERT INTO public.director_engine_capacity_policies (engine_id, max_concurrency)
    VALUES (p_engine_id, p_max_concurrency)
    ON CONFLICT (engine_id) DO NOTHING;

    SELECT * INTO policy_row
      FROM public.director_engine_capacity_policies
     WHERE engine_id = p_engine_id
     FOR UPDATE;

    -- A rolling deploy with conflicting local caps is held until policy is
    -- explicitly reconciled; it may never silently raise shared capacity.
    IF policy_row.max_concurrency <> p_max_concurrency THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'capacity_policy_mismatch',
            'configured_max_concurrency', policy_row.max_concurrency,
            'requested_max_concurrency', p_max_concurrency
        );
    END IF;

    UPDATE public.director_engine_capacity_leases
       SET status = 'expired',
           updated_at = now()
     WHERE engine_id = p_engine_id
       AND status = 'active'
       AND lease_expires_at <= now();

    SELECT * INTO existing_row
      FROM public.director_engine_capacity_leases
     WHERE engine_id = p_engine_id
       AND attempt_id = p_attempt_id
     FOR UPDATE;

    IF FOUND THEN
        IF existing_row.status = 'active'
           AND existing_row.lease_token = p_lease_token
           AND existing_row.lease_expires_at > now() THEN
            RETURN jsonb_build_object(
                'acquired', true,
                'replayed', true,
                'lease_id', existing_row.lease_id,
                'lease_token', existing_row.lease_token,
                'lease_expires_at', existing_row.lease_expires_at
            );
        END IF;
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'attempt_already_claimed',
            'status', existing_row.status
        );
    END IF;

    SELECT count(*) INTO active_count
      FROM public.director_engine_capacity_leases
     WHERE engine_id = p_engine_id
       AND status = 'active'
       AND lease_expires_at > now();

    IF active_count >= p_max_concurrency THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'capacity_exhausted',
            'active_leases', active_count,
            'max_concurrency', p_max_concurrency
        );
    END IF;

    INSERT INTO public.director_engine_capacity_leases (
        engine_id, scope_type, workspace_id, mission_id, task_id,
        attempt_id, lease_token, status, lease_expires_at
    )
    VALUES (
        p_engine_id, p_scope_type, p_workspace_id, p_mission_id, p_task_id,
        p_attempt_id, p_lease_token, 'active',
        now() + make_interval(secs => p_lease_seconds)
    )
    RETURNING * INTO lease_row;

    RETURN jsonb_build_object(
        'acquired', true,
        'replayed', false,
        'lease_id', lease_row.lease_id,
        'lease_token', lease_row.lease_token,
        'lease_expires_at', lease_row.lease_expires_at
    );
END;
$function$;

CREATE OR REPLACE FUNCTION public.release_director_engine_capacity(
    p_lease_id uuid,
    p_lease_token uuid
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $function$
DECLARE
    affected integer;
BEGIN
    IF p_lease_id IS NULL OR p_lease_token IS NULL THEN
        RAISE EXCEPTION 'director_engine_capacity_release_identity_invalid';
    END IF;

    UPDATE public.director_engine_capacity_leases
       SET status = 'released',
           released_at = now(),
           updated_at = now()
     WHERE lease_id = p_lease_id
       AND lease_token = p_lease_token
       AND status = 'active';

    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN jsonb_build_object('released', affected = 1);
END;
$function$;

REVOKE ALL ON FUNCTION public.reserve_director_engine_capacity(
    text, text, text, text, text, text, integer, uuid, integer
) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_director_engine_capacity(uuid, uuid)
    FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.reserve_director_engine_capacity(
    text, text, text, text, text, text, integer, uuid, integer
) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_director_engine_capacity(uuid, uuid)
    TO service_role;

COMMIT;
