-- Durable Director cognition: decision traces and outcome memory.
-- Traces are bounded audit records. Memory records feed calibration and
-- utility estimation; they contain no execution authority.

CREATE TABLE IF NOT EXISTS public.director_decision_traces (
    id          TEXT PRIMARY KEY,
    cycle_id    TEXT NOT NULL DEFAULT '',
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    timestamp   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_director_decision_traces_timestamp
    ON public.director_decision_traces (timestamp DESC);

CREATE INDEX IF NOT EXISTS idx_director_decision_traces_cycle
    ON public.director_decision_traces (cycle_id);

CREATE TABLE IF NOT EXISTS public.director_decision_memory (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL DEFAULT '',
    capability  TEXT NOT NULL DEFAULT '',
    sector      TEXT NOT NULL DEFAULT '',
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    timestamp   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_director_decision_memory_timestamp
    ON public.director_decision_memory (timestamp DESC);

CREATE INDEX IF NOT EXISTS idx_director_decision_memory_capability
    ON public.director_decision_memory (capability, sector);
