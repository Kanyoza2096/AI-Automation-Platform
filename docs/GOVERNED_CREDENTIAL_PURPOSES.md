# Governed machine credential purposes

## Purpose model

Machine API credentials have an explicit purpose, independent of the human
platform authority model:

- `workspace_api`: ordinary workspace API access (legacy default).
- `service_integration`: service-to-service access, scoped to a workspace.
- `website_connector`: website connector access, scoped to a workspace and
  constrained to declared website integration resources.
- `engineering_worker`: worker-only access, scoped to one workspace and tenant,
  with write permission constrained to the `execute_build` action.

Human platform super-admin authority is never minted as an API token. It
continues to come only from the verified human identity exchange.

## Persistence

Migration `167_governed_credential_purposes.sql` adds
`credential_purpose` and `resource_constraints` to `api_tokens`.
Existing records are backfilled by the database default to `workspace_api`.
The token hash remains the only stored secret representation.

## Security boundary

Purpose metadata is not a substitute for endpoint authorization. A consumer
must check both the purpose and its resource constraints before allowing a
connector-specific operation. The dedicated website event-ingress consumer is
now enabled; service-integration credentials remain disabled.

## Implemented in this change

- Token purpose and resource constraints are carried by AuthIdentity and
  immutable RequestContext.
- Generic workspace API authentication continues to reject website-connector
  and service-integration purposes.
- Website connector credentials can be issued only through the dedicated
  human-admin route after the integration is verified in the caller's workspace.
- Connector tokens receive a server-owned `write` permission preset, a
  90-day expiry, and exactly one `integration_id` resource constraint.
- Only the matching website event-ingress route accepts connector-purpose
  credentials; it rejects workspace tokens, service credentials, mismatched
  integration IDs, missing write permission, expired tokens, and revoked tokens.
- Connector credentials can be revoked only by a human workspace administrator
  and only within their owning workspace and integration.
- For GrowthBridge event delivery into KDO, store the one-time credential in
  the GrowthBridge deployment as `KDO_WEBSITE_INTEGRATION_TOKEN`; do not
  confuse it with the separate outbound website publishing credential.
- Website integration registration requires a human Supabase-JWT workspace
  administrator or human platform super-admin. Machine API tokens and species
  service credentials cannot register integrations, even if a token has an
  admin permission string.
- Regression tests cover rejection of connector/unknown purposes and request
  context propagation.

## Remaining

1. Add the matching governed credential workflow to the Control Plane UI.
2. Add full integration tests against the mounted FastAPI application and
   durable Supabase token storage.
3. Keep `service_integration` disabled until its own endpoint consumers,
   permission presets, and resource-policy tests are implemented.

## Engineering Worker credential extension

Migration `208_engineering_worker_credential_purpose.sql` extends the
`api_tokens_credential_purpose_check` constraint to admit
`engineering_worker`. It does not alter existing credential records or token
hashes. The dedicated issuer returns a `kny_`-prefixed secret once and records
only its SHA-256 hash, with exact constraints:

- Name: `kdo-engineering-worker`
- Permission: `write` only
- Resource constraint: one `tenant_id` and `allowed_actions=["execute_build"]`
- Workspace: the human administrator's current active workspace
- Expiry: caller-selected, bounded to 1–365 days (90 days by default)

The worker host verifies every field at composition and rechecks the same
record before each authorized build operation. Generic workspace API issuance
cannot create this purpose. The token does not authorize plan submission,
approval, merge, deployment, or release.
