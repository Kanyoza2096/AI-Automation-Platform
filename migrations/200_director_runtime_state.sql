-- Durable Director runtime state for operator-controlled control-plane settings.
-- Values are internal service state and never grant execution authority.

CREATE TABLE IF NOT EXISTS public.director_runtime_state (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_by  TEXT NOT NULL DEFAULT '',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE public.director_runtime_state ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.director_runtime_state FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.director_runtime_state TO service_role;
