-- Persist verified WP-08 adaptive learning state and WP-11 OODA signals.
-- These are advisory learning artefacts only; they never grant execution authority.

CREATE TABLE IF NOT EXISTS public.director_adaptive_learning_state (
    workspace_id TEXT NOT NULL,
    learning_key TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL DEFAULT 0,
    sample_count INTEGER NOT NULL DEFAULT 0,
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, learning_key),
    CONSTRAINT director_adaptive_learning_state_scope_check
        CHECK (length(btrim(workspace_id)) > 0 AND length(btrim(learning_key)) > 0),
    CONSTRAINT director_adaptive_learning_state_value_check
        CHECK (value >= 0 AND value <= 1),
    CONSTRAINT director_adaptive_learning_state_samples_check
        CHECK (sample_count >= 0),
    CONSTRAINT director_adaptive_learning_state_confidence_check
        CHECK (confidence >= 0 AND confidence <= 1)
);

CREATE TABLE IF NOT EXISTS public.director_adaptive_learning_updates (
    workspace_id TEXT NOT NULL,
    update_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, update_id),
    CONSTRAINT director_adaptive_learning_updates_scope_check
        CHECK (length(btrim(workspace_id)) > 0 AND length(btrim(update_id)) > 0),
    CONSTRAINT director_adaptive_learning_updates_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE TABLE IF NOT EXISTS public.director_ooda_learning_signals (
    workspace_id TEXT NOT NULL,
    signal_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, signal_id),
    UNIQUE (workspace_id, cycle_id),
    CONSTRAINT director_ooda_learning_signals_scope_check
        CHECK (
            length(btrim(workspace_id)) > 0
            AND length(btrim(signal_id)) > 0
            AND length(btrim(cycle_id)) > 0
        ),
    CONSTRAINT director_ooda_learning_signals_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_director_adaptive_learning_updates_scope_time
    ON public.director_adaptive_learning_updates (workspace_id, applied_at DESC);
CREATE INDEX IF NOT EXISTS idx_director_ooda_learning_signals_scope_time
    ON public.director_ooda_learning_signals (workspace_id, recorded_at DESC);

ALTER TABLE public.director_adaptive_learning_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_adaptive_learning_updates ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.director_ooda_learning_signals ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_adaptive_learning_state
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_adaptive_learning_updates
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.director_ooda_learning_signals
    FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.director_adaptive_learning_state TO service_role;
GRANT ALL ON TABLE public.director_adaptive_learning_updates TO service_role;
GRANT ALL ON TABLE public.director_ooda_learning_signals TO service_role;

-- Deduplicate learning observations by the exact signed verification identity.
-- A sample is recorded once; a failed persistence attempt may drop a learning
-- sample, but can never inflate the sample count through retries.
CREATE TABLE IF NOT EXISTS public.director_adaptive_learning_observations (
    workspace_id    TEXT NOT NULL,
    observation_id  TEXT NOT NULL,
    mission_id      TEXT NOT NULL,
    task_id         TEXT NOT NULL,
    verification_id TEXT NOT NULL,
    payload         JSONB NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, observation_id),
    UNIQUE (workspace_id, mission_id, task_id, verification_id),
    CONSTRAINT director_adaptive_learning_observations_scope_check
        CHECK (
            length(btrim(workspace_id)) > 0
            AND length(btrim(observation_id)) > 0
            AND length(btrim(mission_id)) > 0
            AND length(btrim(task_id)) > 0
            AND length(btrim(verification_id)) > 0
        ),
    CONSTRAINT director_adaptive_learning_observations_payload_check
        CHECK (jsonb_typeof(payload) = 'object')
);

ALTER TABLE public.director_adaptive_learning_observations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.director_adaptive_learning_observations
    FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_adaptive_learning_observations TO service_role;

