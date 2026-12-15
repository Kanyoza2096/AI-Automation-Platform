# Director Workload Identity Runtime and Route Policy

## Purpose

This document describes the opt-in HTTP integration for the V71.20 public-key/session registry and the V71.30 Ed25519/DPoP workload-token core. It does not grant a workload unrestricted Director access.

The workload token surface is disabled unless its restricted Agent Registry database, restricted signer database login, issuer/audience, environment, public origin and shared Redis replay dependencies are explicitly configured. The existing KDO backend hosts both the Director API and the issuer module. The signing key is loaded only on demand through the dedicated signer login and fixed Vault function; no signing key is generated or read from an environment variable.

## Enrollment and revocation

A workload key can be enrolled only by a verified human Supabase-JWT workspace owner or admin. The request is bound to the verified request context's workspace and actor; caller-supplied workspace or actor IDs are not accepted.

`POST /director/workload/keys` accepts:
- Existing active V71 agent ID.
- Public Ed25519 OKP JWK only (private key material is rejected by the JWK parser).
- Environment equal to the server's `KDO_DIRECTOR_WORKLOAD_ENVIRONMENT`.
- Key lifetime from 5 minutes to 90 days.
- Session lifetime from 1 minute to 12 hours, never longer than the key lifetime.
- Human-entered reason.

Key and first session are inserted in one PostgreSQL transaction. The database enforces workspace uniqueness, one active session per key, immutable enrollment records, and one-way revocation. Revocation records the verified human actor and reason. Key revocation also revokes its active sessions in the same transaction.

- `POST /director/workload/keys/{key_thumbprint}/revoke`
- `POST /director/workload/sessions/{session_id}/revoke`

These routes do not accept workload principals.

## Workload token flow

1. The agent generates and retains its Ed25519 private proof key. Only its public JWK is enrolled.
2. The agent requests `POST /director/workload/nonce` with workspace, agent and public JWK. The server resolves the current registry grant and issues a one-time issuance nonce bound to key, session and purpose.
3. The agent signs a DPoP possession proof for the exact HTTPS token endpoint, including method, URI, timestamp, unique proof ID and nonce.
4. The agent submits `POST /director/workload/token` with the same identity/JWK, requested scopes and proof. The in-process issuer re-resolves current identity, key, session and V71.2 grants before issuing a short-lived EdDSA token (maximum 300 seconds), signing through the Vault-backed provider.
5. Before a resource request, the agent obtains a one-time nonce from `POST /director/workload/resource-nonce` using `Authorization: DPoP <access-token>`.
6. Each protected resource request uses `Authorization: DPoP <access-token>` plus a `DPoP` proof header bound to the exact token, method, canonical HTTPS URI, nonce and unique proof ID. The server verifies the signature and atomically consumes nonce/proof state in shared Redis.
7. Every request re-reads the live Agent Registry grant. Revoked, expired, suspended, mismatched, narrowed or unavailable registry state fails closed.

The replay adapter uses strict distributed Redis operations. It never accepts Upstash's process-local fallback for nonce storage or replay checks. Redis outage, budget exhaustion or lack of atomic EVAL support denies the request.

## Exact workload route allowlist

Only these Director routes accept workload principals. Platform-wide `/director/status` is deliberately excluded because it can expose global state outside a single workspace:

| Method | Route | Required scope | Authority |
|---|---|---|---|
| GET | `/director/missions` | `director:read` | Read missions through the existing workspace-scoped query |
| POST | `/director/strategic-plans/{plan_id}/stage` | `director:dispatch` | Submit typed parameters to existing governed mission admission; stages approval tasks and does not execute them |
| POST | `/director/missions/{mission_id}/orchestration/swarm/assess` | `director:swarm` | Bounded advisory roster assessment and registration using the persisted task specialist allowlist |
| POST | `/director/missions/{mission_id}/orchestration/worker-wave` | `director:swarm` | Run only already registered advisory specialists through the bounded durable wave runner |
| POST | `/director/workload/resource-nonce` | `director:read` | Obtain a one-time resource proof nonce after live grant verification |

Every other Director route is denied to workload principals, including direct swarm preview/spawn, task assignment/execution/approval/verification/completion, wave reconciliation, platform authority changes, publishing, deployment, remediation, connector calls and arbitrary tools. The two `director:swarm` routes remain advisory-only and cannot invoke governed external actions. The route policy is an explicit allowlist, not a method-based GET/POST heuristic.

The existing admission engine continues to decide whether a staged mission requires approval based on its configured governance policy. Workload identity does not itself approve or execute a mission. There is no universal human approval rule added by this integration.

## Scope grants

Only `director:read`, `director:dispatch`, and the separately granted `director:swarm` scope are recognized. An agent must declare the exact capability in its V71.1 identity and hold an explicit V71.2 ALLOW permission whose scope explicitly names the environment, for example:

```json
{"environment": "staging"}
```

A matching DENY overrides ALLOW. Declared capabilities alone never grant authority. Registry grants can narrow or revoke token authority but cannot expand the signed token's scope.

## In-process issuer

The issuer runs inside the existing KDO backend as a module used by `POST /director/workload/token`; there is no separate Render service, internal HTTP endpoint or service-to-service bearer secret. The module is not a general-purpose signing API. It accepts issuance only after the existing workspace-bound registry grant and one-time key-possession proof checks succeed. It re-resolves the live grant before signing and the resulting token is immediately verified by the Director's verifier.

The private key is retrieved on demand by `VaultDirectorWorkloadKeyProvider` through `KDO_DIRECTOR_SIGNER_DATABASE_URL` and the fixed `public.kdo_director_signing_key('kdo-director-workload-v1')` function. That database login is distinct from the Agent Registry writer and Supabase service_role. It cannot query registry tables or Vault directly. The provider has a bounded in-process cache (maximum 60 seconds) and no environment-key fallback. Signing and verification share the same provider so the active public key is derived from the Vault-held private key.

This provides application-level separation, not separate-process isolation: compromise of the KDO backend process could invoke the signing module. The restricted database role and fixed Vault function limit direct database access, but do not claim the stronger isolation of a private issuer process.

## Director agent proof-key custody and in-process dispatch

The Director agent's DPoP proof key is distinct from the Vault-held token-issuer signing key. The agent proof key is generated for the Director workload, and its private Ed25519 seed is held only as the restricted runtime secret `KDO_DIRECTOR_AGENT_PROOF_KEY_B64` on the existing KDO backend service. The corresponding public JWK is enrolled through the verified human owner/admin `POST /director/workload/keys` route. The browser must not be the sole custodian of this private key, and the private seed must never be stored in Agent Registry rows, logs, mission payloads, or chat.

The in-process `DirectorWorkloadClient` uses the existing backend's HTTPS origin, obtains a short-lived DPoP token, and calls only the existing advisory swarm assessment and worker-wave routes. Its workspace and agent identifiers are explicit runtime configuration. Automatic handoff from the admitted-mission processor is disabled unless `KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED=true`; enabling this flag does not expand the Agent Registry grant or add publishing authority.

### Scheduled advisory dispatch authorization

Mission admission is not execution authority. When the global dispatch flag is
enabled, the processor authorizes one dispatch only by re-reading the canonical
durable records and proving all of the following at dispatch time:

- The admitted proposal is a `scheduled_content_research` proposal with a valid
  scheduled source-job correlation and `authority: none`, `advisory_only: true`,
  `external_actions_authorized: false`, and `publishing_route:
  existing_action_kernel_only`.
- The mission is `admitted`, `queued`, or `running`; terminal missions skip.
  There is no prior handoff evidence (agents, task assignments, engine progress,
  non-planned task status, or execution flags) that would make a retry
  ambiguous.
- The workspace-native admission receipt is `auto_admit`, `approval_mode: none`,
  sourced from `workspace_policy`, action `scheduled_content_research`, and its
  recorded policy revision equals the current workspace policy revision.
- The current policy is enabled, pre-authorises `scheduled_content_research`
  with approval mode `none`, contains every task specialist pair in
  `allowed_specialists`, and keeps the task count and token budget within its
  bounds.
- The canonical plan mission ID and fingerprint bind the admitted proposal to
  the persisted plan, and the mission/receipt canonical task IDs match the
  deterministic admission IDs.
- Every hydrated task is workspace-scoped, advisory-only, has
  `authority: none`, `execution_authority_granted: false`, and
  `external_actions_authorized: false`.
- A fresh DPoP token proves the registered Director workload still has a live
  `director:swarm` grant.
- The persisted specialist roster is bounded, covers every task, uses only
  policy-approved advisory pairs, and excludes the Engineering Worker and
  publishing/external-action capabilities.

If any record is missing, inconsistent, or cannot be read, dispatch is held and
no workload route is called. A policy revision change makes previously admitted
missions stale until they are re-admitted under the current revision. Manual
requests, other workspaces, content publishing, task approval/completion,
deployment, external actions, and the Engineering Worker are never dispatched.
Terminal missions skip, an `already_completed` receipt is reused without a new
wave, and an ambiguous dispatch outcome is held for reconciliation instead of
being retried blindly.

`KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST` is no longer read. Mission IDs
are derived per scheduled request, so a static per-mission list cannot authorise
recurring slots. Remove the variable from any deployment environment; the
receipt- and policy-based checks above replace it.

The two advisory swarm routes accept either a verified human operator or a fully verified Director workload principal. For workload calls, the middleware must establish the agent request context only after validating the DPoP-bound token, live workspace grant, exact `director:swarm` scope, and one-time replay-protected proof. No human identity is fabricated. The worker-wave route continues to hydrate task objectives and inputs from canonical persisted workspace/mission task records.

The runtime proof key remains inside the same KDO backend deployment; this is application-level isolation within the existing service, not a claim of separate-process isolation. Compromise of that backend process could access the proof key and invoke its narrowly granted advisory routes.

## Required runtime configuration

The workload token surface remains unavailable until the following are explicitly configured:

- `KDO_AGENT_REGISTRY_DATABASE_URL`: dedicated restricted Agent Registry writer login; never Supabase service_role or the Engineering Worker DSN.
- `KDO_DIRECTOR_SIGNER_DATABASE_URL`: dedicated signer-only login, with access only to the fixed Vault signing function.
- `KDO_DIRECTOR_WORKLOAD_ISSUER` and `KDO_DIRECTOR_WORKLOAD_AUDIENCE`: token issuer and audience identifiers.
- `KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN`: HTTPS origin only, with no path; used to bind DPoP proofs to the exact token endpoint.
- `KDO_DIRECTOR_WORKLOAD_ENVIRONMENT`: exact environment binding used for key/session enrollment and every grant check.
- Existing canonical Redis client with shared, atomic EVAL support and no in-memory fallback.
- `KDO_DIRECTOR_WORKLOAD_AGENT_ID`: the existing registered Director agent ID.
- `KDO_DIRECTOR_AGENT_PROOF_KEY_B64`: the 32-byte Ed25519 agent proof-key seed, stored only as a secret on the existing KDO backend service; never the Vault issuer signing key.
- `KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED=true`: explicit opt-in for the admitted-mission processor to hand work to the Director workload; leave unset until the proof key is enrolled and DPoP is verified.

The private key remains in Supabase Vault. Do not configure `KDO_DIRECTOR_WORKLOAD_SIGNING_KEY_B64`, remote issuer URL/token, or public-key JSON map for this in-process path. The fixed key ID is `kdo-director-workload-v1`.

## Tenant-boundary limitation

The restricted registry repository sets transaction-local `app.workspace_id` and includes explicit workspace predicates. This is defense-in-depth against accidental query omissions; the shared database login and application-supplied workspace setting are not an independent tenant-authentication boundary against a compromised application process. Do not treat this mechanism as independent cross-tenant isolation. The verified human workspace context controls enrollment, while the registry must contain the matching workspace/key/session for token issuance.

## Deployment status

The production KDO workspace already has an active Director workload identity, public-key binding, workload session and explicit `director:read`, `director:dispatch`, and `director:swarm` grants. The previously registered proof private key was held only in the browser and is not available to the backend runtime. A new runtime-held proof key must therefore be generated, its public JWK enrolled against the existing identity, and token issuance plus DPoP verification tested before enabling `KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED`. The restricted Vault signer connection must also be verified in the live KDO backend. Keep autonomous dispatch disabled until those checks pass. This integration does not enable the Engineering Worker, approve tasks, or grant publishing/deployment authority.

## Session renewal probe (no dispatch)

`POST /director/workload/session-renewal-probe` verifies the live signed
renewal path for the configured Director workload identity without dispatching
anything. It exists so an operator can confirm session auto-renewal after a
session-expiry or registry change without waiting for a scheduled mission.

The route:

- Requires a verified human Supabase-JWT workspace owner or admin (or a
  verified platform super-admin) for the same workspace. The existing
  `require_auth_context` dependency and the `_human_workspace_operator` check
  are reused; no new authentication mechanism is introduced.
- Accepts no body. The workspace comes from the verified operator context and
  the agent, key, origin and environment come from the service environment.
  Callers cannot select a workspace, agent, scope or key.
- Is not in the workload route allowlist, so workload/agent principals are
  rejected exactly like every other non-allowlisted Director route.
- Calls only the real `DirectorWorkloadClient` /
  `DirectorWorkloadSessionManager` renewal path. It never imports or calls the
  scheduled mission processor, mission admission, swarm execution, or a
  dispatch route, and it returns `dispatch_triggered: false` and
  `authority_added: false`.

The probe is off unless `KDO_DIRECTOR_WORKLOAD_SESSION_PROBE_ENABLED=true`. The
optional settings are:

- `KDO_DIRECTOR_WORKLOAD_WORKSPACE_ID`: pins the probe to one workspace. When
  set, an operator from any other workspace is rejected.
- `KDO_DIRECTOR_WORKLOAD_SESSION_PROBE_TIMEOUT_SECONDS`: per-socket timeout,
  clamped to 2–30 seconds (default 10). The route itself waits at most 25
  seconds.

### Behavior

- If the process manager already knows the session expiry and the session is
  not due, nothing is renewed (`status: "not_due"`,
  `renewal_attempted: false`).
- Otherwise exactly one renewal runs. The registry reuses a live session whose
  expiry is already within the renewal grace window, extends it in place
  (keeping the session id) or replaces an expired session. Repeated probes
  therefore do not create duplicate sessions or add authority.
- A failure returns HTTP 502 with a bounded reason such as
  `renewal_failed:request_rejected`. No response or log line contains tokens,
  possession proofs, private keys, or raw session identifiers; the session is
  identified only by `session_id_fingerprint` (first 16 hex characters of its
  SHA-256 digest).

The response reports `status`, `renewal_attempted`, `renewal_succeeded`,
`reason`, `previous_expires_at`, `new_expires_at`, `session_reused`,
`session_id_fingerprint`, and an `audit` block. The `audit.confirmed` flag is
true only when a validated renewal receipt was returned, because the registry
inserts the `director_workload_session_renewed` audit row in the same
transaction that returns that receipt.

### One-shot CLI fallback

If the route cannot be exercised in a deployment (for example because the
service cannot reach its own origin), run the same probe from the shell of the
deployed KDO backend service that already holds the Director proof key. The
command reads the existing runtime configuration, prints a sanitized JSON
result, and never prints the proof key or a session id:

```bash
# In the deployed backend service shell; the proof key is already in the
# process environment of that service.
KDO_DIRECTOR_WORKLOAD_SESSION_PROBE_ENABLED=true \
KDO_DIRECTOR_WORKLOAD_WORKSPACE_ID=<registered-director-workspace> \
python -m scripts.director_workload_session_renewal_probe
```

Exit codes: `0` renewed or not due, `1` renewal failed, `2` blocked (missing
opt-in, missing workspace, or invalid identity configuration). Do not paste
secret values into the command line; only the two non-secret settings above are
needed because the proof key is inherited from the service environment.
