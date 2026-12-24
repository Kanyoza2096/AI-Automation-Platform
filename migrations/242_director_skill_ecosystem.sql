-- Migration 242: Director Dynamic Skill Ecosystem (additive, workspace-scoped).
--
-- This migration adds durable skill versions, audit events, plans, executions
-- and outcomes. It does not alter any existing object and it does not grant
-- execution or publishing authority. Every write goes through a SECURITY
-- DEFINER RPC with workspace/mission scope checks. RLS is enabled and direct
-- table access is revoked from PUBLIC, anon, authenticated and service_role, so
-- the audited RPCs are the only path (same isolation as migrations 234/240).
--
-- Rollback (only before skill history is relied upon):
--   DROP FUNCTION IF EXISTS public.list_director_skill_outcomes(TEXT,INTEGER);
--   DROP FUNCTION IF EXISTS public.record_director_skill_outcomes(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.list_director_skill_executions(TEXT,TEXT,INTEGER);
--   DROP FUNCTION IF EXISTS public.get_director_skill_execution(TEXT,TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.record_director_skill_execution(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.get_director_skill_plan(TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.record_director_skill_plan(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.append_director_skill_audit_event(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.get_director_skill_version(TEXT,TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.list_director_skill_versions(TEXT);
--   DROP FUNCTION IF EXISTS public.transition_director_skill_version(TEXT,TEXT,TEXT,TEXT,TEXT,TEXT,TEXT);
--   DROP FUNCTION IF EXISTS public.record_director_skill_version(JSONB,TEXT);
--   DROP FUNCTION IF EXISTS public.director_skill_assert_mission_scope(TEXT,TEXT);
--   DROP TRIGGER IF EXISTS director_skill_version_immutable ON public.director_skill_versions;
--   DROP FUNCTION IF EXISTS public.director_skill_version_immutable();
--   DROP TABLE IF EXISTS public.director_skill_outcomes;
--   DROP TABLE IF EXISTS public.director_skill_executions;
--   DROP TABLE IF EXISTS public.director_skill_plans;
--   DROP TABLE IF EXISTS public.director_skill_audit_events;
--   DROP TABLE IF EXISTS public.director_skill_versions;

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_skill_versions (
    skill_id TEXT NOT NULL CHECK (skill_id ~ '^[a-z][a-z0-9_.-]{2,127}$'),
    version TEXT NOT NULL CHECK (version ~ '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'),
    workspace_id TEXT NOT NULL DEFAULT '' CHECK (workspace_id = '' OR length(workspace_id) BETWEEN 1 AND 128),
    lifecycle TEXT NOT NULL CHECK (lifecycle IN ('DRAFT', 'VALIDATED', 'ACTIVE', 'DEPRECATED', 'DISABLED')),
    capability TEXT NOT NULL CHECK (length(capability) BETWEEN 1 AND 128),
    trust_level TEXT NOT NULL CHECK (trust_level IN ('builtin', 'tenant_verified', 'unverified', 'third_party')),
    engine_id TEXT NOT NULL CHECK (length(engine_id) BETWEEN 1 AND 128),
    fingerprint TEXT NOT NULL CHECK (fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (skill_id, version, workspace_id)
);

CREATE INDEX IF NOT EXISTS director_skill_versions_workspace_capability
    ON public.director_skill_versions (workspace_id, capability, lifecycle);

CREATE TABLE IF NOT EXISTS public.director_skill_audit_events (
    event_id TEXT PRIMARY KEY CHECK (length(event_id) BETWEEN 1 AND 160),
    skill_id TEXT NOT NULL,
    version TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL CHECK (action IN ('register', 'transition', 'plan', 'execute', 'outcome')),
    actor_id TEXT NOT NULL CHECK (length(actor_id) BETWEEN 1 AND 128),
    reason TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 1000),
    detail JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS director_skill_audit_workspace_timeline
    ON public.director_skill_audit_events (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_skill_plans (
    plan_id TEXT PRIMARY KEY CHECK (length(plan_id) BETWEEN 1 AND 160),
    mission_id TEXT NOT NULL CHECK (length(mission_id) BETWEEN 1 AND 128),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    status TEXT NOT NULL CHECK (status IN ('READY', 'PARTIAL', 'BLOCKED', 'UNSUPPORTED')),
    fingerprint TEXT NOT NULL CHECK (fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX IF NOT EXISTS director_skill_plans_workspace_plan
    ON public.director_skill_plans (workspace_id, plan_id);

CREATE INDEX IF NOT EXISTS director_skill_plans_workspace_timeline
    ON public.director_skill_plans (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_skill_executions (
    execution_id TEXT PRIMARY KEY CHECK (length(execution_id) BETWEEN 1 AND 160),
    plan_id TEXT NOT NULL CHECK (length(plan_id) BETWEEN 1 AND 160),
    mission_id TEXT NOT NULL CHECK (length(mission_id) BETWEEN 1 AND 128),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 160),
    status TEXT NOT NULL CHECK (status IN ('completed', 'partial', 'failed', 'blocked', 'cancelled', 'outcome_unknown')),
    plan_fingerprint TEXT NOT NULL CHECK (plan_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX IF NOT EXISTS director_skill_executions_idempotent
    ON public.director_skill_executions (workspace_id, plan_id, idempotency_key);

CREATE INDEX IF NOT EXISTS director_skill_executions_workspace_timeline
    ON public.director_skill_executions (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.director_skill_outcomes (
    outcome_id TEXT PRIMARY KEY CHECK (length(outcome_id) BETWEEN 1 AND 160),
    workspace_id TEXT NOT NULL CHECK (length(workspace_id) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(mission_id) BETWEEN 1 AND 128),
    plan_id TEXT NOT NULL CHECK (length(plan_id) BETWEEN 1 AND 160),
    execution_id TEXT NOT NULL CHECK (length(execution_id) BETWEEN 1 AND 160),
    capability TEXT NOT NULL CHECK (length(capability) BETWEEN 1 AND 128),
    skill_id TEXT NOT NULL CHECK (length(skill_id) BETWEEN 1 AND 128),
    skill_version TEXT NOT NULL CHECK (length(skill_version) BETWEEN 1 AND 32),
    status TEXT NOT NULL CHECK (status IN ('completed', 'partial', 'failed', 'blocked', 'cancelled', 'outcome_unknown')),
    value DOUBLE PRECISION NOT NULL CHECK (value >= 0.0 AND value <= 1.0),
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_refs) = 'array'),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS director_skill_outcomes_workspace_capability
    ON public.director_skill_outcomes (workspace_id, capability, created_at DESC);

-- Referential integrity for lineage. These are added with NOT VALID so an
-- environment that already created the tables can adopt them without a full
-- table scan, while every new row is still checked. An outcome must reference a
-- real execution, which must reference a real plan; the RPCs below additionally
-- enforce workspace and mission consistency because the FKs are single-column.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'director_skill_executions_plan_fk'
    ) THEN
        ALTER TABLE public.director_skill_executions
            ADD CONSTRAINT director_skill_executions_plan_fk
            FOREIGN KEY (plan_id) REFERENCES public.director_skill_plans (plan_id) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'director_skill_outcomes_plan_fk'
    ) THEN
        ALTER TABLE public.director_skill_outcomes
            ADD CONSTRAINT director_skill_outcomes_plan_fk
            FOREIGN KEY (plan_id) REFERENCES public.director_skill_plans (plan_id) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'director_skill_outcomes_execution_fk'
    ) THEN
        ALTER TABLE public.director_skill_outcomes
            ADD CONSTRAINT director_skill_outcomes_execution_fk
            FOREIGN KEY (execution_id) REFERENCES public.director_skill_executions (execution_id) NOT VALID;
    END IF;
END;
$$;

-- Direct table access is denied to every API role, including service_role, so
-- the audited RPCs above are the only write path. RLS is defence in depth: the
-- owner still bypasses it, and only SECURITY DEFINER functions run as the owner.
-- Without this, Supabase default privileges leave service_role with full DML on
-- these tables, which would allow writing a version or plan without an audit
-- event and flipping lifecycle outside the transition RPC. Matches migrations
-- 234 and 240.
ALTER TABLE public.director_skill_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_skill_audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_skill_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_skill_executions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_skill_outcomes ENABLE ROW LEVEL SECURITY;

-- A published version is immutable. Only the lifecycle field may change, and
-- only through the transition RPC. Content and fingerprint changes are rejected.
CREATE OR REPLACE FUNCTION public.director_skill_version_immutable()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.fingerprint <> OLD.fingerprint THEN
        RAISE EXCEPTION 'skill_version_immutable_conflict';
    END IF;
    IF (NEW.payload - 'lifecycle') <> (OLD.payload - 'lifecycle') THEN
        RAISE EXCEPTION 'skill_version_immutable_conflict';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS director_skill_version_immutable ON public.director_skill_versions;
CREATE TRIGGER director_skill_version_immutable
    BEFORE UPDATE ON public.director_skill_versions
    FOR EACH ROW EXECUTE FUNCTION public.director_skill_version_immutable();

CREATE OR REPLACE FUNCTION public.director_skill_assert_mission_scope(
    p_mission_id TEXT,
    p_workspace_id TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_workspace TEXT;
BEGIN
    IF p_mission_id IS NULL OR length(p_mission_id) = 0 THEN
        RAISE EXCEPTION 'skill_mission_id_required';
    END IF;
    IF p_workspace_id IS NULL OR length(p_workspace_id) = 0 THEN
        RAISE EXCEPTION 'skill_workspace_required';
    END IF;
    IF to_regclass('public.director_missions') IS NULL THEN
        RAISE EXCEPTION 'skill_mission_scope_unavailable';
    END IF;
    EXECUTE 'SELECT workspace_id FROM public.director_missions WHERE mission_id = $1'
        INTO v_workspace USING p_mission_id;
    IF v_workspace IS NULL OR v_workspace <> p_workspace_id THEN
        RAISE EXCEPTION 'skill_mission_workspace_mismatch';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION public.record_director_skill_version(
    p_payload JSONB,
    p_actor_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_skill_id TEXT := p_payload->>'skill_id';
    v_version TEXT := p_payload->>'version';
    v_workspace TEXT := COALESCE(p_payload->>'workspace_id', '');
    v_lifecycle TEXT := p_payload->>'lifecycle';
    v_fingerprint TEXT := p_payload->>'fingerprint';
    v_existing TEXT;
BEGIN
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' THEN
        RAISE EXCEPTION 'skill_payload_invalid';
    END IF;
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    IF v_skill_id IS NULL OR v_skill_id !~ '^[a-z][a-z0-9_.-]{2,127}$' THEN
        RAISE EXCEPTION 'skill_id_invalid';
    END IF;
    IF v_version IS NULL OR v_version !~ '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' THEN
        RAISE EXCEPTION 'skill_version_invalid';
    END IF;
    IF v_fingerprint IS NULL OR v_fingerprint !~ '^sha256:[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'skill_fingerprint_invalid';
    END IF;
    IF v_lifecycle IS NULL OR v_lifecycle NOT IN ('DRAFT', 'VALIDATED', 'ACTIVE', 'DEPRECATED', 'DISABLED') THEN
        RAISE EXCEPTION 'skill_lifecycle_invalid';
    END IF;
    -- A missing workspace key must never silently become a global skill, and a
    -- tenant-trust version must never be global: a global row is visible to every
    -- workspace, so either case would leak a tenant skill across tenants.
    IF NOT (p_payload ? 'workspace_id') THEN
        RAISE EXCEPTION 'skill_workspace_id_required';
    END IF;
    IF COALESCE(p_payload->>'trust_level', '') <> 'builtin' AND v_workspace = '' THEN
        RAISE EXCEPTION 'skill_workspace_required';
    END IF;
    IF length(v_workspace) > 128 THEN
        RAISE EXCEPTION 'skill_workspace_invalid';
    END IF;

    INSERT INTO public.director_skill_versions (
        skill_id, version, workspace_id, lifecycle, capability, trust_level, engine_id, fingerprint, payload
    ) VALUES (
        v_skill_id,
        v_version,
        v_workspace,
        v_lifecycle,
        p_payload->>'capability',
        p_payload->>'trust_level',
        p_payload#>>'{binding,engine_id}',
        v_fingerprint,
        p_payload
    )
    ON CONFLICT (skill_id, version, workspace_id) DO NOTHING;

    SELECT fingerprint INTO v_existing
    FROM public.director_skill_versions
    WHERE skill_id = v_skill_id AND version = v_version AND workspace_id = v_workspace;

    IF v_existing IS NULL OR v_existing <> v_fingerprint THEN
        RAISE EXCEPTION 'skill_version_immutable_conflict';
    END IF;

    INSERT INTO public.director_skill_audit_events (
        event_id, skill_id, version, workspace_id, action, actor_id, reason, detail
    ) VALUES (
        'skill-event:' || md5(v_skill_id || '|' || v_version || '|' || v_workspace || '|register|' || p_actor_id || '|' || v_fingerprint),
        v_skill_id,
        v_version,
        v_workspace,
        'register',
        p_actor_id,
        'initial_registration',
        jsonb_build_object('fingerprint', v_fingerprint)
    )
    ON CONFLICT (event_id) DO NOTHING;

    RETURN p_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.transition_director_skill_version(
    p_skill_id TEXT,
    p_version TEXT,
    p_workspace_id TEXT,
    p_target TEXT,
    p_from_state TEXT,
    p_actor_id TEXT,
    p_reason TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_workspace TEXT := COALESCE(p_workspace_id, '');
    v_from TEXT;
    v_payload JSONB;
BEGIN
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    IF p_target NOT IN ('DRAFT', 'VALIDATED', 'ACTIVE', 'DEPRECATED', 'DISABLED') THEN
        RAISE EXCEPTION 'skill_target_invalid';
    END IF;
    SELECT lifecycle, payload INTO v_from, v_payload
    FROM public.director_skill_versions
    WHERE skill_id = p_skill_id AND version = p_version AND workspace_id = v_workspace
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'skill_version_not_found';
    END IF;
    IF v_from <> p_from_state THEN
        RAISE EXCEPTION 'skill_transition_state_mismatch';
    END IF;
    UPDATE public.director_skill_versions
    SET lifecycle = p_target,
        payload = jsonb_set(payload, '{lifecycle}', to_jsonb(p_target), true),
        updated_at = clock_timestamp()
    WHERE skill_id = p_skill_id AND version = p_version AND workspace_id = v_workspace;
    INSERT INTO public.director_skill_audit_events (
        event_id, skill_id, version, workspace_id, action, actor_id, reason, detail
    ) VALUES (
        'skill-event:' || md5(p_skill_id || '|' || p_version || '|' || v_workspace || '|transition|' || p_actor_id || '|' || p_target || '|' || clock_timestamp()::text),
        p_skill_id,
        p_version,
        v_workspace,
        'transition',
        p_actor_id,
        COALESCE(p_reason, ''),
        jsonb_build_object('from', v_from, 'to', p_target)
    )
    ON CONFLICT (event_id) DO NOTHING;
    RETURN jsonb_set(v_payload, '{lifecycle}', to_jsonb(p_target), true);
END;
$$;

CREATE OR REPLACE FUNCTION public.list_director_skill_versions(p_workspace_id TEXT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_workspace TEXT := COALESCE(p_workspace_id, '');
    v_result JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(payload ORDER BY skill_id, version), '[]'::jsonb)
    INTO v_result
    FROM public.director_skill_versions
    WHERE workspace_id = v_workspace OR workspace_id = '';
    RETURN v_result;
END;
$$;

CREATE OR REPLACE FUNCTION public.get_director_skill_version(
    p_skill_id TEXT,
    p_version TEXT,
    p_workspace_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_workspace TEXT := COALESCE(p_workspace_id, '');
    v_payload JSONB;
BEGIN
    SELECT payload INTO v_payload
    FROM public.director_skill_versions
    WHERE skill_id = p_skill_id AND version = p_version
      AND (workspace_id = v_workspace OR workspace_id = '')
    ORDER BY CASE WHEN workspace_id = v_workspace THEN 0 ELSE 1 END
    LIMIT 1;
    RETURN v_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.append_director_skill_audit_event(
    p_payload JSONB,
    p_actor_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_event_id TEXT := COALESCE(p_payload->>'event_id', 'skill-event:' || md5(p_payload::text));
BEGIN
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' THEN
        RAISE EXCEPTION 'skill_audit_payload_invalid';
    END IF;
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    INSERT INTO public.director_skill_audit_events (
        event_id, skill_id, version, workspace_id, action, actor_id, reason, detail
    ) VALUES (
        v_event_id,
        COALESCE(p_payload->>'skill_id', ''),
        COALESCE(p_payload->>'version', ''),
        COALESCE(p_payload->>'workspace_id', ''),
        COALESCE(p_payload->>'action', 'register'),
        p_actor_id,
        COALESCE(p_payload->>'reason', ''),
        COALESCE(p_payload->'detail', '{}'::jsonb)
    )
    ON CONFLICT (event_id) DO NOTHING;
    RETURN p_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.record_director_skill_plan(
    p_payload JSONB,
    p_actor_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_plan_id TEXT := p_payload->>'plan_id';
    v_mission_id TEXT := p_payload->>'mission_id';
    v_workspace TEXT := p_payload->>'workspace_id';
    v_status TEXT := p_payload->>'status';
    v_fingerprint TEXT := p_payload->>'fingerprint';
    v_existing TEXT;
BEGIN
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' THEN
        RAISE EXCEPTION 'skill_plan_payload_invalid';
    END IF;
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    IF v_fingerprint IS NULL OR v_fingerprint !~ '^sha256:[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'skill_plan_fingerprint_invalid';
    END IF;
    PERFORM public.director_skill_assert_mission_scope(v_mission_id, v_workspace);
    INSERT INTO public.director_skill_plans (plan_id, mission_id, workspace_id, status, fingerprint, payload)
    VALUES (v_plan_id, v_mission_id, v_workspace, v_status, v_fingerprint, p_payload)
    ON CONFLICT (workspace_id, plan_id) DO NOTHING;
    SELECT fingerprint INTO v_existing
    FROM public.director_skill_plans
    WHERE plan_id = v_plan_id AND workspace_id = v_workspace;
    IF v_existing IS NULL OR v_existing <> v_fingerprint THEN
        RAISE EXCEPTION 'skill_plan_immutable_conflict';
    END IF;
    INSERT INTO public.director_skill_audit_events (
        event_id, skill_id, version, workspace_id, action, actor_id, reason, detail
    ) VALUES (
        'skill-event:' || md5(v_plan_id || '|plan|' || p_actor_id || '|' || v_fingerprint),
        'plan', '', v_workspace, 'plan', p_actor_id, 'skill_plan_recorded',
        jsonb_build_object('plan_id', v_plan_id, 'status', v_status)
    )
    ON CONFLICT (event_id) DO NOTHING;
    RETURN p_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.get_director_skill_plan(
    p_plan_id TEXT,
    p_workspace_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_payload JSONB;
BEGIN
    SELECT payload INTO v_payload
    FROM public.director_skill_plans
    WHERE plan_id = p_plan_id AND workspace_id = p_workspace_id;
    RETURN v_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.record_director_skill_execution(
    p_payload JSONB,
    p_actor_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_execution_id TEXT := p_payload->>'execution_id';
    v_plan_id TEXT := p_payload->>'plan_id';
    v_mission_id TEXT := p_payload->>'mission_id';
    v_workspace TEXT := p_payload->>'workspace_id';
    v_key TEXT := p_payload->>'idempotency_key';
    v_status TEXT := p_payload->>'status';
    v_plan_fingerprint TEXT := p_payload->>'plan_fingerprint';
    v_plan_mission TEXT;
    v_existing JSONB;
BEGIN
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' THEN
        RAISE EXCEPTION 'skill_execution_payload_invalid';
    END IF;
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    IF v_execution_id IS NULL OR v_plan_id IS NULL THEN
        RAISE EXCEPTION 'skill_execution_identity_required';
    END IF;
    IF v_plan_fingerprint IS NULL OR v_plan_fingerprint !~ '^sha256:[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'skill_execution_fingerprint_invalid';
    END IF;
    PERFORM public.director_skill_assert_mission_scope(v_mission_id, v_workspace);
    -- An execution is evidence about a specific plan. It must bind to a real
    -- workspace-scoped plan for the same mission, not an invented plan id.
    SELECT mission_id INTO v_plan_mission
    FROM public.director_skill_plans
    WHERE plan_id = v_plan_id AND workspace_id = v_workspace;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'skill_execution_plan_not_found';
    END IF;
    IF v_plan_mission <> v_mission_id THEN
        RAISE EXCEPTION 'skill_execution_mission_mismatch';
    END IF;
    INSERT INTO public.director_skill_executions (
        execution_id, plan_id, mission_id, workspace_id, idempotency_key, status, plan_fingerprint, payload
    ) VALUES (
        v_execution_id, v_plan_id, v_mission_id, v_workspace, v_key, v_status, v_plan_fingerprint, p_payload
    )
    ON CONFLICT (workspace_id, plan_id, idempotency_key) DO NOTHING;
    SELECT payload INTO v_existing
    FROM public.director_skill_executions
    WHERE workspace_id = v_workspace AND plan_id = v_plan_id AND idempotency_key = v_key;
    IF v_existing IS NULL THEN
        RAISE EXCEPTION 'skill_execution_persistence_failed';
    END IF;
    -- A replay returns the original record, but only if it is the same plan
    -- build. A different fingerprint under the same key is a conflict.
    IF v_existing->>'plan_fingerprint' <> v_plan_fingerprint
       OR v_existing->>'execution_id' <> v_execution_id THEN
        RAISE EXCEPTION 'skill_execution_immutable_conflict';
    END IF;
    INSERT INTO public.director_skill_audit_events (
        event_id, skill_id, version, workspace_id, action, actor_id, reason, detail
    ) VALUES (
        'skill-event:' || md5(v_execution_id || '|execute|' || p_actor_id),
        'execution', '', v_workspace, 'execute', p_actor_id, 'skill_execution_recorded',
        jsonb_build_object('plan_id', v_plan_id, 'status', v_status)
    )
    ON CONFLICT (event_id) DO NOTHING;
    RETURN v_existing;
END;
$$;

CREATE OR REPLACE FUNCTION public.get_director_skill_execution(
    p_workspace_id TEXT,
    p_plan_id TEXT,
    p_idempotency_key TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_payload JSONB;
BEGIN
    SELECT payload INTO v_payload
    FROM public.director_skill_executions
    WHERE workspace_id = p_workspace_id AND plan_id = p_plan_id AND idempotency_key = p_idempotency_key;
    RETURN v_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.list_director_skill_executions(
    p_workspace_id TEXT,
    p_plan_id TEXT,
    p_limit INTEGER
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_limit INTEGER := LEAST(GREATEST(COALESCE(p_limit, 100), 1), 500);
    v_result JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(payload ORDER BY created_at DESC), '[]'::jsonb)
    INTO v_result
    FROM (
        SELECT payload, created_at
        FROM public.director_skill_executions
        WHERE workspace_id = p_workspace_id AND plan_id = p_plan_id
        ORDER BY created_at DESC
        LIMIT v_limit
    ) AS recent;
    RETURN v_result;
END;
$$;

CREATE OR REPLACE FUNCTION public.record_director_skill_outcomes(
    p_payload JSONB,
    p_actor_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_item JSONB;
    v_normalized JSONB;
    v_plan_mission TEXT;
    v_exec_plan TEXT;
    v_exec_mission TEXT;
    v_exec_status TEXT;
    v_existing JSONB;
BEGIN
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'array' THEN
        RAISE EXCEPTION 'skill_outcomes_payload_invalid';
    END IF;
    IF p_actor_id IS NULL OR length(p_actor_id) = 0 THEN
        RAISE EXCEPTION 'skill_actor_required';
    END IF;
    FOR v_item IN SELECT * FROM jsonb_array_elements(p_payload)
    LOOP
        PERFORM public.director_skill_assert_mission_scope(
            v_item->>'mission_id', v_item->>'workspace_id'
        );
        -- Outcomes are lineage about a real plan and a real execution. Reject
        -- invented ids instead of accepting a plausible-looking payload.
        SELECT mission_id INTO v_plan_mission
        FROM public.director_skill_plans
        WHERE plan_id = v_item->>'plan_id' AND workspace_id = v_item->>'workspace_id';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'skill_outcome_plan_not_found';
        END IF;
        IF v_plan_mission <> v_item->>'mission_id' THEN
            RAISE EXCEPTION 'skill_outcome_mission_mismatch';
        END IF;
        SELECT plan_id, mission_id, status
        INTO v_exec_plan, v_exec_mission, v_exec_status
        FROM public.director_skill_executions
        WHERE execution_id = v_item->>'execution_id'
          AND workspace_id = v_item->>'workspace_id';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'skill_outcome_execution_not_found';
        END IF;
        IF v_exec_plan <> v_item->>'plan_id'
           OR v_exec_mission <> v_item->>'mission_id'
           OR v_exec_status <> v_item->>'status' THEN
            RAISE EXCEPTION 'skill_outcome_execution_binding_mismatch';
        END IF;
        -- An outcome is advisory evidence, never verification and never
        -- publish authority. Refuse a payload that claims otherwise, then
        -- normalise the stored payload so the invariant is explicit.
        IF COALESCE((v_item->>'advisory_only')::BOOLEAN, TRUE) IS NOT TRUE THEN
            RAISE EXCEPTION 'skill_outcome_authority_contract_invalid';
        END IF;
        IF COALESCE((v_item->>'verified')::BOOLEAN, FALSE) IS NOT FALSE THEN
            RAISE EXCEPTION 'skill_outcome_authority_contract_invalid';
        END IF;
        IF COALESCE((v_item->>'grants_publish_authority')::BOOLEAN, FALSE) IS NOT FALSE THEN
            RAISE EXCEPTION 'skill_outcome_authority_contract_invalid';
        END IF;
        IF v_item ? 'admissible_for_ooda'
           AND COALESCE((v_item->>'admissible_for_ooda')::BOOLEAN, FALSE) IS NOT FALSE THEN
            RAISE EXCEPTION 'skill_outcome_authority_contract_invalid';
        END IF;
        v_normalized := jsonb_set(
            jsonb_set(
                jsonb_set(v_item, '{advisory_only}', 'true'::jsonb, TRUE),
                '{verified}', 'false'::jsonb, TRUE
            ),
            '{grants_publish_authority}', 'false'::jsonb, TRUE
        );
        v_normalized := jsonb_set(
            v_normalized, '{admissible_for_ooda}', 'false'::jsonb, TRUE
        );
        INSERT INTO public.director_skill_outcomes (
            outcome_id, workspace_id, mission_id, plan_id, execution_id,
            capability, skill_id, skill_version, status, value, evidence_refs, payload
        ) VALUES (
            v_normalized->>'outcome_id',
            v_normalized->>'workspace_id',
            v_normalized->>'mission_id',
            v_normalized->>'plan_id',
            v_normalized->>'execution_id',
            v_normalized->>'capability',
            v_normalized->>'skill_id',
            v_normalized->>'skill_version',
            v_normalized->>'status',
            (v_normalized->>'value')::DOUBLE PRECISION,
            COALESCE(v_normalized->'evidence_refs', '[]'::jsonb),
            v_normalized
        )
        ON CONFLICT (outcome_id) DO NOTHING;
        -- A replay is a no-op only when it is the same lineage. Reusing an
        -- outcome id for a different plan/execution is a conflict, not a
        -- silent success.
        SELECT payload INTO v_existing
        FROM public.director_skill_outcomes
        WHERE outcome_id = v_normalized->>'outcome_id';
        IF v_existing IS NULL THEN
            RAISE EXCEPTION 'skill_outcome_persistence_failed';
        END IF;
        IF v_existing->>'plan_id' <> v_normalized->>'plan_id'
           OR v_existing->>'execution_id' <> v_normalized->>'execution_id'
           OR v_existing->>'status' <> v_normalized->>'status' THEN
            RAISE EXCEPTION 'skill_outcome_immutable_conflict';
        END IF;
    END LOOP;
    RETURN p_payload;
END;
$$;

CREATE OR REPLACE FUNCTION public.list_director_skill_outcomes(
    p_workspace_id TEXT,
    p_limit INTEGER
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_limit INTEGER := LEAST(GREATEST(COALESCE(p_limit, 100), 1), 500);
    v_result JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(payload ORDER BY created_at DESC), '[]'::jsonb)
    INTO v_result
    FROM (
        SELECT payload, created_at
        FROM public.director_skill_outcomes
        WHERE workspace_id = p_workspace_id
        ORDER BY created_at DESC
        LIMIT v_limit
    ) AS recent;
    RETURN v_result;
END;
$$;

REVOKE ALL ON TABLE public.director_skill_versions FROM PUBLIC;
REVOKE ALL ON TABLE public.director_skill_audit_events FROM PUBLIC;
REVOKE ALL ON TABLE public.director_skill_plans FROM PUBLIC;
REVOKE ALL ON TABLE public.director_skill_executions FROM PUBLIC;
REVOKE ALL ON TABLE public.director_skill_outcomes FROM PUBLIC;

-- Functions are executable by PUBLIC by default in PostgreSQL. Remove that
-- default before granting the narrow service-role surface.
REVOKE ALL ON FUNCTION public.director_skill_version_immutable() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.director_skill_assert_mission_scope(TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.record_director_skill_version(JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.transition_director_skill_version(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.list_director_skill_versions(TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.get_director_skill_version(TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.append_director_skill_audit_event(JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.record_director_skill_plan(JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.get_director_skill_plan(TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.record_director_skill_execution(JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.get_director_skill_execution(TEXT, TEXT, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.list_director_skill_executions(TEXT, TEXT, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.record_director_skill_outcomes(JSONB, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.list_director_skill_outcomes(TEXT, INTEGER) FROM PUBLIC;

DO $$
DECLARE
    v_sig TEXT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_versions FROM anon';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_audit_events FROM anon';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_plans FROM anon';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_executions FROM anon';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_outcomes FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_versions FROM authenticated';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_audit_events FROM authenticated';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_plans FROM authenticated';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_executions FROM authenticated';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_outcomes FROM authenticated';
    END IF;
    -- service_role keeps EXECUTE on the RPCs below and no table privilege, so a
    -- caller cannot bypass the audit trail or the lifecycle transition RPC.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_versions FROM service_role';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_audit_events FROM service_role';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_plans FROM service_role';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_executions FROM service_role';
        EXECUTE 'REVOKE ALL ON TABLE public.director_skill_outcomes FROM service_role';
    END IF;
    FOR v_sig IN
        SELECT p.oid::regprocedure::text
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname IN (
              'director_skill_version_immutable',
              'director_skill_assert_mission_scope',
              'record_director_skill_version',
              'transition_director_skill_version',
              'list_director_skill_versions',
              'get_director_skill_version',
              'append_director_skill_audit_event',
              'record_director_skill_plan',
              'get_director_skill_plan',
              'record_director_skill_execution',
              'get_director_skill_execution',
              'list_director_skill_executions',
              'record_director_skill_outcomes',
              'list_director_skill_outcomes'
          )
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM anon', v_sig);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM authenticated', v_sig);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.record_director_skill_version(JSONB, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.transition_director_skill_version(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.list_director_skill_versions(TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.get_director_skill_version(TEXT, TEXT, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.append_director_skill_audit_event(JSONB, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.record_director_skill_plan(JSONB, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.get_director_skill_plan(TEXT, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.record_director_skill_execution(JSONB, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.get_director_skill_execution(TEXT, TEXT, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.list_director_skill_executions(TEXT, TEXT, INTEGER) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.record_director_skill_outcomes(JSONB, TEXT) TO service_role';
        EXECUTE 'GRANT EXECUTE ON FUNCTION public.list_director_skill_outcomes(TEXT, INTEGER) TO service_role';
    END IF;
END;
$$;

COMMIT;
