-- V71.21 — dedicated Vault-backed Director signing-key access.
-- The LOGIN role and its password are provisioned out-of-band. The password
-- is stored in Supabase Vault and is never embedded in repository migrations.
-- This migration grants the role exactly one fixed-key retrieval function.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kdo_director_signer') THEN
    RAISE EXCEPTION 'kdo_director_signer must be provisioned before this migration';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_roles
     WHERE rolname = 'kdo_director_signer'
       AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
            OR rolbypassrls OR rolinherit OR NOT rolcanlogin)
  ) THEN
    RAISE EXCEPTION 'kdo_director_signer has unsafe role attributes';
  END IF;
  IF EXISTS (
    SELECT 1 FROM pg_auth_members m
    JOIN pg_roles member ON member.oid = m.member
    WHERE member.rolname = 'kdo_director_signer'
  ) THEN
    RAISE EXCEPTION 'kdo_director_signer must not inherit another role';
  END IF;
END
$$;

CREATE OR REPLACE FUNCTION public.kdo_director_signing_key(p_key_id text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, vault, public
AS $function$
DECLARE
  v_secret text;
BEGIN
  IF session_user <> 'kdo_director_signer' THEN
    RAISE EXCEPTION 'signer_role_required';
  END IF;
  IF p_key_id <> 'kdo-director-workload-v1' THEN
    RAISE EXCEPTION 'unknown_director_signing_key';
  END IF;
  SELECT decrypted_secret INTO v_secret
    FROM vault.decrypted_secrets
   WHERE name = 'kdo-director-workload-ed25519-v1';
  IF v_secret IS NULL OR length(v_secret) < 40 THEN
    RAISE EXCEPTION 'director_signing_key_unavailable';
  END IF;
  RETURN v_secret;
END
$function$;

REVOKE ALL ON FUNCTION public.kdo_director_signing_key(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.kdo_director_signing_key(text) TO kdo_director_signer;
REVOKE ALL ON SCHEMA vault FROM kdo_director_signer;
GRANT USAGE ON SCHEMA public TO kdo_director_signer;
COMMENT ON FUNCTION public.kdo_director_signing_key(text) IS
  'Returns only the named Director Ed25519 workload signing key to the dedicated signer-only database login.';
