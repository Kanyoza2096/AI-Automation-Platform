# Director Adaptive Workforce Intelligence

**Status:** Implemented vertical slice; staged activation required
**Scope:** Director mission design, capability discovery, role synthesis, workforce validation, replanning and evidence-backed completion
**Compatibility:** Additive. Existing Scheduler → Director → Swarm runtime, specialist manifests, workspace authorization, mission admission, Action Kernel and publishing handoff are unchanged.

## 1. Decision

KDO must design a workforce from the mission, not from a fixed roster of agent personalities. The Director now:

1. derives structured capability requirements from admitted mission tasks, explicit operator requirements, and — when those leave the profile unresolved — a bounded, allow-listed model inference over the mission objective and task text;
2. discovers which capabilities are registered, executable, in scope and policy-eligible;
3. reports an explicit capability gap with confidence, evidence and safe next steps when a required capability does not exist;
4. composes temporary specialist roles from capabilities that already exist;
5. validates those roles against registry, tool availability, workspace policy, trust identity, budget, capacity and advisory authority before any spawn;
6. delegates the actual registration and spawn to the existing `MissionOrchestrationRuntime`;
7. replans within a bounded allowance as outcomes and evidence arrive;
8. assesses completion only from evidence-backed capability outcomes, and otherwise reports `PARTIAL`, `BLOCKED`, `UNSUPPORTED` or `NEEDS_EVIDENCE`.

The model is an interpreter, not an actor. It can label a mission's capability needs; it cannot call tools, choose adapters, grant authority, change policy or spawn agents. Its output is filtered against the trusted catalogue and canonical evidence refs. If the gateway is disabled, unavailable or returns invalid output, the deterministic profile is used and the design fails closed.

The Director never grants itself permission, never fabricates a capability, never self-installs code, never widens a workspace policy, and never claims a capability it cannot observe. Topic selection for content publishing remains Knowledge Base only; bounded inference never reintroduces internet research.

## 2. Existing mechanisms reused

| Concern | Existing owner reused by this slice |
|---|---|
| Mission state, task graph, budgets, agent records | `services/director/orchestration/state_machine.py`, `runtime.py` |
| Adapter discovery and native execution | `services/director/orchestration/contracts.py`, `native_adapters.py`, `registry_factory.py` |
| Specialist lifecycle and manifest validation | `services/director/specialist_manifest.py`, `capability_registry.py` |
| Non-executable capability inventory | `services/director/capability_registry.py` is a read-only projection for discovery; it is not a spawn source because only registered native adapters can execute |
| Workspace policy and specialist authorization | `services/director/orchestration/workspace_authorization.py` |
| Mission admission and execution authority | `services/director/admission.py`, `execution_authority.py`, `Action Kernel` |
| Bounded swarm selection | `services/director/orchestration/swarm_planning.py` |
| Mission health and evidence verification | `mission_health.py`, `verification.py`, `evidence` stores |
| Mission API auth and human-operator checks | `services/director/api.py` |

No second orchestration runtime, policy engine, budget ledger or evidence store was introduced.

## 3. Capability model

Implemented in `services/director/workforce/contracts.py`:

- `CapabilityRequirement`: capability id, `required|optional`, rationale, confidence, evidence refs, task ids, requested tools, risk class, side-effect class, origin (`task|operator|model_inference|policy`).
- `MissionCapabilityProfile`: mission id, scope, objective, requirements, success criteria, constraints, confidence, evidence refs, reason codes, inference provider/model/used.
- `CapabilityDescriptor`: capability, engine, source, scope, registration, executability, trust level, policy grant, side-effect class, risk, allowed tools, evidence.
- `CapabilityMatch`: full/no support, candidate descriptors, confidence, reason codes, policy grant.
- `CapabilityGap`: capability, necessity, kind, blocking, confidence, evidence, reason codes, safe next steps.
- `RoleManifest`: temporary role description with objective, responsibilities, required capabilities, engine, input/output contracts, dependencies, budget, risk, allowed tools, authority scope, trust identity, evidence and a deterministic fingerprint.
- `WorkforceDesign`: bounded role roster, deferred roles, gaps, status, reason codes, estimated tokens, confidence, replan counters.
- `WorkforceValidation`: validated and blocked roles, checks, reason codes, remaining budget.
- `WorkforceOutcome`: agent contribution projected into a capability outcome with evidence refs.
- `CompletionAssessment`: complete/partial/blocked/unsupported/needs-evidence with satisfied, missing, unsupported and blocked capabilities.
- `WorkforceReplanDecision`: bounded replan outcome with added roles, gaps, next design and operator flag.

### Trust and policy are separate facts

A descriptor can be:

- registered but not executable;
- registered and executable but manifest-unverified;
- registered but not granted by workspace policy;
- registered but out of mission scope;
- registered but internal-write or external-action.

Only a trusted, executable, in-scope, policy-eligible, advisory-only descriptor is selectable. Registration is not permission.

## 4. Lifecycle

Implemented in `services/director/workforce/`:

1. **Mission understanding** (`understanding.py`)
   - Reads admitted task rows from the runtime store.
   - Uses task capability metadata and explicit operator requirements first.
   - Produces an unresolved profile when task metadata is incomplete or no requirements exist.
2. **Bounded capability inference** (`inference.py`)
   - Runs only when the deterministic profile is unresolved and the model path is explicitly enabled.
   - Sends the objective, task descriptions, success criteria, constraints, existing requirements and an allow-listed capability catalogue to the existing internal LLM gateway.
   - Accepts only canonical catalogue capability ids. Unknown labels become `proposed.*` capability gaps, never executable roles.
   - Requires every requirement and gap to cite canonical evidence refs; confidence is bounded and advisory.
   - Rejects web/internet research for content-publishing missions and filters the catalogue to Knowledge Base retrieval plus content drafting.
   - Falls back deterministically on timeout, invalid JSON, schema violation, unsupported evidence or unavailable gateway (`capability_inference_unavailable`).
   - Never returns tool calls, engine ids, permissions or execution instructions; adapter selection remains catalogue-owned.
3. **Capability discovery** (`catalogue.py`)
   - Reads `AdapterRegistry.describe()` and `manifest_for()` only.
   - Never imports, invokes or activates a plugin.
   - Projects the persisted workspace policy into `CataloguePolicy`.
4. **Gap detection** (`catalogue.py`)
   - Distinguishes `capability_not_registered` from `capability_policy_denied`, `capability_manifest_unverified`, `capability_tool_unavailable`, `capability_scope_mismatch`, internal-write and external-action constraints.
   - A blocking gap makes the design `BLOCKED` or `UNSUPPORTED`; it never produces a fabricated role.
5. **Role synthesis** (`synthesis.py`)
   - One temporary role per `(task, capability, engine)`.
   - Bounded by role count, per-task count and token estimate.
   - Synthesized roles are always `advisory_only`, `authority_scope=advisory`, `authority_granted=False`.
   - Internal-write and external-action capabilities are not synthesized.
6. **Pre-spawn validation** (`validation.py`)
   - Identity verified, mission/scope/workspace match, policy grant, registry capability, trust identity, tool availability, advisory authority, budget, total capacity, per-task capacity and dependency scope.
   - A registered adapter without a validated specialist manifest is unverified by default. Test-only callers may explicitly disable that requirement; production wiring does not.
   - A missing workspace policy is treated as a disabled policy, never an implicit grant.
   - Validation is a separate decision from design. It never spawns.
7. **Runtime delegation** (`runtime_bridge.py`)
   - `preview` calls `MissionOrchestrationRuntime.preview_swarm`.
   - `spawn` calls `MissionOrchestrationRuntime.spawn_swarm` only after validation.
   - The runtime re-plans and re-authorizes every candidate. The bridge never writes mission state.
8. **Replanning** (`lifecycle.py`)
   - Triggered by evidence gaps or new requirements.
   - Adds at most the configured number of follow-up roles.
   - Follow-up roles use a replan identity salt so a retry is not confused with an already-spawned agent.
   - Replan budget is bounded; exhaustion returns `REPLAN_EXHAUSTED` and requires an operator.
9. **Completion assessment** (`lifecycle.py`)
   - A required capability is satisfied only by a `completed` outcome with at least one evidence reference.
   - A completed outcome without evidence is `NEEDS_EVIDENCE`, not complete.
   - Unsupported and blocked gaps remain visible in the assessment.

## 5. Authority separation

The design layer produces descriptions and decisions, not authority:

- `WorkforceDesign.authority_granted` is always `False`.
- `WorkforceDesign.execution_requested` is always `False`.
- `RoleManifest.authority_scope` is always `advisory`.
- `RoleManifest.side_effect_class` is always `advisory_only`.
- `WorkforceAdmissionContext` rejects any caller assertion of external-action authority.
- `spawn` requires a verified human workspace operator at the API boundary.
- The runtime still enforces workspace policy, mission admission, task approval, execution authority, budget and stop conditions.

The Director can recommend a workforce. It cannot approve its own recommendation, grant a tool, publish content, deploy, change credentials, or retry a mission.

## 6. Runtime API

New routes in `services/director/api.py`:

- `POST /missions/{mission_id}/orchestration/workforce/design` — read-only design and validation.
- `POST /missions/{mission_id}/orchestration/workforce/preview` — bounded runtime roster preview; no state mutation.
- `POST /missions/{mission_id}/orchestration/workforce/spawn` — human-operator-only validation and runtime spawn.
- `POST /missions/{mission_id}/orchestration/workforce/completion` — evidence-backed completion assessment; does not complete the mission.
- `POST /missions/{mission_id}/orchestration/workforce/replan` — bounded replan decision; does not spawn.

Default responses are operator views with `status`, `headline`, `reason_codes`, role summaries, gap next steps and an `understanding` summary. The understanding summary exposes required/optional capabilities, confidence, reason codes and only the inference provider/model/used flag; it does not expose prompts or raw model output. Raw mission snapshots, role fingerprints and internal policy records are not returned by default.

## 7. Status and reason codes

Design statuses: `READY`, `PARTIAL`, `BLOCKED`, `UNSUPPORTED`, `NEEDS_REVIEW`.

Validation statuses: `VALIDATED`, `PARTIAL`, `DENIED`.

Completion statuses: `COMPLETE`, `PARTIAL`, `BLOCKED`, `UNSUPPORTED`, `NEEDS_EVIDENCE`.

Replan statuses: `NOT_REQUIRED`, `REPLANNED`, `BLOCKED`, `UNSUPPORTED`, `REPLAN_EXHAUSTED`, `REQUIRES_OPERATOR`.

Representative reason codes:

- `capability_not_registered`
- `capability_policy_denied`
- `capability_manifest_unverified`
- `specialist_manifest_unverified`
- `capability_tool_unavailable`
- `capability_scope_mismatch`
- `capability_internal_write_requires_governed_execution`
- `capability_external_action_requires_decision_gate`
- `capability_inference_unavailable`
- `capability_inference_invalid`
- `capability_catalogue_unavailable`
- `capability_inference_workspace_not_enabled`
- `publishing_internet_research_forbidden`
- `publishing_knowledge_base_task_required`
- `publishing_content_draft_task_required`
- `mission_budget_exhausted`
- `workspace_policy_missing`
- `workspace_policy_disabled`
- `role_exceeds_remaining_budget`
- `role_not_authorized_by_workspace_policy`
- `actor_identity_unverified`
- `workspace_boundary_mismatch`
- `capacity_deferred`
- `replan_budget_exhausted`
- `all_required_capabilities_evidence_backed`
- `completion_evidence_missing`
- `partial_capability_evidence`

## 8. Tests

Focused suites:

```bash
python -m pytest \
  tests/test_director_adaptive_workforce.py \
  tests/test_director_adaptive_workforce_runtime.py \
  tests/test_director_adaptive_workforce_api.py \
  tests/test_director_adaptive_workforce_inference.py -q
```

Coverage includes:

- familiar missions and multi-engine unfamiliar missions;
- free-text missions resolved through bounded canonical inference;
- hallucinated capabilities converted to explicit proposed gaps;
- inference-provider failure returning a deterministic, fail-closed profile;
- model-requested unavailable tools and external-action authority rejected before design;
- workspace inference allowlist failing closed outside the activated workspace;
- Knowledge Base-only guard for content publishing with no web research, including declared research tasks without a model;
- role synthesis from existing capabilities only;
- unregistered capability, unverified manifest, denied policy, unavailable tool, internal-write and external-action gaps;
- budget exhaustion and insufficient budget;
- identity and workspace boundaries;
- bounded replanning and replan exhaustion;
- evidence-backed completion, missing evidence, blocked and unsupported outcomes;
- runtime preview/spawn delegation and real agent execution;
- API injection of a bounded inference provider and operator-view shape;
- no state mutation for design/preview and no spawn on denied policy, identity or publishing guard.

Regression suites used during the slice:

```bash
python -m pytest \
  tests/test_director_swarm_planning.py \
  tests/test_director_swarm_assessment.py \
  tests/test_director_mission_runtime.py \
  tests/test_director_swarm_plan_preview.py \
  tests/architecture/test_specialist_manifest.py -q
```

## 9. Staged rollout and activation gates

### Gate 0 — code present, runtime disabled

- All workforce endpoints require the existing mission runtime flag and workspace auth.
- `KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED` is added but defaults to disabled; deterministic understanding remains the default.
- Exit: focused tests pass; no migrations; no production configuration change.

### Gate 1 — design and preview only

- Allow `design` and `preview` for one allowlisted staging workspace.
- Verify operator views, gap taxonomy and zero state mutation.
- Exit: no unexpected `agent.spawned` events; policy-denied and unsupported missions remain denied.

### Gate 1b — bounded capability inference in shadow mode

- Set `KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED=true` and put exactly one staging workspace ID in `KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_WORKSPACES`.
- The allowlist is comma-separated and fails closed: an empty allowlist disables inference even when the flag is on. `*` is reserved for an explicit deployment-wide opt-in.
- Compare inferred requirements with operator-authored task capabilities; do not spawn from inferred designs yet.
- Verify canonical-id filtering, evidence refs, confidence bounds, fallback on gateway failure and the publishing Knowledge Base guard.
- Exit: no unknown capability reaches a role; every inferred design remains advisory and policy-validated; rollback is setting the flag to `false` or removing the workspace from the allowlist (no migration).
- The gateway must be reachable through the existing internal provider; no new network egress, tool or credential is introduced.

### Gate 2 — spawn for allowlisted staging workspace

- Allow `spawn` for a verified human operator.
- Verify runtime re-authorization, budget accounting, idempotency and agent records.
- Exit: no task approval, publish, deploy or external action; agents remain advisory.
- Rollback: disable the mission runtime flag; no data migration to reverse.

### Gate 3 — bounded replanning

- Enable replan decisions for the allowlisted workspace.
- Verify replan exhaustion and operator escalation.
- Exit: no automatic retry loops; replan count bounded by design.

### Gate 4 — evidence-backed completion

- Use completion assessment alongside mission health; it does not replace canonical verification.
- Exit: no completion claim without evidence refs; blocked/unsupported outcomes remain explicit.

### Gate 5 — platform-scope missions

- Platform scope requires explicit platform authority and caller-supplied task rows because the workspace task store is not a platform task source.
- Do not enable until a canonical platform task source exists and is reviewed.

### Global activation conditions

- Workspace policy revision is present and valid.
- Specialist manifests are registered and trusted.
- Budget limits are configured.
- Audit logging and mission-health observability are live.
- No production migration, deployment, secret, grant or flag change is part of this slice.

## 10. Known limitations and non-goals

- Platform-scope task loading is not implemented in this slice; callers must supply task rows.
- Synthesized roles are advisory only. Internal-write and external-action capabilities remain governed by existing paths.
- The slice does not add a new persistence table. Designs are recomputed deterministically from mission tasks, catalogue and policy.
- The slice does not implement a general natural-language capability classifier. Capability ids must come from task metadata or an authorized caller.
- The slice does not change Scheduler → Director → Swarm sequencing or the KB-grounded publishing requirement.
- The slice does not change or merge unrelated in-progress work.

## 11. Rollback

- Disable the existing Director mission runtime flag.
- Stop calling the new routes.
- No schema migration, backfill or data deletion is required.
- Existing swarm, mission health, admission, policy and publishing paths are untouched.

## 10. Design diagnostics

`services/director/workforce/diagnostics.py` explains an empty or partial
design. Every `design` and `preview` response carries a `diagnostics` block:
status, `blocked`, `blocked_reason`, blocking reason codes, role and gap counts,
the inference provider/model/used triple, and a cause plus next action per
reason code.

It is derived, never authoritative. It cannot add a role, clear a gap or change
`validation.allowed`; `execution_authority_granted` stays `False`.

Why it exists: the envelope already carried the cause in `reason_codes`, but
operators see a panel, not a payload. An empty design read as "not working" with
no explanation, and the reason codes were nested two levels down.

### Why a fresh mission always designs empty without inference

A task only receives a `capability` when it is assigned
(`state_machine.py`, `task.assigned`). Design runs before assignment. So for a
newly admitted mission the deterministic designer has no capability metadata to
read: it returns zero requirements, zero roles and zero gaps, with
`task_capability_metadata_incomplete` and
`mission_capability_requirements_unresolved`. Bounded model inference is the
only path that can design a workforce before assignment, which is why the
activation flag in section 9 is the difference between an adaptive workforce and
an empty one.

