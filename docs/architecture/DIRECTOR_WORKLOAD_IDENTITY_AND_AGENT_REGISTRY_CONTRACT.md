# Director Workload Identity and Agent Registry — Design Contract

**Status:** Proposed implementation contract; review required before runtime implementation  
**Scope:** Platform-wide autonomous-principal identity, grants, signed workload credentials, and Director's initial trust boundary  
**Target branch:** `staging`  
**Runtime changes:** None  
**Database migrations:** None  
**Secrets or keys created:** None  
**Deployment / feature flags:** None

## 1. Decision summary

KDO needs a durable, authoritative inventory of autonomous principals and their independently governed grants. A process-local registry, a token fingerprint, a shared service secret, or a caller-supplied actor header is not sufficient evidence of workload identity.

This design separates four concerns:

1. **Agent Registry:** establishes that an agent exists, its stable identity, lifecycle state, owner, and workspace/platform scope.
2. **Grant Registry:** records what that agent has been explicitly granted, by whom, for which scope, under which policy revision, and for what period.
3. **Credential issuer/verifier:** proves possession of an issuer-signed, short-lived workload credential and binds it to a registered agent and key.
4. **Authorization decision:** computes effective authority as the intersection of the verified credential, current registry/grants, route/tool policy, workspace boundary, and governance decision.

No one layer can widen another layer's authority. A signed token is evidence of an issued credential, not an unconditional permission slip. Registry or grant revocation can reduce authority immediately; it cannot increase authority beyond the signed token.

## 2. Non-negotiable invariants

- Human users, Gateway actors, platform services, and autonomous agents are distinct principal types.
- Never derive actor type, agent ID, scopes, workspace, or privileges from unsigned headers, request metadata, mutable profile fields, or caller-controlled token payloads.
- Never treat `is_species`, `species_privileges`, a master API token, or a generic service credential as proof of a Director workload identity.
- Existing opaque `kny_` workspace API tokens retain their current contract; do not reinterpret them as signed agent credentials.
- Existing event-provenance Ed25519 keys MUST NOT be reused for workload-token signing. Separate keys, custody, rotation, audiences, and incident procedures are required.
- Agent identity and declared capabilities describe identity/intention; they do not grant permissions.
- Capability grants are explicit, scoped, versioned, time-bounded, revocable, and auditable.
- Effective authority is the intersection of all applicable controls. Any missing, stale, ambiguous, or contradictory authority evidence fails closed for protected operations.
- Workspace scope is mandatory for workspace agents. Platform scope must be explicit and separately approved; it is never implied by an absent workspace.
- A Director dispatch credential can submit a typed request to governed admission only. It cannot bypass admission or call worker handlers directly.
- Advisory collaboration and evidence reads remain separate from execution and external-action authority.
- No migration, key creation, flag enablement, service deployment, or production mutation is authorized by this document.

## 3. Principal and registry model

### 3.1 Agent identity record

The durable Agent Registry is the authoritative inventory of autonomous principals. A logical record should contain:

| Field | Contract |
|---|---|
| `agent_id` | Immutable, globally unique stable identifier; never recycled |
| `workspace_id` | Required for workspace agents; null only for explicitly registered platform agents |
| `principal_type` | Fixed server-side value such as `agent`; not caller-selectable |
| `name`, `purpose`, `agent_class` | Descriptive identity; not authority |
| `owner_type`, `owner_id` | Accountable human/team/platform owner |
| `status` | `proposed`, `active`, `suspended`, or `retired` |
| `identity_version` | Monotonic version for identity changes |
| `created_at`, `updated_at` | Server timestamps |
| `created_by`, `last_changed_by` | Authenticated actor references |
| `metadata` | Non-authoritative descriptive metadata only |

Lifecycle rules:
- Registration starts at `proposed`; it cannot authenticate.
- Activation requires an authorized registry administrator and a completed grant/key-binding setup.
- Suspension immediately denies new workload authentication and dispatch.
- Retirement is terminal; the identifier is never reused.
- Reactivation from suspension is an explicit audited transition. Retired identities cannot be reactivated.
- A name, description, declared capability, or metadata update must not silently alter grants.

The existing V71.1 identity registry is a useful domain model, but its in-memory dictionary and SHA-256 fingerprint do not provide durable platform authority or cryptographic authentication. Reuse its validated concepts and transition rules; do not promote the current process-local implementation to the source of truth.

### 3.2 Agent key bindings

An agent may have one or more registered public-key bindings for credential proof-of-possession and rotation. Each binding should include:
- immutable `key_id` / `kid`;
- public key and allowed algorithm;
- agent and scope binding;
- status (`pending`, `active`, `revoked`, `retired`);
- validity interval and rotation metadata;
- creation/activation/revocation actor and audit reference.

Private keys remain in the workload's protected runtime or approved secret/key custody system. The platform stores public verification material only. A key binding is not a grant.

### 3.3 Capability grant record

Grants are separate from identity and credentials. A grant should record:
- stable `grant_id`, `agent_id`, capability/scope name;
- resource scope (exact workspace, platform resource, or narrowly defined resource set);
- effect (`allow` or `deny`), with deny taking precedence;
- policy/grant revision and status;
- issuer/approver actor and reason;
- `not_before`, `expires_at`, `revoked_at`;
- constraints such as approved tool IDs, data classification, rate/budget limits, and environment;
- audit/correlation references.

No wildcard grant should be accepted unless a separately reviewed policy explicitly defines and constrains its semantics. A workspace grant must not cross workspace boundaries. A platform grant requires an explicit platform-level approval path.

## 4. Signed workload credential contract

### 4.1 Token format and cryptography

Use an asymmetric signed token format supported by the platform's maintained security libraries. Preferred initial profile: JWT/JWS using EdDSA (Ed25519), with a strict algorithm allow-list and explicit `kid`. The issuer signs; resource servers verify using trusted public keys. Do not accept `none`, algorithm negotiation, symmetric fallback, or keys selected from untrusted token URLs.

Workload signing keys must be distinct from:
- event provenance signing keys;
- Supabase JWT signing keys;
- Gateway actor-envelope keys;
- API-token hashes or master/service secrets.

Key custody, rotation, compromise response, and audit must be designed before enabling issuance.

### 4.2 Required claims

A workload credential must bind at least:

| Claim | Meaning |
|---|---|
| `iss` | Exact trusted KDO workload issuer |
| `aud` | Exact intended API/service audience; no broad implicit audience |
| `sub` | Immutable registered `agent_id` |
| `actor_type` | Server-issued fixed value `agent` |
| `workspace_id` | Exact workspace, or explicit platform-scope marker |
| `scope` | Narrow issued scopes |
| `sid` | Workload session identifier |
| `iat`, `nbf`, `exp` | Issued-at, not-before, expiry |
| `jti` | Cryptographically random unique token identifier |
| `kid` | Signing-key identifier |
| `cnf` | Confirmation/key-binding claim for proof-of-possession |

Optional claims may include grant revision, policy revision, environment, and correlation metadata. These are references for checking current authoritative state; they do not replace registry/grant reads.

### 4.3 Lifetime and replay controls

- Use short-lived credentials (initial target: 5 minutes maximum; shorter where operationally practical).
- Require proof-of-possession on protected workload routes. A copied bearer token alone must not be sufficient.
- Bind proof to the registered key and request method/target; include a fresh server nonce or equivalent replay defense where supported.
- Enforce bounded clock skew and reject future-issued, expired, not-yet-valid, malformed, or duplicate/replayed proofs.
- Maintain revocation/session state so suspension, key revocation, and emergency invalidation take effect before token expiry.
- Do not rely solely on JWT expiry for revocation.
- Do not log raw tokens, private keys, or proof secrets.

If the chosen proof-of-possession protocol cannot be implemented correctly with the current gateway and clients, stop at the design stage rather than silently shipping bearer-only credentials.

## 5. Initial Director authority profile

Initial Director workload scopes are intentionally narrow:

### `director:read`
Allows only explicitly exposed, workspace-filtered, read-only evidence and platform-state projections. It does not imply arbitrary database access, raw secrets, unrestricted file access, or cross-workspace visibility.

### `director:dispatch`
Allows submission of a typed, idempotent dispatch/admission request to the canonical governed admission boundary. It does not allow:
- direct task/handler execution or agent worker-wave spawning;
- mission/task approval or rejection;
- changing workspace admission policy;
- Council decisions or human approvals;
- publishing, social integrations, email sending, or other external actions;
- remediation, environment mutation, secrets access, or production deployment.

No additional scopes should be introduced as convenience aliases. New scopes require a named owner, threat-model review, explicit route/tool mapping, tests, and an audit contract.

## 6. Effective-authority algorithm

For every protected request, compute:

`effective_authority = token_scopes ∩ active_agent_grants ∩ route_and_tool_policy ∩ resource_scope ∩ governance_state`

The verifier must perform checks in this order:

1. Parse strictly; reject duplicate/ambiguous claims and unsupported token formats.
2. Verify signature against a locally trusted issuer key selected by `kid`; enforce algorithm allow-list.
3. Verify exact issuer, audience, time bounds, token ID, and maximum lifetime.
4. Verify proof-of-possession and replay/nonce constraints.
5. Load the agent by exact `sub`; require active status and matching principal type.
6. Verify workspace/platform scope exactly matches the requested resource and canonical request context.
7. Verify key binding is active and belongs to that agent.
8. Load current grants; require active, unexpired, non-revoked grant for the exact capability/resource.
9. Apply deny precedence, tool/route policy, environment restrictions, budgets, and governance/admission state.
10. Emit a structured allow/deny decision with reason codes and correlation references; never expose secrets.

Any lookup failure, unavailable registry, stale required state, unknown key, ambiguous scope, or mismatch denies protected access. Read-only health endpoints may expose degraded status without granting access.

## 7. Governance and approval semantics

Workload authentication is not mission admission. Mission admission is not execution authority. Execution authority is not external-action authority.

- A workspace policy may auto-admit low-risk work when explicitly configured; no universal human approval gate is introduced.
- Single- or dual-human approval applies only where the governing policy/action risk requires it.
- Director may recommend or submit a dispatch request but cannot self-approve.
- The Action Kernel remains the final boundary for consequential external actions.
- A workload token must never encode a human approval or manufacture approval provenance.
- The existing verified-human fallback on mutating orchestration routes remains in place until the complete workload identity path is implemented, reviewed, and explicitly enabled.

## 8. Storage and service architecture direction

Before schema work, choose one authoritative durable registry store and define its ownership/RLS/service-role boundary. The design must support:
- unique agent identity and immutable IDs;
- workspace/platform scope constraints;
- versioned grants and policy revisions;
- key bindings and revocation;
- workload sessions and replay protection;
- append-only audit history;
- transactional lifecycle/grant changes where needed;
- exact workspace-scoped reads and deny-by-default behavior.

Do not create a second registry if an existing authoritative store can be safely extended. Do not use process memory or a default in-memory SQLite store for production authority. Do not put signing private keys in ordinary application tables.

The issuer should be a narrowly scoped service. Resource servers should share a small verifier contract and trusted public-key configuration, not issuer private keys. Registry administration, grant administration, token issuance, and request verification should be separately permissioned.

## 9. Compatibility and migration strategy

The current `is_species` / `species_privileges` ecosystem has many consumers. Migration must be incremental and evidence-driven:

1. Inventory every reader, writer, bypass, fallback, and route dependency.
2. Classify each use as human, Gateway actor, platform service, or autonomous workload.
3. Add the new principal contract alongside existing behavior; do not globally replace booleans.
4. Migrate one bounded route family at a time with explicit tests and telemetry.
5. Preserve verified human Supabase JWT and signed Gateway actor-envelope semantics.
6. Preserve existing `kny_` workspace API-token semantics.
7. Remove a legacy bypass only after all consumers have a tested replacement and rollback plan.
8. Add negative tests proving service credentials cannot impersonate agents and agent credentials cannot impersonate humans.

No compatibility fallback may turn an invalid native workload identity into a broad master/service identity.

## 10. Required verification before implementation can be called complete

### Registry tests
- workspace isolation and explicit platform scope;
- immutable IDs and terminal retirement;
- legal lifecycle transitions only;
- suspended/retired agents denied immediately;
- grant allow/deny precedence, expiry, revocation, revision races;
- key binding ownership and revocation;
- audit actor and reason required for privileged transitions.

### Credential tests
- valid signature and exact audience;
- wrong issuer, audience, algorithm, key, `kid`, or signature denied;
- expired, future, overlong, malformed, duplicate-claim, and replayed credentials denied;
- proof-of-possession mismatch denied;
- revoked key/session/agent denied before token expiry;
- unknown or unavailable registry fails closed;
- no private key or raw token in logs.

### Authorization tests
- `director:read` cannot dispatch;
- `director:dispatch` cannot execute, approve, publish, remediate, or deploy;
- workspace A cannot read or dispatch into workspace B;
- agent cannot impersonate a human or Gateway actor;
- token scopes cannot exceed current grants;
- current grants cannot exceed route/tool policy;
- admission receipt does not grant execution or external-action authority;
- legacy human and Gateway flows remain functional during migration.

### Operational tests
- key rotation with overlap and retirement;
- emergency key/session/agent revocation;
- issuer/verifier outage behavior;
- observability for deny reasons without leaking credentials;
- rollback and compatibility behavior;
- load, latency, and registry-cache staleness bounds.

## 11. Explicit implementation gates

Do not begin runtime implementation until these decisions are reviewed and recorded:

1. **Registry source of truth:** confirm the canonical durable store and RLS/service-role access model.
2. **Issuer/key custody:** select the supported key-management mechanism and incident/rotation owner.
3. **Proof-of-possession:** select a concrete protocol supported by KDO Gateway and all intended workload clients.
4. **Replay store:** select durable nonce/JTI/session semantics and define outage behavior.
5. **Principal inventory:** complete the `is_species` / `species_privileges` consumer inventory.
6. **Route map:** enumerate exact Director read and dispatch routes and prove all other routes deny the workload principal.
7. **Migration plan:** stage rollout and rollback without broadening current service credentials.

## 12. Current implementation status

- V71.1 identity registry: useful model, process-local; not authoritative durable storage.
- V71.2 capability permissions: useful policy building block, process-local; not authoritative durable grants.
- V71.21 worker registry: process-local; not authoritative platform-wide inventory.
- V8.3 identity/session component: fingerprint/session building block; not a signed credential issuer and not proven wired into canonical Director auth.
- `kny_` API tokens: opaque workspace credentials; retain existing purpose.
- Event provenance Ed25519: separate integrity/provenance key domain; do not reuse for workload credentials.
- Director scopes: design-only; not currently issued or consumed by canonical auth.
- Human-only orchestration mutation fallback: remains active pending complete workload identity implementation.

**Conclusion:** This document establishes the contract and implementation gates only. It does not claim that autonomous workload identity is implemented, and it does not authorize changing production authentication or enabling Engineering Worker.
