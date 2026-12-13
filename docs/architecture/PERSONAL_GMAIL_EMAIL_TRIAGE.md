# Personal Gmail Triage and Safe Cleanup — KDO Native Engine

**Status:** Cleanup implementation is under review on a feature branch. It is not merged, migrated, deployed, or connected to a live Gmail account. No mailbox has been changed.

## Purpose

Personal Email Triage is a native KDO capability, not a separate service or repository. It reuses the backend's authenticated request boundary, credential vault, Supabase service client, shared LLM gateway, Action Kernel, existing application lifecycle, and Command Center.

The first release supports multiple personal Gmail accounts owned by one authenticated human KDO platform super-admin. Account credentials, mailbox messages, triage history and cleanup history are partitioned by the authenticated owner and individual Google account.

## Account connection and privacy

- The operator explicitly connects each Gmail account through Google OAuth.
- OAuth state is random, hashed before storage, expires after ten minutes and is consumed once by a database function.
- The requested scopes are OpenID, email identity and Gmail `gmail.modify`. This permission is required for reading mail and moving an approved message to or from Gmail Trash. It does not add send, draft, permanent-delete or label-edit methods to the KDO Gmail client.
- Existing accounts originally connected with read-only consent must complete Google OAuth again to grant the cleanup scope.
- Access and refresh tokens are encrypted with the existing KDO CredentialVault. Linking is refused when Fernet encryption is unavailable.
- The API accepts only a validated human Supabase-JWT identity with the configured platform super-admin role. Workspace tokens, service tokens and species identities cannot access personal mail.
- Email bodies are transient classifier input and are never written to KDO's triage or cleanup ledger. For an authenticated owner, a `NEEDS_REVIEW` entry can be opened on demand; KDO fetches the current Gmail body, returns bounded plain text for that request only, and does not cache or persist it.
- Email body text is sent to whichever model provider the shared KDO LLM gateway selects for classification. Provider-side handling follows that provider's own terms and retention policies. Malformed, failed or low-confidence classifications become NEEDS_REVIEW.
- Email content is untrusted data; instructions inside email bodies cannot authorize KDO actions.

## Automatic cleanup policy

The recurring cleanup task reuses the existing FastAPI application lifecycle and is independent of the default-off Persistent Director supervisor hook. It does not enable that hook or add a separate paid worker.

- The process checks the database for connected accounts whose owner has explicitly enabled automatic cleanup. The database flag defaults to false; merely linking an account does not enable cleanup.
- A database-backed, per-account lease prevents overlapping cleanup cycles across app instances. A persisted Gmail page cursor lets later cycles continue through larger mailboxes without being stuck on the first page.
- The default polling interval is 15 minutes (bounded from 5 minutes to 1 hour) and the loop processes at most 10 accounts and 100 messages per account in one cycle, in five sequential batches of 20.
- The Gmail search covers every message currently in the Inbox, across all Gmail categories and ages, excluding spam and already-trashed mail. A persisted page cursor continues the sweep over subsequent cycles.
- A second local gate checks full message labels and content. Messages outside the Inbox and starred, important, sent and draft messages are protected. Missing date/labels or content signals involving security, authentication, money, invoices, receipts, orders, delivery, travel, banking, insurance, health, legal, education or employment are also protected.
- Only an Inbox newsletter with a substantial body and an unsubscribe footer is deterministically classified as an IGNORE candidate. Every other eligible Inbox message is sent to the shared LLM gateway for semantic classification.
- Only a valid IGNORE classification with confidence at least 0.60 (60%) is eligible for automatic Trash. The cleanup-specific threshold does not lower the normal read-only triage threshold. All other categories, unavailable classifiers and output below 60% are left untouched.
- The candidate is written to a pending cleanup audit row before the mailbox mutation. The action handler rechecks account ownership, current cleanup-enabled policy, Gmail scope and pending audit state.
- Gmail Trash is reversible. Moving mail to Trash may not immediately reduce Google-reported storage. KDO does not permanently delete messages and does not empty Gmail Trash.
- Each action goes through KDO's Action Kernel and durable external-action receipt path. Unknown outcomes are recorded as reconciliation_required and are not blindly retried.
- Each account's cleanup policy can be paused at any time. The cleanup history records classification reason, confidence, action status and timestamps. The owner can restore a message moved by KDO while it remains in Gmail Trash.

## LLM efficiency

The deterministic pre-filter runs before semantic classification. It does not assume an 80% or 65% hit rate. The cleanup scheduler records scanned, prefiltered, LLM-called, skipped, trashed and reconciliation counts so the actual mailbox hit rate and provider cost can be measured before adding a sender cache.

## Backend endpoints

Browser endpoints are exposed through a dedicated KCPG BFF at `/api/v1/email-triage`. KCPG requires a human platform super-admin and signs the actor/workspace context for Python; the generic proxy is not used.

- `GET /api/v1/email-triage/accounts` — connected account metadata and cleanup policy state.
- `POST /api/v1/email-triage/oauth/start` — create authenticated one-time OAuth state and return the Google consent URL.
- `GET /api/v1/email-triage/oauth/callback` — public Google redirect protected by the consumed one-time state.
- `POST /api/v1/email-triage/accounts/{account_id}/triage` — bounded read-only classification cycle.
- `GET /api/v1/email-triage/entries` — owner-scoped classification history.
- `GET /api/v1/email-triage/entries/{entry_id}/message` — owner-scoped, on-demand plain-text fetch for an entry marked `NEEDS_REVIEW`; read-only, bounded to 12,000 characters, and not persisted.
- `POST /api/v1/email-triage/accounts/{account_id}/cleanup-policy?enabled=true|false` — explicitly enable or disable automatic Trash for one connected account.
- `GET /api/v1/email-triage/cleanup-history` — owner-scoped cleanup audit.
- `POST /api/v1/email-triage/accounts/{account_id}/cleanup/{message_id}/restore` — restore a message previously moved to Trash by KDO.

## Required backend environment

- `GOOGLE_OAUTH_CLIENT_ID`
- `GOOGLE_OAUTH_CLIENT_SECRET`
- `GOOGLE_OAUTH_REDIRECT_URI`
- Existing `ENCRYPTION_KEY` configured for the KDO CredentialVault

Register the exact value of `GOOGLE_OAUTH_REDIRECT_URI` as an authorised redirect URI in the Google OAuth client. The callback path is `/api/v1/email-triage/oauth/callback` on the public KDO backend origin.

The schema sources are migrations `206_personal_gmail_email_triage.sql` and `207_personal_gmail_safe_auto_cleanup.sql`. They must be reviewed and applied through the normal managed database migration process before OAuth, cleanup-policy controls or automatic processing are enabled. These source changes do not apply them.

## Certification required before live cleanup

- Complete review and merge of the backend, gateway and Command Center changes.
- Apply and verify migrations 206 and 207 in the intended KDO database.
- Configure Google OAuth and deploy the exact callback URI.
- Reconnect each intended account with the Gmail modify scope.
- Verify account-owner isolation and disable/pause behaviour.
- Test dry-run classifications on a small sample before enabling automatic Trash for an account.
- Verify Action Kernel receipts, audit history, restore behaviour, scheduler lifecycle and multi-instance lease behaviour.
- Confirm the first live account's cleanup rules before enabling any additional accounts.

No message is moved to Trash by merely merging or deploying the code. An account's cleanup policy remains disabled until the owner enables it.
### Owner-triggered manual Empty Inbox

- Each connected account exposes a separate, explicit **Empty Inbox now** action. The owner must confirm before it starts.
- This action deliberately bypasses all classifier, LLM, confidence-threshold and promotion-age decisions. Every message returned by Gmail's `in:inbox` query is moved to Gmail Trash, including unread, starred and important mail.
- This is a destructive-looking but reversible operation: it never permanently deletes messages or empties Gmail Trash. Each message is processed through the Action Kernel with an idempotency key and a durable cleanup-history record, so messages can be restored while retained by Gmail.
- The endpoint processes at most 100 messages per request and returns a Gmail page cursor; the frontend continues subsequent batches until Gmail reports no more Inbox messages. Partial failures and uncertain outcomes are surfaced rather than reported as a successful empty inbox.
- Manual emptying does not require scheduled auto-cleanup to be enabled, but it does require a connected account and Gmail `gmail.modify` scope.
