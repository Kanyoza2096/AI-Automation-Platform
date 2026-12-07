-- Extend governed credential purposes for the dedicated Engineering Worker.
-- Existing credentials and hashes are unchanged; this only admits the narrowly
-- scoped purpose whose issuer and host checks are enforced in application code.
ALTER TABLE public.api_tokens
  DROP CONSTRAINT IF EXISTS api_tokens_credential_purpose_check;

ALTER TABLE public.api_tokens
  ADD CONSTRAINT api_tokens_credential_purpose_check
  CHECK (
    credential_purpose IN (
      'workspace_api',
      'service_integration',
      'website_connector',
      'engineering_worker'
    )
  );
