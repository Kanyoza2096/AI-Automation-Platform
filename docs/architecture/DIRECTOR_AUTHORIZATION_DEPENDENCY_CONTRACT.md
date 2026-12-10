# Director Authorization Dependency Contract

**Status:** Proposed design contract; review required before implementation  
**Target branch:** `docs/director-workload-identity-contract`  
**Runtime changes:** None  
**Database migrations / secrets / deployment / feature flags:** None

## 1. Purpose

Define the small, typed authorization boundary that future Director routes may depend on after the Agent Registry, workload issuer, proof-of-possession, and replay controls have been implemented and reviewed.

This document is an interface contract, not an implementation instruction. It does not create an authentication path, grant authority, or authorize workload credentials today.

The intended separation is:

- Authentication establishes the verified principal and credential proof.
- Authorization evaluates current grants, resource scope, route policy, and governance.
- Admission decides whether a mission may enter the admitted state.
- Execution and external actions remain separately governed.

## 2. Canonical dependency surface

The future implementation should expose three deliberately distinct operations:

### `authorize_director_read(request, resource)`

Returns an allow decision only for an explicitly registered read projection. Inputs must include a server-resolved resource identity (for example, exact workspace and mission IDs), not caller assertions copied into a mutable context.

Required checks:
- verified workload principal and proof-of-possession;
- active Agent Registry record and active key/session;
- exact `director:read` grant for the resource scope;
- explicit route/projection allowlist entry;
- exact workspace membership and data projection filtering;
- current policy and governance constraints.

A GET method is not sufficient evidence that an endpoint is safe. Raw database access, unrestricted file access, cross-workspace reads, and unreviewed platform-wide projections are outside this operation.

### `authorize_director_dispatch(request, dispatch_intent)`

Returns an allow decision only to submit a typed, idempotent request to the canonical governed admission boundary.

Required checks:
- all workload authentication and registry checks above;
- exact `director:dispatch` grant;
- typed intent schema and bounded payload;
- exact workspace and referenced plan/objective ownership;
- idempotency and replay handling;
- admission policy evaluation by the existing authoritative admission service.

This dependency must not return an execution capability, worker handle, direct handler reference, approval token, or external-action credential. A successful authorization means only that the request may be submitted to admission. Admission may still deny or require a policy-specific human decision.

### `require_verified_human_decision(request, decision_scope, resource)`

Returns a verified human decision context only when the canonical request context proves:
- `principal_type == "human"`;
- `auth_method == "supabase_jwt"`, or a separately verified Gateway envelope that has been securely bound to that same human Supabase identity under the existing KCPG contract;
- the required human permission/role for the exact resource and workspace;
- any distinct-approver or other decision-specific policy.

A workload agent, service token, `is_species` flag, `species_privileges`, `kny_` workspace token, or caller-supplied actor label must never satisfy this dependency. Human approval semantics are policy-specific; this contract does not introduce universal approval or dual approval.

## 3. Structured decision object

Each authorization operation should return an immutable decision object with at least:

| Field | Meaning |
|---|---|
| `allowed` | Boolean result; false on any unresolved required check |
| `decision_id` | Unique audit/correlation identifier |
| `reason_code` | Stable machine-readable allow/deny reason |
| `principal_ref` | Verified principal type and immutable ID; never raw credential |
| `workspace_id` | Exact resolved workspace, or explicit platform scope where separately permitted |
| `resource_ref` | Canonical resource type and ID |
| `capability` | Exact requested scope, e.g. `director:read` |
| `policy_revision` | Policy version used for the decision |
| `grant_refs` | IDs/revisions of grants considered; no secret material |
| `governance_ref` | Admission/governance decision reference where applicable |
| `correlation_id` | Request correlation identifier |
| `evaluated_at` | Server-generated timestamp |

The object is evidence of one authorization evaluation, not a transferable bearer grant. It must not be accepted later as a substitute for re-checking current registry, revocation, resource, and governance state.

## 4. Deny-by-default reason codes

Use stable reason codes rather than exposing internal exception strings or secrets. Initial vocabulary:

- `AUTH_CONTEXT_MISSING`
- `WORKLOAD_PROOF_INVALID`
- `WORKLOAD_SESSION_REVOKED`
- `AGENT_NOT_ACTIVE`
- `KEY_BINDING_INVALID`
- `WORKSPACE_SCOPE_MISMATCH`
- `GRANT_MISSING`
- `GRANT_EXPIRED_OR_REVOKED`
- `ROUTE_NOT_ALLOWLISTED`
- `RESOURCE_NOT_FOUND_OR_NOT_VISIBLE`
- `POLICY_DENIED`
- `GOVERNANCE_NOT_SATISFIED`
- `REPLAY_DETECTED`
- `AUTHORITY_STORE_UNAVAILABLE`
- `HUMAN_PROVENANCE_REQUIRED`

Do not reveal whether a cross-workspace resource exists when denying access. Registry, grant, key, session, or replay-store failures deny protected access; they must not fall back to legacy broad privileges.

## 5. Request-context boundary

The existing `RequestContext` is used by canonical authentication and Gateway human binding. It is not, by itself, proof of a future workload credential.

When workload support is introduced, the verifier should create a distinct immutable verified-principal value (or a rigorously typed extension) populated only after signature, audience, time, proof-of-possession, registry, and key-binding validation. Route code must not construct this value from headers or request bodies.

The workload principal must not be represented by setting `species_privileges=True`, assigning a human role, or reusing the KCPG human actor envelope. Preserve the existing verified human Supabase JWT and signed Gateway-human semantics unchanged.

## 6. Route integration rules

- Unknown routes deny workload principals.
- Each allowlisted read route declares its projection, resource resolver, workspace filter, and data-sanitization contract.
- Each dispatch route accepts only a typed intent and calls the governed admission service; no generic POST authorization.
- Approval/rejection, policy administration, task execution, worker spawning, direct capability execution, publishing, remediation, secrets, and deployment routes remain outside the initial Director scopes.
- Human decision routes call `require_verified_human_decision` independently of workload authentication.
- Authorization must run at the server boundary and again at any separately callable service boundary that can be reached without that route.
- No dependency may infer authority from HTTP method, route name, agent description, model output, or admission receipt alone.

## 7. Error and outage behavior

- Missing or invalid caller proof: deny with an authentication failure.
- Valid identity but insufficient grant/policy/resource scope: deny with an authorization failure.
- Required authority store or replay protection unavailable: fail closed for protected operations and return an operationally distinguishable service-unavailable response.
- Never convert infrastructure failure into a successful legacy `species_privileges` or shared-secret fallback.
- Do not log raw tokens, private keys, DPoP proofs, nonces, or sensitive payloads.

## 8. Required tests before runtime adoption

1. Read scope cannot dispatch; dispatch scope cannot read outside its explicit projection allowlist.
2. Dispatch cannot approve, execute, spawn workers, invoke capabilities, publish, remediate, or deploy.
3. Workspace A cannot read or dispatch against workspace B, including when IDs are guessed.
4. Revoked/suspended agent, grant, key, session, expired token, replay, and registry outage all deny.
5. A human decision dependency rejects every agent and service principal, including one with a valid dispatch credential.
6. Gateway human binding remains a human identity and cannot be reinterpreted as an autonomous agent credential.
7. Legacy `kny_` tokens and `is_species` compatibility paths retain their explicitly documented semantics during staged migration, without widening workload authority.
8. Decision records contain stable reason codes and correlation references without credential leakage.
9. Admission success does not start a worker or authorize an external action.
10. Direct service-layer invocation cannot bypass the same authorization policy.

## 9. Implementation gate

Before writing runtime code, review this contract against the actual `RequestContext`, middleware order, Gateway signature validation, Director route dependencies, Supabase RLS/service-role model, registry schema, key custody, and replay-store design. Resolve the type boundary and failure semantics in tests first.

**No runtime dependency, token issuer, registry table, migration, secret, feature flag, deployment, or worker enablement is created or authorized by this document.**


## 10. Source-grounded integration constraints (staging baseline)

The inspected core/request_context.py RequestContext is a frozen dataclass but contains mutable dictionaries and legacy authorization shortcuts for species_privileges. Do not treat it as the future workload credential proof or route-scope evaluator. A verified workload principal must be a separate server-created immutable type; it must never be manufactured by setting principal_type, role, or species_privileges on a caller-derived context.

The inspected KCPG HMAC envelope verifier in core/security/deps.py maps a verified Gateway actor to a human context. It has a five-minute timestamp check; the inspected function does not itself consume a durable one-time request ID. Preserve this compatibility path as human-only, and implement workload proof-of-possession/replay controls separately. Do not reuse the Gateway HMAC secret.

The inspected Supabase service-role client bypasses RLS. Therefore, if the registry repository uses it, every lookup and mutation must enforce exact server-resolved scope in the repository and be adversarially tested; RLS is only defense-in-depth. Prefer a dedicated PostgreSQL runtime role without BYPASSRLS and with minimal grants if operationally supported. Workloads never receive service-role credentials.

These findings are from source inspection, not deployed configuration verification. No runtime changes are authorized by this contract.
