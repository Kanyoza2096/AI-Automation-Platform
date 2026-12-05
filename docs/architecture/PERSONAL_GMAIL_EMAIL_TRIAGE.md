# Personal Gmail Email Triage — KDO Native Engine

**Status:** Initial read-only implementation; live Google OAuth/provider certification is not yet complete.

## Purpose

Personal Email Triage is a native KDO capability, not a separate service or repository. It reuses the backend's authenticated request boundary, credential vault, Supabase service client, shared LLM gateway and Command Center navigation.

The first release supports multiple Gmail accounts connected by one authenticated human KDO owner. Account credentials, mailbox messages and triage history are partitioned by the authenticated owner and individual Google account.

## Initial operating boundary

- The operator explicitly connects each Gmail account through Google OAuth.
- OAuth state is random, hashed before storage, expires after ten minutes and is consumed once by a database function.
- The requested Google scopes are OpenID, email identity and Gmail read-only.
- Access and refresh tokens are encrypted with the existing KDO CredentialVault. Linking is refused when Fernet encryption is unavailable.
- The API accepts only a validated human Supabase-JWT identity with the configured platform super-admin role. Workspace tokens, service tokens and species identities cannot access personal mail.
- The operator explicitly starts each triage cycle. It reads at most 20 unread inbox messages per account and classifies only messages not already in the owner's triage ledger.
- Email bodies are transient classifier input. They are never written to the triage ledger or returned to the browser.
- The classifier uses the shared KDO LLM gateway with its existing budget and circuit controls. Email body text is sent to whichever model provider the gateway selects for classification; it is not stored in the triage ledger. Provider-side handling follows that provider's own terms and retention policies. Malformed, failed or low-confidence classifications become NEEDS_REVIEW.
- IGNORE is a classification, not an instruction to archive or delete.
- The first release cannot send, draft, archive, delete, mark read, modify labels, notify externally, schedule itself or dispatch work.
- No ambient-supervisor hook is added. The current Persistent Director supervisor remains governed by its own default-off and observe-only boundaries.

## Backend endpoints

- Browser endpoints are exposed through a dedicated KCPG BFF at /api/v1/email-triage. KCPG requires a human platform super-admin and signs the actor/workspace context for Python; the generic proxy is not used.
- GET /api/v1/email-triage/accounts — connected account metadata only.
- POST /api/v1/email-triage/oauth/start — create an authenticated one-time OAuth state and return the Google consent URL.
- GET /api/v1/email-triage/oauth/callback — public Google redirect protected by the consumed one-time state.
- POST /api/v1/email-triage/accounts/{account_id}/triage — one bounded, read-only classification cycle.
- GET /api/v1/email-triage/entries — owner-scoped classification history.

## Required backend environment

- GOOGLE_OAUTH_CLIENT_ID
- GOOGLE_OAUTH_CLIENT_SECRET
- GOOGLE_OAUTH_REDIRECT_URI
- Existing ENCRYPTION_KEY configured for the KDO CredentialVault

Register the exact value of GOOGLE_OAUTH_REDIRECT_URI as an authorised redirect URI in the Google OAuth client. The callback path is /api/v1/email-triage/oauth/callback on the public KDO backend origin.

The schema migration is 206_personal_gmail_email_triage.sql. It must be reviewed and applied through the normal database migration process before enabling OAuth or triage. This source change does not apply it.

## Certification still required

- Configure Google OAuth consent and client credentials.
- Apply and verify migration 206 in the intended KDO database.
- Deploy the backend and verify route availability.
- Connect one test account explicitly and verify account-owner isolation.
- Run read-only classification against a small mailbox sample and inspect accuracy and cost.
- Only after separate review should any draft, notification or mailbox mutation capability be proposed.
