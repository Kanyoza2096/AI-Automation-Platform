# Director Workload Identity — Route Authority Map

**Status:** Source-derived migration map; review required  
**Inspection ref:** `staging` at PR #624 base `64b4e3699d8b4fe9a9ea931d9fd62487e91b8054`  
**Primary source:** `services/director/api.py` (5,001 lines; 123 `@app` route declarations in the inspected snapshot)  
**Runtime changes:** Narrow `director:swarm` scope mapped to three exact advisory lifecycle routes (assessment, worker-wave, guarded finalization).  
**Purpose:** Identify which Director endpoints could eventually accept the narrow workload scopes, and which must remain unavailable to a Director workload principal.

This is a migration target, not a claim that the existing routes already enforce the proposed workload scopes. The current `_require_auth` helper accepts legacy shared credentials and, for writes, generally accepts a broad `species_privileges` context or a workspace operator/admin/owner. Some endpoints add stronger guards. These legacy semantics must not be carried into the workload verifier.

## 1. Authority rules

- `director:read` is limited to workspace-filtered, explicitly allowlisted read projections. It does not imply platform-wide read access.
- `director:dispatch` may submit one typed, idempotent request to the canonical governed admission boundary. It is not a general POST permission.
- `director:swarm` is a separate, narrow permission for advisory specialist assessment, bounded worker-wave execution, and guarded advisory finalization only. It does not grant governed task, capability, or external-action authority.
- A Director workload identity never receives human role, approval, platform super-admin, workspace-owner, or service-owner semantics.
- Admission approval/revocation, task/proposal approval/rejection, and any other human decision remain human-only.
- Governed task execution, task approval/assignment/verification/completion, handler invocation outside the three exact advisory lifecycle routes, remediation, publishing, and platform mutation remain denied to workload principals.
- Existing human and signed KCPG actor flows remain separate and unchanged during migration.
- Unknown or not-yet-classified routes deny workload credentials by default.

## 2. Candidate `director:read` route family

These endpoints are *candidates only after* a workspace-bound query/projection is demonstrated and the route is changed to use a typed scope dependency. A GET verb alone does not make a route safe.

| Route(s) | Intended classification | Conditions / current caveat |
|---|---|---|
| `GET /missions` | `director:read` | Workspace mission index only; enforce exact workspace from verified workload context. |
| `GET /missions/{mission_id}/orchestration/timeline`, `/health`, `/control`, `/orchestration/partial-result`, `/orchestration/recovery`, `/orchestration/cost`, `/orchestration/scope-audit`, `/orchestration/worker-waves`, `/orchestration/worker-waves/{wave_id}`, `/orchestration/tasks/{task_id}/evidence`, `/orchestration/collaboration` | `director:read` | Mission and task membership must be checked against the exact workspace. Sanitize secrets and internal credentials. |
| `GET /missions/graph`, `GET /tasks/{task_id}/recovery-assessment` | `director:read` | Must be workspace-scoped; current graph/task helpers contain legacy platform-privilege branches. |
| `GET /admission/approvals`, `GET /admission/approvals/audit`, `GET /admission/check` | `director:read` only if approved | Workspace-scoped admission metadata may be exposed as evidence. Do not expose approver secrets or allow the read scope to create/revoke approvals. Confirm whether approval data is considered sensitive governance evidence. |
| `GET /signals` | `director:read` only if approved | Existing code filters by workspace or legacy platform privilege; verify no cross-workspace leakage and that signal payloads are safe. |
| `GET /proposals`, `GET /proposals/{proposal_id}` | `director:read` only if approved | Verify proposal workspace ownership and sanitize model/tool payloads before workload access. |
| `GET /missions/{mission_id}/orchestration/tasks/{task_id}/evidence` | `director:read` | Already grouped above; task must be a member of the exact mission and workspace. |

### Platform-wide or unscoped reads — deny initially

The following are authenticated today but are not automatically safe for a workspace Director workload. They expose global cognition, engineering, operational, or platform state and currently rely on legacy identity or do not visibly enforce workspace projection in the route body:

- `GET /status`, `GET /organism/state`, `GET /decision-context`, `GET /briefing`
- `GET /engineering-awareness`, `GET /engineering-awareness/ledger`
- `GET /supervision/state` (workspace scope may be derived by supervisor identity; confirm exact store enforcement before allowlisting)
- `GET /tasks`, `GET /approvals`, `GET /engines`, `GET /diagnostics` and its root-cause/cascading/impact/recovery-plans subroutes
- `GET /decisions`, `GET /evaluation`, `GET /alerts`, `GET /capabilities`
- `GET /outlook`, `GET /allocation`, `GET /summary`, `GET /initiatives`, `GET /correlations`, `GET /daily-briefing`
- All `GET /learning/*`, `GET /ooda/*`, and `GET /meta/*` routes
- `GET /platform-state`, `GET /platform/cognition/authority`

Some may later gain explicit platform-service or platform-human scopes. They are not included in initial `director:read` by default. `GET /health` is an unauthenticated health probe and is not a workload evidence API.

## 3. Candidate `director:dispatch` boundary

**No existing generic Director POST endpoint is approved as a direct workload dispatch API.**

The closest existing boundary is:

- `POST /strategic-plans/{plan_id}/stage`: currently stages a strategic plan as workspace-owned approval tasks, revalidates collaboration provenance and calls `director.stage_strategic_mission`. It currently uses the generic write authentication helper and a fallback actor label; it does not itself establish a signed Director workload principal contract.

The safe target is a **new or explicitly adapted typed request endpoint** that:
1. accepts a bounded objective/plan reference, exact workspace, idempotency key and evidence references;
2. derives actor identity and scope only from verified workload context;
3. verifies active Agent Registry and `director:dispatch` grant;
4. submits to the existing governed workspace admission policy;
5. returns the durable admission result/receipt;
6. creates no worker process, executes no task and grants no external-action authority.

Do not let the workload call the existing stage route until its actor attribution, admission policy, workspace ownership, and no-execution semantics have been explicitly verified and tested. A dispatch token cannot create or approve its own human approval.

## 3.1 Separate `director:swarm` advisory execution boundary

Only these three workspace-scoped advisory lifecycle routes accept the scope:

| Route | Required scope | Permitted effect |
|---|---|---|
| `POST /missions/{mission_id}/orchestration/swarm/assess` | `director:swarm` | Bounded model assessment and registration of specialists already permitted by each canonical task's exact allowlist. |
| `POST /missions/{mission_id}/orchestration/worker-wave` | `director:swarm` | Run a bounded wave of already registered advisory specialists through the existing runtime and durable wave journal. |
| `POST /missions/{mission_id}/orchestration/advisory/finalize` | `director:swarm` | Record a `mission.partial` advisory outcome only after all specialists are terminal, collaboration is resolved, and canonical tasks remain unapproved. |

The middleware must verify the signed workload token, DPoP proof, live workspace-bound Agent Registry grant, environment, key/session state, and explicit `director:swarm` permission on every request. The Director route guard independently confirms that the verified workload principal, request context, mission workspace, and actor ID match exactly.

This scope is intentionally separate from `director:dispatch`. It cannot call swarm preview/spawn endpoints directly, task assignment or execution, approval/rejection, verification, task completion, recovery/reconciliation, direct capability execution, Guardian, Action Kernel, publishing, deployment, remediation, or arbitrary tools. The only executable contributions are advisory native adapters whose exact engine/capability pair is already persisted on the mission task and allowed by workspace policy. Every contribution remains `authority=none`; no task approval or verification is performed.

## 4. Human-only routes

These routes must not accept `director:read` or `director:dispatch` as a substitute for a verified human identity.

| Route(s) | Required authority |
|---|---|
| `POST /admission/approvals`, `POST /admission/approvals/{approval_id}/revoke` | Verified human actor; distinct approver rule remains enforced by AdmissionAuthority. |
| `POST /tasks/{task_id}/approve`, `POST /tasks/{task_id}/reject` | **Target:** verified human workspace operator for the exact task workspace. **Current gap:** `_require_workspace_task_operator` checks workspace and rejects `species_privileges`, but does not itself verify `principal_type=human` and `auth_method=supabase_jwt`; add that guard before workload credentials are introduced. |
| `POST /proposals/{proposal_id}/approve`, `POST /proposals/{proposal_id}/reject` | Verified human decision authority; review current endpoint guards and add explicit human-only dependency if missing. |
| `POST /strategic-plans`, `PATCH /strategic-plans/{plan_id}/revise` | Current code requires `_trusted_human_actor` and platform scope. Preserve human provenance; workload cannot impersonate creator. |
| `POST /supervision/cycles/{cycle_id}/reconcile` | Current code uses a supervisor reconciliation operator guard; preserve verified operator requirement. |
| `POST /missions/{mission_id}/orchestration/tasks/{task_id}/recovery-review`, `/reconcile`, `/handoff`, `/handoff/accept`, and related challenge/disagreement operator actions | **Target:** human workspace operator where the action changes operator-controlled state. **Current gap:** workspace/operator checks in this source snapshot do not consistently prove a human principal; inspect and strengthen each route before workload support. |

The approval endpoint `POST /admission/approvals` also enforces a distinct approver from the plan creator. This is a policy-specific two-person control, not a universal mission approval requirement.

## 5. Execution, mutation, and platform-control routes — deny to initial Director workload

Even when authenticated and workspace-scoped, these routes exceed the initial Director scopes:

- Mission swarm orchestration remains denied except for the three `director:swarm` routes above: `POST .../swarm/plan`, `/swarm/spawn`, `/worker-waves/{wave_id}/reconcile`, `/worker-waves/reconcile-stale`, and `/agents/{agent_id}/execute`.
- Task lifecycle/execution: `POST /missions/{mission_id}/orchestration/tasks/{task_id}/assign`, `/execute`, `/verify`, `/promote-advisory`, `/complete`, and the task dependency/verification/handoff mutations.
- Capability control: `POST /capabilities/{cap_name}/toggle`, `POST /capabilities/{cap_name}/execute`. The latter directly invokes a capability and must never be reachable through `director:dispatch`.
- Platform cognition/control: `POST /platform/cognition/assessment`, `POST /platform/cognition/authority/mode`, `POST /observe`, `/plan`, `/start`, `/stop`, `POST /detectors/run`.
- Learning mutations: `POST /learning/rebuild`, `POST /learning/reset/{capability}`.
- Any approval, rejection, remediation, publishing, secret, deployment, or external-action route.

Some collaboration endpoints (messages, answers, reconciliation, challenges, disagreement detection/resolution) are not direct external actions, but they mutate mission collaboration state. Keep them unavailable to the initial Director workload until their exact mutation semantics, actor provenance and operator policy are separately mapped. Do not classify every POST as dispatch.

## 6. Additional code findings requiring migration

### Legacy authentication is broader than the new contract

The inspected `_authenticate` / `_require_auth` helpers:
- accept a valid canonical request context, but retain direct fallback comparisons against `MASTER_API_TOKEN` and `PYTHON_SERVICE_TOKEN`;
- treat the master token as platform operator in `_require_platform_scope` when middleware did not attach a context;
- permit a `species_privileges` context to bypass the ordinary workspace role check for writes;
- use `species_privileges` to bypass workspace filtering in proposal/task helpers.

These are legacy compatibility behaviors, not acceptable workload-identity authorization rules. Remove the Director local shared-secret fallback only after the canonical service/human auth migration is prepared and tested; do not cut it over in this documentation task.

### Inconsistent guards to resolve before route migration

- `GET /engineering-awareness` and `GET /engineering-awareness/ledger` currently accept a workspace `owner` role or legacy species privilege while returning platform repository/deployment metadata. Their target should be explicit platform evidence scope, not an implicit workspace-owner exception.
- `POST /tasks/{task_id}/approve` and `/reject` use `_require_workspace_task_operator`, which rejects `species_privileges` and checks workspace ownership but does not independently assert a verified human principal in this source snapshot. Add an explicit human identity check before any autonomous principal is introduced.\n- `POST /proposals/{proposal_id}/approve` and `/reject` were not shown using `_trusted_human_actor` in the route-level helper inventory. Inspect their full call paths and add human-only guards before any autonomous principal is introduced.
- `POST /strategic-plans/{plan_id}/stage` uses `_trusted_actor` rather than `_trusted_human_actor`; it needs explicit actor provenance and a dedicated typed dispatch adapter before a workload may use it.
- `POST /missions/{mission_id}/orchestration/swarm/assess` includes both model assessment and spawn behavior; it is permitted only under the new separate `director:swarm` grant and its exact persisted task allowlists.
- `POST /capabilities/{cap_name}/execute` is a generic direct capability invocation endpoint, not a governed dispatch boundary.

## 7. Verification plan for the eventual route migration

For every route enabled for a workload scope, add tests proving:
- correct exact workspace succeeds and another workspace is denied;
- missing workspace, platform scope ambiguity, registry outage, revoked agent/grant/key and stale policy deny;
- `director:read` cannot invoke POST/mutation routes;
- `director:dispatch` cannot invoke direct capability execution, worker spawn, task execution, approval/rejection, publishing, remediation or deployment;
- `director:swarm` can invoke only the three exact advisory lifecycle routes and cannot invoke task assignment/execution, approval/rejection, verification, completion, reconciliation, publishing, remediation or deployment;
- agent cannot impersonate a human, workspace operator, platform super-admin, Gateway actor or service principal;
- legacy human Supabase JWT and signed KCPG human actor envelope still work;
- legacy `kny_` tokens retain workspace-only behavior;
- every authorization decision has structured reason codes and correlation/audit references.

**Current conclusion:** the initial Director workload has workspace-scoped read and typed governed-admission scopes, plus a separate `director:swarm` scope for exactly the bounded advisory assessment, worker-wave, and guarded advisory-finalization routes above. It still has **zero authority for governed task execution, task approval/assignment/verification/completion, direct capability execution, publishing, or platform control**. Every other endpoint denies by default.


## 8. Engineering Worker identity registration (separate from Director workload)

POST /workload/identities/engineering-worker is an owner/admin-only registry-administration route. It is not a Director workload-token route and does not accept workload principals.

- Requires a verified human Supabase JWT or verified KCPG signed human actor envelope, with exact workspace owner/admin role.
- Accepts only the dedicated worker process identifier and a meaningful audit reason; the Agent Registry agent_id is generated deterministically from the workspace and is distinct from both the process worker_id and API token ID.
- Creates one immutable, workspace-scoped identity in proposed state, with no declared capabilities.
- Atomically appends engineering_worker_identity_proposed to the existing workspace-scoped identity audit table.
- Creates zero capability permission rows, workload keys, workload sessions, or grants. It grants no Director, execution, publishing, or platform authority.
- Duplicate registration returns conflict and never overwrites an existing identity.
- Activation and any capability grants remain a separate governed lifecycle decision. A proposed identity is not evidence that the Engineering Worker is ready or authorized to poll/execute jobs.

The repository uses only the restricted KDO_AGENT_REGISTRY_DATABASE_URL writer connection; no service-role or Engineering build-queue database fallback is permitted. The migration extends the existing audit event allowlist without broadening table privileges.
