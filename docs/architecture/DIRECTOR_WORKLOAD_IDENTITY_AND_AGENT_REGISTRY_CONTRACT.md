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

### `director:swarm`
This is a separate, non-convenience scope owned by the Director orchestration runtime. Its threat model is a registered workspace Director agent coordinating only advisory native specialists on already admitted canonical workspace missions. The exact route mapping is:
- `POST /missions/{mission_id}/orchestration/swarm/assess`: bounded complexity/roster assessment and specialist registration, restricted by each canonical task's persisted `allowed_specialists` pair and the existing swarm limits.
- `POST /missions/{mission_id}/orchestration/worker-wave`: bounded execution of already registered advisory specialists using canonical task context and the durable worker-wave journal.
- `POST /missions/{mission_id}/orchestration/advisory/finalize`: records only a guarded `mission.partial` advisory outcome after all agents are terminal, collaboration has no unresolved questions/handoffs/disagreements, and canonical tasks remain `planned` or `approval_required`.

The scope cannot assign or execute governed tasks, approve/reject, verify/complete canonical tasks, reconcile uncertain outcomes, invoke arbitrary capabilities, or call Guardian, Action Kernel, publishing, deployment, remediation, or external integrations. Every specialist contribution remains advisory (`authority=none`). The route guard requires the DPoP-verified agent ID, workspace, request context, and explicit `director:swarm` grant to match; the middleware independently checks live registry permissions and replay protection on every request. Durable mission/task/worker-wave events provide the existing audit trail. No task or external-action authority is inferred.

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
- `director:dispatch` cannot invoke swarm execution, approve, publish, remediate, or deploy;
- `director:swarm` can invoke only the three exact advisory lifecycle routes and cannot assign/execute governed tasks, approve, verify, complete, reconcile, publish, remediate, or deploy;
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


## 13. Gate 0 follow-up — identity consumer and durable-store evidence

**Inspection baseline:** `staging` commit `64b4e3699d8b4fe9a9ea931d9fd62487e91b8054` (the PR base at the time of this pass).  
**Method:** GitHub code search plus direct reads of `core/request_context.py`, `core/security/deps.py`, `core/species_auth.py`, `core/api_tokens.py`, `services/supabase.py`, migrations `167` and `208`, and the existing Gate 0 audit.  
**Scope note:** Search results are a focused index-backed inventory, not a proof that dynamic imports, generated code, unindexed files, runtime configuration, or every indirect call path have been exhausted.

### 13.1 Search inventory snapshot

The code-search index returned:

- `species_privileges`: 74 matching files.
- `is_species`: 35 matching files.
- Combined `MASTER_API_TOKEN PYTHON_SERVICE_TOKEN` query: 29 matching files.

These counts include runtime source, tests, documentation, and historical/archive material. They are not counts of independently exploitable routes or distinct privilege checks.

Confirmed runtime areas include:

| Area | Representative source | What the legacy flag currently influences |
|---|---|---|
| Canonical identity binding | `core/species_auth.py`, `core/request_context.py`, `core/security/deps.py`, `middleware/request_context_middleware.py` | Converts shared master/Python service identity to a broad machine context; binds workspace and compatibility privilege fields |
| Permission evaluation | `core/request_context.py`, `core/pipeline.py`, `core/decision_gate.py` | Broad permission shortcut and human-only exclusion rules |
| Workspace isolation | `core/tenant_guard.py`, `core/workspace_context.py`, `api/routers/workspaces.py`, `api/routers/posts.py` | Cross-workspace/platform targeting exceptions; these must become explicit platform-resource grants, not generic agent privileges |
| Platform/control-plane route guards | `core/security/deps.py`, `routes/species_routes.py`, `routes/code_intel_routes.py`, `routes/rule_routes.py`, `routes/circulation_routes.py`, `routes/meta_routes.py`, `routes/event_api.py`, `plugins/github_connector/routes/admin.py`, `routes/command_center_routes.py` | Shared platform operator gate; each route family needs its own principal/scope mapping |
| Director and mission authority | `services/director/api.py`, Director API and mission tests | Platform-wide read/write fallback and local shared-secret authentication; must converge on canonical principal verification and exact route scopes |
| Human-only / sensitive workflows | `services/v71_7_human_takeover.py`, `core/decision_gate.py`, `routes/email_triage_routes.py`, `api/routers/knowledge.py` | Explicitly rejects machine/species identities for human approval or takeover; preserve these restrictions |
| Observability / provenance | `core/event_provenance.py`, `api/routers/monitoring.py`, `services/intelligence_authorization_replay.py` | Records actor classification/legacy privilege state; migrate audit fields without losing historical interpretation |
| Compatibility / tests | `tests/security/*`, `tests/tenancy/*`, Director API tests, provenance tests | Regression assumptions that must be updated with each bounded migration |

The search also found direct shared-secret consumers outside canonical SpeciesAuth, including `services/director/api.py`, `routes/council_routes.py`, and `core/socket_server.py`. The older Gate 0 audit additionally records local authentication in Council/Event API paths and a conditional fail-open concern in `products/shared/auth.py`; those findings still require route-mount and runtime-configuration verification before any claim about live exposure.

### 13.2 Semantic migration rule

Do not replace the boolean mechanically. Each consumer must be assigned one of these semantics:

1. **Human platform grant:** verified Supabase human identity plus explicit platform role/permission. Human approval and takeover remain human-only.
2. **Gateway actor envelope:** retain the existing signed, short-lived human-actor binding; it must not become a generic workload credential.
3. **Workspace service credential:** retain `kny_` token purpose, exact workspace and resource constraints. It does not acquire platform scope.
4. **Platform service principal:** explicit service identity with only named service scopes (for example event publishing or health observation); no implied superuser role.
5. **Autonomous agent principal:** registered agent with signed workload proof, active grants and exact workspace/platform scope.
6. **Workspace-boundary exception:** replace only with an explicit resource-scope check; do not grant broad permission as a side effect of allowing a platform operator to select a workspace.

Every migration slice must state which semantic replaces the old branch, and include negative tests for cross-workspace access, human impersonation, privilege escalation, and legacy compatibility.

### 13.3 Durable registry store — evidence-based direction

The repository already has a shared Supabase/PostgreSQL service boundary:

- `services/supabase.py` provides the canonical anon and service-role clients.
- `core/api_tokens.py` uses the persistent `public.api_tokens` table for opaque, hashed workspace credentials.
- Migrations `167` and `208` explicitly model credential purpose and resource constraints. Migration `167` states that human platform authority is deliberately not representable in this machine-token schema.
- The existing `api_tokens` table is therefore **not** the Agent Registry and must not be overloaded with agent identity, grants, public-key bindings, sessions or replay state.
- V71.1/V71.2 and V71.21 registries are process-local; V8.3's SQLite default is in-memory. Neither is suitable as durable production authority.

**Recommended canonical store:** the existing KDO Supabase PostgreSQL project, through dedicated registry/grant/key-binding/session/audit tables and a narrowly permissioned backend repository/service layer. Keep this as a design decision only until schema ownership, RLS policies, service-role access, transaction boundaries, append-only audit behavior, retention, backup/recovery and concurrency semantics are reviewed. Do not store private signing keys in PostgreSQL.

This reuses the platform's existing durable database rather than introducing another database or promoting `api_tokens` into a different credential type. It is a recommendation, not authorization to create or apply migrations.

### 13.4 Remaining Gate 0 blockers

- Complete tracked-source inventory with exact branch checkout/grep, including every read/write and indirect wrapper; reconcile index results and classify archive/docs/tests separately.
- Finish exact Director route-to-scope map and inspect the no-workspace authentication fallback.
- Confirm Gateway proof-of-possession support and choose a concrete protocol; do not assume the current HMAC human actor envelope is agent DPoP.
- Select durable nonce/JTI/session replay semantics and outage behavior.
- Review Supabase RLS, transaction and audit design before proposing registry migrations.
- Verify live runtime principal bindings and scheduled/background actor inventory without exporting secrets.
- Preserve current human-only mutation fallback and disabled Engineering Worker until all gates are independently reviewed.

**Gate 0 remains PARTIALLY COMPLETE.** This pass narrows the durable-store recommendation and categorizes the indexed legacy authority consumers; it does not establish an exhaustive inventory, select a production key custodian, implement a workload issuer, or authorize runtime/schema changes.


## 14. Gate 0.2 — canonical authentication and database-boundary findings

**Inspection baseline:** staging commit 64b4e3699d8b4fe9a9ea931d9fd62487e91b8054. These are source observations, not claims about deployed configuration.

### 14.1 RequestContext is frozen but not deeply immutable

core/request_context.py defines a frozen dataclass, which prevents ordinary field reassignment, but includes mutable Dict values (resource_constraints and metadata). Its authorization helpers also intentionally grant broad compatibility behavior when species_privileges is true: has_permission short-circuits ordinary permissions, while assert_workspace and effective_workspace permit platform/workspace bypass behavior. Therefore:

- Do not use the existing RequestContext object as the sole verified workload-principal proof.
- Do not set species_privileges, role="species", or a human role to represent an agent.
- Introduce a separate immutable verified workload principal with immutable nested claims and server-only construction after cryptographic verification.
- Keep existing RequestContext human and legacy machine semantics unchanged during staged migration; do not globally tighten its compatibility behavior as part of this assignment.

### 14.2 Existing machine classification is not Agent Registry identity

bind_from_auth_identity classifies species credentials and workspace_token / user_api_key methods as principal_type="machine". This is a useful broad principal distinction, but it does not establish a registered autonomous agent, a key binding, a workload session, or Director scopes. Existing workspace API credentials must remain separate from the new agent principal type.

### 14.3 Gateway human envelope is a distinct compatibility path

core/security/deps.py verifies the KCPG HMAC envelope and creates a RequestContext with principal_type="human" and auth_method="supabase_jwt". The inspected verifier checks a five-minute timestamp window and signs timestamp, request ID, workspace, actor ID, role, and optional platform role. The inspected function does not itself persist or consume the request ID as a one-time replay nonce. This does not prove the entire Gateway path lacks replay protection elsewhere; it means the envelope verifier alone is not the workload proof-of-possession/replay mechanism required here.

Preserve this signed Gateway-to-human binding. Do not reuse its shared HMAC secret or actor envelope as an autonomous agent credential. Workload PoP must use separate asymmetric key bindings, audience, session, nonce/JTI handling, and revocation state.

### 14.4 Supabase service-role and RLS boundary

services/supabase.py documents and constructs separate anon/RLS-aware and service-role clients. The service-role client is privileged and bypasses ordinary RLS enforcement. The canonical auth dependency and middleware can resolve/use the service client for trusted backend authentication and workspace validation. Consequently, a registry implementation that uses the service-role client cannot claim that RLS alone enforces tenant isolation.

**Storage direction:** keep the existing KDO Supabase PostgreSQL project as the proposed durable source of truth, using dedicated Agent Registry, grant, key-binding, session/revocation, replay, and audit tables. Do not reuse api_tokens. Before runtime use, establish a least-privilege registry data-access boundary. Preferred: a dedicated PostgreSQL role without BYPASSRLS and with only the required table/function privileges. If the deployment architecture cannot support that role, any service-role access must be isolated behind one narrowly scoped repository, enforce exact workspace/resource predicates in every query, deny by default, and be covered by adversarial cross-workspace tests; RLS remains defense-in-depth, not the service-role boundary. No workload should receive a Supabase service-role key or direct database credential.

### 14.5 Implementation consequences

1. Authentication middleware must distinguish human, legacy machine, and verified agent principals without converting one into another.
2. Director workload routes must reject legacy master/Python service credentials and kny_ workspace tokens as agent credentials.
3. Workload authorization must not call RequestContext.has_permission as its complete policy evaluator because its legacy species/role shortcuts are broader than the new scopes.
4. The verifier/repository boundary must re-check current agent, key, session, grant, and workspace state; a signed JWT alone is insufficient.
5. Registry/replay-store outage must deny workload reads/dispatch rather than falling back to species privileges, master tokens, Python service tokens, or human Gateway envelopes.
6. Tests must explicitly cover shallow-mutability hazards, legacy principal confusion, species privilege bypass attempts, Gateway envelope replay assumptions, service-role query scoping, and RLS-independent isolation.

**Gate 0 status:** route map and principal/request-context/database boundary inspection are now source-grounded for the inspected files. The full legacy consumer inventory, deployed Supabase role configuration, key custody, and concrete PoP/replay implementation still require verification before runtime implementation.


## 15. Gate 0.3 — full indexed search-result path inventory

A repeat index query against the same repository produced the exact path sets below. This closes the *indexed search-result listing* portion of Gate 0; it does not prove exhaustive runtime reachability or that every result is an active authorization consumer. Files can appear in more than one query set. Paths are grouped by location only; source files still require semantic inspection before being classified as an active privilege use.

### species_privileges — 74 indexed paths

**Runtime/source paths (28):**
- `api/content_intelligence_automation.py`
- `api/routers/ai_chat.py`
- `api/routers/monitoring.py`
- `api/routers/posts.py`
- `api/routers/users.py`
- `api/routers/workspaces.py`
- `core/auth.py`
- `core/decision_gate.py`
- `core/pipeline.py`
- `core/request_context.py`
- `core/security/deps.py`
- `middleware/request_context_middleware.py`
- `plugins/github_connector/routes/admin.py`
- `routes/circulation_routes.py`
- `routes/code_intel_routes.py`
- `routes/command_center_routes.py`
- `routes/cp_gap_routes.py`
- `routes/email_triage_routes.py`
- `routes/event_api.py`
- `routes/meta_routes.py`
- `routes/rule_routes.py`
- `routes/species_routes.py`
- `scripts/security_surface_check.py`
- `services/command_executor.py`
- `services/director/api.py`
- `services/intelligence_authorization_replay.py`
- `services/v71_7_human_takeover.py`
- `services/v84_authorization_hardening.py`

**Test paths (42):**
- `tests/architecture/test_intelligence_action_kernel_replay.py`
- `tests/director/test_supervisory_api.py`
- `tests/reliability/test_architect_remediation_governance.py`
- `tests/reliability/test_authority_remediation.py`
- `tests/reliability/test_wp10_mission_control.py`
- `tests/reliability/test_wp15_ecosystem_expansion.py`
- `tests/security/test_control_plane_authorization.py`
- `tests/security/test_global_surface_authorization.py`
- `tests/security/test_kcpg_signed_context.py`
- `tests/security/test_platform_control_plane_dependency.py`
- `tests/security/test_plugin_isolation.py`
- `tests/security/test_tenant_isolation_matrix.py`
- `tests/tenancy/test_pipeline.py`
- `tests/tenancy/test_request_context.py`
- `tests/test_director_admission_api.py`
- `tests/test_director_advisory_verification.py`
- `tests/test_director_auth_boundary.py`
- `tests/test_director_authority_api.py`
- `tests/test_director_capability_catalog.py`
- `tests/test_director_collaboration_api.py`
- `tests/test_director_cost_api.py`
- `tests/test_director_mission_approval_auth.py`
- `tests/test_director_mission_control_api.py`
- `tests/test_director_mission_health_api.py`
- `tests/test_director_mission_lifecycle_api.py`
- `tests/test_director_observation_bridge.py`
- `tests/test_director_organism_state.py`
- `tests/test_director_partial_result_api.py`
- `tests/test_director_platform_state.py`
- `tests/test_director_recovery_api.py`
- `tests/test_director_recovery_assessment.py`
- `tests/test_director_strategic_plan_persistence.py`
- `tests/test_director_success_criteria.py`
- `tests/test_director_swarm_evidence_api.py`
- `tests/test_director_swarm_plan_preview.py`
- `tests/test_director_tenant_scope_api.py`
- `tests/test_director_v2_http_admission.py`
- `tests/test_director_verification_harness.py`
- `tests/test_director_worker_wave_observability_api.py`
- `tests/test_director_worker_wave_reconciliation_api.py`
- `tests/test_personal_gmail_email_triage.py`
- `tests/test_phase25_capability_coverage_audit.py`

**Documentation/archive paths (4):
- `docs/PHASE53_PRODUCTION_CERTIFICATION_GATE.md`
- `docs/architecture/ADVANCED_DIRECTOR_FOUNDATION_PROPOSAL.md`
- `docs/architecture/ADVANCED_DIRECTOR_GATE0_IDENTITY_AND_OBSERVABILITY_AUDIT.md`
- `docs/archive/ENGINEERING_HARDENING_REPORT.md`

### is_species — 35 indexed paths

**Runtime/source paths (22):**
- `api/e2e_routes.py`
- `api/metabolism_routes.py`
- `api/observability_routes.py`
- `api/organism_body_routes.py`
- `api/outbox_routes.py`
- `api/report_routes.py`
- `api/routers/knowledge.py`
- `api/routers/users.py`
- `api/slo_routes.py`
- `api/timeline_routes.py`
- `core/api_auth.py`
- `core/auth.py`
- `core/event_provenance.py`
- `core/nerve.py`
- `core/request_context.py`
- `core/security/deps.py`
- `core/species_auth.py`
- `core/tenant_guard.py`
- `core/workspace_context.py`
- `middleware/request_context_middleware.py`
- `routes/autonomy_routes.py`
- `routes/backend_contract_routes.py`

**Test paths (11):**
- `tests/security/test_phase2_fail_closed.py`
- `tests/security/test_platform_authority.py`
- `tests/tenancy/test_request_context.py`
- `tests/test_authenticated_actor_context.py`
- `tests/test_director_success_criteria.py`
- `tests/test_event_provenance.py`
- `tests/test_organism_platform_state_projection.py`
- `tests/test_u2_signed_health_to_goal_integration.py`
- `tests/test_unified_bus_provenance_transport.py`
- `tests/test_v69_tenant_facebook_health_producer.py`
- `tests/test_workspace_context_fail_closed.py`

**Documentation/archive paths (2):
- `docs/architecture/ADVANCED_DIRECTOR_FOUNDATION_PROPOSAL.md`
- `docs/architecture/ADVANCED_DIRECTOR_GATE0_IDENTITY_AND_OBSERVABILITY_AUDIT.md`

### MASTER_API_TOKEN + PYTHON_SERVICE_TOKEN — 29 indexed paths

**Runtime/source paths (5):**
- `config/settings.py`
- `core/socket_server.py`
- `core/species_auth.py`
- `routes/council_routes.py`
- `services/director/api.py`

**Test paths (22):**
- `tests/director/test_supervisory_api.py`
- `tests/reliability/test_wp10_mission_control.py`
- `tests/test_director_advisory_verification.py`
- `tests/test_director_auth_boundary.py`
- `tests/test_director_authority_api.py`
- `tests/test_director_capability_catalog.py`
- `tests/test_director_collaboration_api.py`
- `tests/test_director_cost_api.py`
- `tests/test_director_mission_approval_auth.py`
- `tests/test_director_mission_control_api.py`
- `tests/test_director_mission_health_api.py`
- `tests/test_director_mission_lifecycle_api.py`
- `tests/test_director_observation_bridge.py`
- `tests/test_director_organism_state.py`
- `tests/test_director_partial_result_api.py`
- `tests/test_director_recovery_api.py`
- `tests/test_director_swarm_evidence_api.py`
- `tests/test_director_swarm_plan_preview.py`
- `tests/test_director_tenant_scope_api.py`
- `tests/test_director_worker_wave_observability_api.py`
- `tests/test_director_worker_wave_reconciliation_api.py`
- `tests/test_phase25_capability_coverage_audit.py`

**Documentation/archive paths (2):
- `docs/architecture/ADVANCED_DIRECTOR_GATE0_IDENTITY_AND_OBSERVABILITY_AUDIT.md`
- `docs/archive/PHASE95_DIRECTOR_RUNTIME_ALIGNMENT.md`

**Inventory conclusion:** the indexed result sets contain 74, 35, and 29 paths respectively. They include test and historical documentation matches. The runtime/source paths are the review queue; test and documentation matches are supporting evidence, not production call sites. Dynamic imports, generated code, runtime configuration, indirect calls and unindexed files remain outside what code search can certify.


## 16. Proposed concrete protocol profile — DPoP-bound Director workload access

This section narrows the protocol choice for implementation review. It is a proposed profile, not an active issuer or a claim that the current Gateway supports DPoP.

### 16.1 Access token

- Use a short-lived JWT/JWS signed with Ed25519 (JOSE EdDSA) by a dedicated KDO workload issuer.
- Require exact issuer and Director API audience, explicit key ID, fixed algorithm allow-list, registered agent subject, explicit workspace/platform scope, exact capability scopes, session ID, issue/not-before/expiry times, and unique token ID.
- Maximum access-token lifetime: five minutes.
- Bind the token to the registered agent proof key using the confirmation thumbprint claim (cnf.jkt).
- Do not accept bearer-only workload tokens. Missing or invalid proof-of-possession denies the request.

### 16.2 Per-request proof

Use an RFC 9449-style DPoP proof signed by the registered agent key. Validate at minimum:

- proof signature and key thumbprint match the token's cnf.jkt and active Agent Registry key binding;
- HTTP method (htm) and canonical target URI (htu) exactly match the incoming request;
- access-token hash (ath) matches the presented access token;
- issue time is within a short bounded window (target: 60 seconds);
- proof ID (jti) has not been used;
- server nonce is present, valid, bound to the intended audience/session, and consumed once.

Do not accept proof keys or key URLs selected from untrusted token headers. The proof key is already registered and pinned by the Agent Registry.

### 16.3 Durable replay handling

Use the same authoritative PostgreSQL store for short-lived server nonces and consumed proof identifiers, with unique constraints and atomic consume semantics. A proof is accepted only once. If the replay store is unavailable, reject the request with a service-unavailable response; never degrade to bearer-only authentication.

Dispatch idempotency is separate from DPoP replay prevention. If a client must retry after a consumed proof or network failure, it creates a fresh proof and reuses the same application idempotency key. The admission boundary must return the original durable result for that idempotency key and exact workspace/intent.

### 16.4 Key custody proposal and open approval

Use separate key domains:
- **Issuer signing key:** generated and held only by a dedicated, isolated issuer runtime in its protected secret store; never stored in Supabase tables, source control, logs, or the general Director API process. Resource servers receive only the public verification key set.
- **Agent proof key:** generated by the agent's own trusted runtime; private key remains in that runtime's protected secret store; only its public key and thumbprint are registered in KDO.
- **Gateway human HMAC:** remains a separate legacy human-actor binding key.
- **Event-provenance Ed25519:** remains a separate integrity/provenance key.

The exact issuer secret manager, isolated issuer hosting boundary, rotation owner, backup/recovery, and compromise runbook are still approval items. Do not create a key or secret until that boundary is confirmed. If the chosen hosting platform cannot isolate issuer secrets from the Director API process, stop and select a stronger custody boundary rather than silently co-locating the private key.

### 16.5 Registry and replay data-access proposal

Use dedicated Supabase PostgreSQL tables in the existing KDO project, with RLS enabled on exposed-schema tables and a private schema for internal-only tables where appropriate. Prefer a dedicated non-BYPASSRLS PostgreSQL role for the registry/replay repository with minimal table/function grants. Do not use SECURITY DEFINER functions as a shortcut around RLS; any such function would need a separately reviewed security model and restricted execution grants.

The actual project's role attributes, schema exposure, grants, policies, and connection options have not been inspected in this task. Therefore the preferred role design is not yet verified as deployable in the current project. No role, schema, table, policy, or secret has been created.

**Gate status:** protocol semantics are now specified to an implementable level. Key custody and the live database privilege boundary remain explicit blockers requiring verification/approval before runtime code or migrations.


## 17. Live KDO database verification — reuse the existing V71 workforce foundation

**Read-only inspection target:** Supabase project KDO, ref kfgutijhrywnxpsjjacd, reported ACTIVE_HEALTHY. No rows containing agent/user payloads were read, and no database writes were performed.

This inspection changes the storage recommendation: **do not create a parallel Agent Registry or parallel capability-grant table. Extend the existing V71 workforce tables.**

### 17.1 Existing durable identity and permission tables

The live database contains public.agent_identities and public.agent_capability_permissions. Their live columns match the source migrations:

- agent_identities: workspace_id, agent_id, name, purpose, agent_class, version, status, declared_capabilities, metadata, identity_fingerprint, created_at, updated_at.
- agent_capability_permissions: permission_id, workspace_id, agent_id, capability, effect, scope_json, version, permission_fingerprint, created_at.

Live constraints confirm:
- agent_identities has composite primary key (workspace_id, agent_id) and status check for proposed/active/suspended/retired.
- agent_capability_permissions has permission_id primary key, allow/deny effect check, and UNIQUE(workspace_id, agent_id, capability, permission_id). That composite uniqueness is effectively redundant with the globally unique permission_id and does not enforce one active grant per capability.
- There is no foreign-key constraint from agent_capability_permissions to agent_identities.
- Neither current table has key-binding, session, expiry, revocation, grantor/reason, or policy-revision columns.

The fingerprint columns are integrity fingerprints over application records; they are not signed workload credentials, key possession, or issuer proof.

### 17.2 Live database security posture observed

Read-only catalog inspection found:
- RLS is enabled on both existing tables, but FORCE ROW LEVEL SECURITY is false.
- The only policies returned for these tables were service_role SELECT policies.
- service_role has SELECT/INSERT/UPDATE/DELETE table privileges and rolbypassrls=true; it therefore bypasses the RLS policy boundary.
- anon and authenticated have no table privileges on these two tables.
- No custom KDO/Director/Agent PostgreSQL runtime role appeared in the inspected pg_roles query.

Therefore the existing V71 tables are private to trusted backend access today, but the current service-role path is not a least-privilege registry runtime boundary. Do not infer that the SELECT-only policy restricts service_role writes; BYPASSRLS makes that assumption false.

### 17.3 Existing persistence and write-through gap

The source migration 100 and services/v71_18_workforce_control_plane_persistence.py confirm that V71.18 hydrates the in-memory V71 registries from the durable tables and verifies fingerprints. Its PersistenceReport defaults mutations_durable to false; the inspected adapter does not provide general atomic write-through for all registry mutations.

The existing business onboarding writer also writes agent_identities directly. In the inspected staging source at the PR base, it constructs the AgentIdentity and writes identity.fingerprint(), and the reliability regression test asserts the stored fingerprint is not the old onboarding-provisioned literal. Therefore the older Gate 0 audit's literal-fingerprint finding is stale for this source snapshot and must not be treated as a current defect. However, the onboarding path does not create corresponding V71.2 capability permission rows in the inspected path. The direct writer and the V71.18 hydration-only adapter still need a canonical transactional write-through owner before the tables can safely authorize workload credentials.

### 17.4 Revised target design — extend, do not duplicate

Keep these existing tables as the identity and permission domain foundation, after repairing their write-through and integrity gaps:

1. Extend agent_identities with explicit accountable owner/provisioning provenance and monotonic lifecycle revision where required. Preserve the existing composite workspace/agent key and lifecycle vocabulary; do not change existing IDs or statuses casually.
2. Strengthen agent_capability_permissions with a real composite foreign key to agent_identities, grant lifecycle/expiry/revocation, issuer/approver actor, reason, and policy revision. Preserve explicit allow/deny semantics and define deny precedence.
3. Add separate companion tables only for genuinely new concerns: registered public-key bindings, workload sessions/revocation, DPoP nonce/JTI replay records, and append-only identity/grant security audit. Reuse agent_workforce_events only if its event semantics, append-only behavior, retention and access controls pass a separate review; its current run_id-oriented schema is not automatically a security audit ledger.
4. Make registry mutations transactional and durable before any token issuer trusts them. Repair onboarding fingerprint compatibility and add concurrent/multi-process tests.
5. Establish a least-privilege database access role. Live inspection found no such custom role. Verify whether a non-BYPASSRLS role and a supported connection path can be provisioned; otherwise isolate service-role use behind one repository with explicit scope predicates and adversarial tests. Do not grant any DB credential to agents.

### 17.5 Updated completion gate

The database *table foundation exists*, so the assignment is not to build a second registry from scratch. The implementation target is to harden and extend V71 in place, add only missing credential/session/replay/audit structures, establish a safe data-access boundary, and connect the verified workload principal to the Director's narrow route allowlist.

**Live inspection limitation:** role attributes, grants, table columns, constraints, and RLS policies were inspected through read-only catalog queries. This does not establish the exact Render connection credential currently used by every process, nor does it prove that no out-of-band role or secret exists beyond the inspected role query.


## 12. Engineering Worker autonomous session renewal

Engineering Workers use a separate session-renewal protocol; the Director browser-session renewal route is not reusable. The Engineering protocol has two exact machine-authenticated endpoints:

- `POST /director/workload/engineering/session-renewal-nonce`
- `POST /director/workload/engineering/session-renewal`

The challenge endpoint is reachable after the prior session expires, but it must independently verify the active Engineering Worker identity, exact worker ID and workspace, the single `engineering:execute_build` allow grant scoped to the configured environment, and the active, unexpired registered public-key binding. The challenge is short-lived, one-time, bound to the registered key thumbprint and the distinct `session_renewal` replay purpose.

The renewal endpoint requires an Ed25519 DPoP proof bound to its exact method and URI and the one-time challenge. The repository rechecks the identity, fingerprint, worker ID, key binding, key validity, and exact grant while holding transactional row locks. It retires expired active session rows, creates a fresh bounded session (default eight hours; hard maximum twelve hours), and writes an audit record with a machine actor marker. A live matching session is returned idempotently. Engineering Worker signing keys have no scheduled expiry: they remain valid until explicit owner-authorized revocation or rotation. Their public-key binding remains revocable, and every renewal still revalidates identity, key status, and the exact build-only grant.

Renewal MUST NOT:
- change key material, revoke/rotate the registered key, or change its no-scheduled-expiry policy;
- alter identity status, declared capabilities, or permission records;
- add publishing, Director, deployment, or other scopes;
- use a human owner credential, Supabase service-role credential, or the Director-only session renewal route;
- authorize job polling or execution as part of the renewal handshake.

The worker client may initiate this handshake only after the allowlisted no-active-session rejection from the issuance nonce endpoint. It retries the normal issuance exchange once; any other failure or a repeated rejection fails closed. The exact protocol routes are individually listed in the outer request-context public-path allowlist; no broad workload prefix is public. This machine session renewal is credential maintenance, not a grant or governance approval.
