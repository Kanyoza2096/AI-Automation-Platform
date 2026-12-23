-- Local-only Supabase-compatible bootstrap for a vanilla PostgreSQL instance.
--
-- KDO's migrations are written for a Supabase project. They assume:
--   * the Supabase privilege roles (anon, authenticated, service_role, ...);
--   * an `auth` schema exposing auth.uid()/auth.jwt()/auth.role();
--   * an `extensions` schema holding pgcrypto (extensions.digest);
--   * small `storage`, `vault` and `pg_cron` surfaces.
--
-- This file recreates just enough of that surface so the migration chain can be
-- applied to a disposable local database. It is NOT a Supabase replacement and
-- must never be pointed at anything other than a throwaway local database.
-- Every stub fails closed: auth.jwt()/auth.uid() return NULL/empty unless a
-- request-scoped claim is explicitly set, and the cron/vault stubs are inert.

BEGIN;

-- ── Supabase privilege roles ───────────────────────────────────────────────
DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'authenticator',
        'supabase_admin', 'dashboard_user', 'supabase_auth_admin',
        'supabase_storage_admin'
    ]
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', r);
        END IF;
    END LOOP;
END $$;

-- ── extensions schema + pgcrypto (extensions.digest) ───────────────────────
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- Supabase keeps `extensions` on the database search_path so unqualified
-- calls like gen_random_bytes()/digest() resolve. Mirror that here.
DO $$
BEGIN
    EXECUTE format(
        'ALTER DATABASE %I SET search_path TO public, extensions, "$user"',
        current_database()
    );
END $$;

-- ── auth schema ────────────────────────────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS auth;

CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT COALESCE(
        NULLIF(current_setting('request.jwt.claims', true), '')::jsonb,
        '{}'::jsonb
    )
$$;

CREATE OR REPLACE FUNCTION auth.uid() RETURNS text
LANGUAGE sql STABLE AS $$
    -- KDO's membership tables key on TEXT user_id/workspace_id, so the local
    -- emulation returns text (real Supabase returns uuid).
    SELECT NULLIF(auth.jwt() ->> 'sub', '')
$$;

CREATE OR REPLACE FUNCTION auth.role() RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT COALESCE(auth.jwt() ->> 'role', current_user)
$$;

-- Minimal auth.users so migrations that reference it resolve. No credentials,
-- no sessions, no real identities: this database is disposable and local.
CREATE TABLE IF NOT EXISTS auth.users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS auth.identities (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid REFERENCES auth.users(id) ON DELETE CASCADE,
    provider text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- ── storage schema (storage.buckets) ───────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS storage;
CREATE TABLE IF NOT EXISTS storage.buckets (
    id text PRIMARY KEY,
    name text NOT NULL,
    public boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- ── vault schema (vault.decrypted_secrets) — inert view, never populated ───
CREATE SCHEMA IF NOT EXISTS vault;
CREATE TABLE IF NOT EXISTS vault.secrets (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text,
    secret text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE VIEW vault.decrypted_secrets AS
    SELECT id, name, NULL::text AS decrypted_secret, created_at FROM vault.secrets;

-- ── pg_cron stub (cron.schedule / cron.unschedule / cron.job) ──────────────
-- pg_cron is not available in stock postgres images. These stubs let the
-- scheduling migrations apply without arming any real background job.
CREATE SCHEMA IF NOT EXISTS cron;
CREATE TABLE IF NOT EXISTS cron.job (
    jobid bigserial PRIMARY KEY,
    schedule text NOT NULL,
    command text NOT NULL,
    nodename text NOT NULL DEFAULT 'local',
    nodeport integer NOT NULL DEFAULT 5432,
    database text NOT NULL DEFAULT current_database(),
    username text NOT NULL DEFAULT current_user,
    active boolean NOT NULL DEFAULT true,
    jobname text
);
CREATE TABLE IF NOT EXISTS cron.job_run_details (
    jobid bigint,
    runid bigserial PRIMARY KEY,
    status text,
    return_message text,
    start_time timestamptz DEFAULT now(),
    end_time timestamptz
);

CREATE OR REPLACE FUNCTION cron.schedule(p_schedule text, p_command text)
RETURNS bigint LANGUAGE sql AS $$
    INSERT INTO cron.job (schedule, command) VALUES (p_schedule, p_command)
    RETURNING jobid
$$;

CREATE OR REPLACE FUNCTION cron.schedule(p_jobname text, p_schedule text, p_command text)
RETURNS bigint LANGUAGE sql AS $$
    INSERT INTO cron.job (jobname, schedule, command) VALUES (p_jobname, p_schedule, p_command)
    RETURNING jobid
$$;

CREATE OR REPLACE FUNCTION cron.unschedule(p_jobid bigint)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM cron.job WHERE jobid = p_jobid;
END $$;

CREATE OR REPLACE FUNCTION cron.unschedule(p_jobname text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM cron.job WHERE jobname = p_jobname;
END $$;

-- ── supabase_migrations bookkeeping schema ─────────────────────────────────
CREATE SCHEMA IF NOT EXISTS supabase_migrations;

-- ── default privileges for the backend roles ───────────────────────────────
GRANT USAGE ON SCHEMA public, auth, storage TO anon, authenticated, service_role;
GRANT USAGE ON SCHEMA extensions, cron, vault TO service_role;

-- Emulate Supabase's trusted service_role: full access to the public schema and
-- RLS bypass, so the backend (which runs as service_role through PostgREST)
-- behaves as it does in production. The database is disposable and loopback.
ALTER ROLE service_role BYPASSRLS;
GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO service_role;
GRANT ALL ON ALL FUNCTIONS IN SCHEMA public TO service_role;
GRANT ALL ON ALL ROUTINES IN SCHEMA public TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT ALL ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT ALL ON SEQUENCES TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT ALL ON FUNCTIONS TO service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT ALL ON ROUTINES TO service_role;

COMMIT;
