-- Workspace-native Director mission plan and admission receipt foundations.
-- This migration deliberately does not replace the strategic-plan admission RPC
-- or grant runtime authority. Atomic conversion is added only after the task
-- dispatch contract has a distinct non-human-gated, non-executable state.

BEGIN;

CREATE TABLE IF NOT EXISTS public.director_workspace_mission_plans (
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    plan_id TEXT NOT NULL CHECK (length(btrim(plan_id)) BETWEEN 1 AND 128),
    proposal_id TEXT NOT NULL CHECK (length(btrim(proposal_id)) BETWEEN 1 AND 128),
    request_id TEXT NOT NULL CHECK (length(btrim(request_id)) BETWEEN 1 AND 128),
    brand_id TEXT NOT NULL CHECK (length(btrim(brand_id)) BETWEEN 1 AND 128),
    schema_version TEXT NOT NULL CHECK (schema_version = 'kdo.director.workspace-mission-plan.v1'),
    objective TEXT NOT NULL CHECK (length(btrim(objective)) BETWEEN 1 AND 2000),
    plan_fingerprint TEXT NOT NULL CHECK (length(plan_fingerprint) = 64),
    plan_payload JSONB NOT NULL CHECK (
        jsonb_typeof(plan_payload) = 'object'
        AND plan_payload->>'workspace_id' = workspace_id
        AND plan_payload->>'proposal_id' = proposal_id
        AND plan_payload->>'request_id' = request_id
        AND plan_payload->>'brand_id' = brand_id
        AND plan_payload->>'plan_fingerprint' = plan_fingerprint
        AND plan_payload->>'execution_started' = 'false'
        AND plan_payload->>'agents_spawned' = 'false'
        AND plan_payload->>'external_actions_authorized' = 'false'
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (workspace_id, plan_id),
    UNIQUE (workspace_id, proposal_id),
    UNIQUE (workspace_id, request_id)
);

CREATE TABLE IF NOT EXISTS public.director_workspace_mission_admissions (
    workspace_id TEXT NOT NULL CHECK (length(btrim(workspace_id)) BETWEEN 1 AND 128),
    idempotency_key TEXT NOT NULL CHECK (length(btrim(idempotency_key)) BETWEEN 1 AND 128),
    plan_id TEXT NOT NULL CHECK (length(btrim(plan_id)) BETWEEN 1 AND 128),
    mission_id TEXT NOT NULL CHECK (length(btrim(mission_id)) BETWEEN 1 AND 128),
    proposal_id TEXT NOT NULL CHECK (length(btrim(proposal_id)) BETWEEN 1 AND 128),
    request_fingerprint TEXT NOT NULL CHECK (length(request_fingerprint) = 64),
    policy_revision BIGINT NOT NULL CHECK (policy_revision > 0),
    decision TEXT NOT NULL CHECK (decision IN ('auto_admit', 'approval_required')),
    approval_mode TEXT NOT NULL CHECK (approval_mode IN ('none', 'single', 'dual')),
    provenance JSONB NOT NULL CHECK (
        jsonb_typeof(provenance) = 'object'
        AND provenance->>'source' IN ('workspace_policy', 'human_approval')
    ),
    task_ids JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(task_ids) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (workspace_id, idempotency_key),
    UNIQUE (workspace_id, mission_id),
    UNIQUE (workspace_id, plan_id),
    FOREIGN KEY (workspace_id, plan_id)
        REFERENCES public.director_workspace_mission_plans(workspace_id, plan_id)
        ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS director_workspace_mission_admissions_proposal_idx
    ON public.director_workspace_mission_admissions (workspace_id, proposal_id, created_at DESC);

ALTER TABLE public.director_workspace_mission_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_workspace_mission_admissions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_workspace_mission_plans
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.director_workspace_mission_admissions
    FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.director_workspace_mission_plans TO service_role;
GRANT SELECT ON TABLE public.director_workspace_mission_admissions TO service_role;

-- Add a distinct reference for workspace-native plans/receipts. Existing
-- strategic-plan rows and their two-approval FK/trigger remain unchanged.
ALTER TABLE public.director_missions
    ADD COLUMN IF NOT EXISTS workspace_plan_id TEXT,
    ADD COLUMN IF NOT EXISTS workspace_admission_idempotency_key TEXT;

-- Replace the post-182 scope check so legacy workspace missions retain
-- their original references while new workspace-native missions use the new
-- pair. Platform recovery missions remain planless.
ALTER TABLE public.director_missions
    DROP CONSTRAINT IF EXISTS director_missions_scope_contract;
ALTER TABLE public.director_missions
    ADD CONSTRAINT director_missions_scope_contract CHECK (
        (
            scope_type = 'workspace'
            AND workspace_id IS NOT NULL
            AND (
                (plan_id IS NOT NULL AND admission_idempotency_key IS NOT NULL
                 AND workspace_plan_id IS NULL
                 AND workspace_admission_idempotency_key IS NULL)
                OR
                (plan_id IS NULL AND admission_idempotency_key IS NULL
                 AND workspace_plan_id IS NOT NULL
                 AND workspace_admission_idempotency_key IS NOT NULL)
            )
        )
        OR
        (
            scope_type = 'platform'
            AND workspace_id IS NULL
            AND plan_id IS NULL
            AND admission_idempotency_key IS NULL
            AND workspace_plan_id IS NULL
            AND workspace_admission_idempotency_key IS NULL
        )
    );


DO $$
BEGIN
    -- Migration 176 already uses this name for the legacy strategic-plan
    -- admission receipt. Preserve it under an explicit legacy name so the
    -- workspace-native FK below is actually installed.
    IF EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_missions'::regclass
           AND conname = 'director_missions_workspace_admission_fk'
    ) AND NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_missions'::regclass
           AND conname = 'director_missions_legacy_workspace_admission_fk'
    ) THEN
        ALTER TABLE public.director_missions
            RENAME CONSTRAINT director_missions_workspace_admission_fk
            TO director_missions_legacy_workspace_admission_fk;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_missions'::regclass
           AND conname = 'director_missions_workspace_plan_fk'
    ) THEN
        ALTER TABLE public.director_missions
            ADD CONSTRAINT director_missions_workspace_plan_fk
            FOREIGN KEY (workspace_id, workspace_plan_id)
            REFERENCES public.director_workspace_mission_plans(workspace_id, plan_id)
            ON DELETE RESTRICT;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_missions'::regclass
           AND conname = 'director_missions_workspace_admission_fk'
    ) THEN
        ALTER TABLE public.director_missions
            ADD CONSTRAINT director_missions_workspace_admission_fk
            FOREIGN KEY (workspace_id, workspace_admission_idempotency_key)
            REFERENCES public.director_workspace_mission_admissions(workspace_id, idempotency_key)
            ON DELETE RESTRICT;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.director_missions'::regclass
           AND conname = 'director_missions_workspace_plan_reference_contract'
    ) THEN
        ALTER TABLE public.director_missions
            ADD CONSTRAINT director_missions_workspace_plan_reference_contract CHECK (
                (
                    scope_type = 'workspace'
                    AND (
                        (workspace_plan_id IS NOT NULL
                         AND workspace_admission_idempotency_key IS NOT NULL
                         AND plan_id IS NULL
                         AND admission_idempotency_key IS NULL)
                        OR
                        (workspace_plan_id IS NULL
                         AND workspace_admission_idempotency_key IS NULL
                         AND plan_id IS NOT NULL
                         AND admission_idempotency_key IS NOT NULL)
                    )
                )
                OR
                (
                    scope_type = 'platform'
                    AND workspace_id IS NULL
                    AND workspace_plan_id IS NULL
                    AND workspace_admission_idempotency_key IS NULL
                    AND plan_id IS NULL
                    AND admission_idempotency_key IS NULL
                )
            );
    END IF;
END;
$$;

COMMENT ON TABLE public.director_workspace_mission_plans IS
    'Tenant-scoped Director mission plans derived from validated proposals; separate from platform strategic plans.';
COMMENT ON TABLE public.director_workspace_mission_admissions IS
    'Tenant-scoped policy/approval admission receipts. Admission never grants runtime or external-action authority.';
COMMENT ON COLUMN public.director_missions.workspace_plan_id IS
    'Workspace-native plan reference; mutually exclusive with platform strategic plan_id.';
COMMENT ON COLUMN public.director_missions.workspace_admission_idempotency_key IS
    'Workspace-native admission receipt reference; separate from strategic-plan approval ledger.';

COMMIT;
