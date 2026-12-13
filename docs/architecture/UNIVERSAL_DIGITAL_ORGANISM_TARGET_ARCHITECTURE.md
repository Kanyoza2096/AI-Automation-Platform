# Universal Digital Organism Target Architecture

**Status:** Target architecture, not current capability
**Audit base:** `bb210697e3eb8ccad93ef47e700c5b036b2a7c71`
**Relationship to current KDO:** KDO is the implementation. UDO is the architectural destination. This document does not assert that KDO already reaches it.

## 1. Design rule

One universal intelligence and governance foundation, adaptable domain execution, and one common evidence, learning, telemetry and feedback plane.

The target does not add a second runtime, a second policy engine or a second execution authority. It composes the existing KDO boundaries:

| Existing component | Target role |
|---|---|
| `core/request_context.py` | Authenticated principal, workspace, role and permissions |
| `core/decision_gate.py` | Persisted decision for governed actions |
| `services/intelligence_policy_governance.py` | Advisory recommendation to governed `ActionIntent`, never execution |
| `services/director/execution_authority.py` | Mission execution authority |
| `services/director/orchestration/runtime.py` | Durable mission state machine and dispatch |
| `services/director/orchestration/contracts.py` | Explicit specialist adapter registry |
| `services/action_kernel.py` | One consequential external-action boundary |
| `services/intelligence_evidence_graph.py` | Evidence nodes and links |
| `core/evidence_provenance.py` | Provenance attachment |
| `services/v72_2_command_center_read_model.py` | Truthful operator read model |
| `core/metabolism.py` and `ai/gateway.py` | Budget and quota controls |
| `services/ai_policy.py` | Deterministic task-aware model routing |
| `core/autonomous_loop.py` | OODA loop |
| `services/v72_8_business_outcome_closed_loop_learning.py` | Advisory learning signals |

The target adds missing contracts and enforcement points around these components. It does not replace them.

## 2. System boundaries

```mermaid
flowchart TB
    subgraph Experience
        OP[Operator]
        CC[Command Center read model and UI]
    end

    subgraph Intelligence
        CTX[Domain and context service]
        BRAIN[AI Brain]
        DIR[Director]
        PLAN[Planner and forecaster]
        LEARN[OODA and learning]
    end

    subgraph Governance
        ADM[Admission]
        DEC[DecisionGate]
        POL[Policy governor]
        AUTH[Workspace authorization]
    end

    subgraph Execution
        SWARM[Adaptive swarm runtime]
        REG[Specialist registry]
        ADP[Specialist adapters]
        TOOLS[Native tools]
        KERNEL[Action Kernel]
    end

    subgraph Evidence
        EV[Evidence and provenance]
        VER[Independent verification]
        OUT[Outcome observation]
        REC[Reconciliation]
    end

    subgraph Resources
        RES[Resource controller]
        ROUTE[Model and provider router]
        BUDGET[Budgets and quotas]
    end

    OP --> CC
    CC --> DIR
    CTX --> BRAIN
    BRAIN --> DIR
    DIR --> ADM
    ADM --> DEC
    DEC --> POL
    POL --> AUTH
    AUTH --> PLAN
    PLAN --> SWARM
    SWARM --> REG
    REG --> ADP
    ADP --> TOOLS
    TOOLS --> KERNEL
    ADP --> EV
    KERNEL --> EV
    EV --> VER
    VER --> OUT
    OUT --> LEARN
    LEARN --> DIR
    RES --> SWARM
    RES --> ROUTE
    RES --> BUDGET
    EV --> CC
    VER --> CC
    RES --> CC
```

**Boundary rules**

1. The AI Brain is advisory. It does not admit, approve, dispatch or execute.
2. Admission is a deterministic policy decision over a proposal, workspace policy and resource envelope.
3. A DecisionGate decision is required for governed actions. A recommendation is not a decision.
4. The Director owns mission state. It does not own external provider credentials or bypass the Action Kernel.
5. A specialist registry records capability. It does not grant workspace authorization.
6. A workspace authorization record grants use of a registered capability inside one workspace. It does not grant external-action authority.
7. The Action Kernel owns consequential external execution. Specialist adapters do not.
8. Verification is separate from production. A producer cannot verify its own work as independent.
9. The command center reads truth. It never creates authority.

## 3. Target contracts

These are target contracts, not current APIs. Names are normative for future work; field names may be refined during implementation review.

### 3.1 `DomainProfile/v1`

```json
{
  "schema": "kdo.domain-profile.v1",
  "workspace_id": "ws_...",
  "domain_id": "domain_...",
  "display_name": "string",
  "sector_pack_ref": {"pack_id": "string", "version": "string"},
  "capabilities": [{"id": "string", "confidence": 0.0, "source_refs": ["ev_..."]}],
  "constraints": [{"id": "string", "kind": "regulatory|operational|technical", "source_refs": ["ev_..."]}],
  "systems": [{"id": "string", "kind": "string", "source_refs": ["ev_..."]}],
  "data_classes": ["public|internal|confidential|restricted"],
  "operator_confirmed_by": "principal_...",
  "confidence": 0.0,
  "status": "DRAFT|CONFIRMED|REJECTED"
}
```

Rules:

- Every non-trivial field has a source reference.
- A profile without operator confirmation cannot admit a mission.
- A profile cannot contain an authorization grant.

### 3.2 `SpecialistManifest/v1`

```json
{
  "schema": "kdo.specialist-manifest.v1",
  "specialist_id": "string",
  "version": "semver",
  "display_name": "string",
  "engine_id": "string",
  "capabilities": ["string"],
  "input_contract": "string",
  "output_contract": "string",
  "risk_class": "LOW|MEDIUM|HIGH|CRITICAL",
  "side_effect_class": "advisory_only|internal_write|external_action",
  "isolation": {"mode": "process|container|sandbox", "network": "none|allowlist", "filesystem": "read_only|workspace"},
  "resource_class": {"max_tokens": 0, "max_seconds": 0, "max_concurrency": 0},
  "evidence_contract": "string",
  "compatibility": {"min_runtime": "string", "max_runtime": "string"},
  "lifecycle": "DRAFT|VALIDATED|REGISTERED|DEPRECATED|RETIRED",
  "signature": "string"
}
```

Rules:

- A manifest is immutable for a version.
- Validation checks schema, capability uniqueness, contract presence, resource bounds and compatibility.
- Registration records the manifest. It does not authorize any workspace.
- A `side_effect_class` of `external_action` requires an Action Kernel action contract.
- A retired manifest cannot be selected, spawned or executed.

### 3.3 `MissionProposal/v1`

```json
{
  "schema": "kdo.mission-proposal.v1",
  "workspace_id": "ws_...",
  "objective": "string",
  "domain_ref": "domain_...",
  "requested_by": "principal_...",
  "tasks": [
    {
      "task_id": "string",
      "objective": "string",
      "engine_id": "string",
      "capability": "string",
      "depends_on": ["string"],
      "success_criteria": ["string"],
      "risk_class": "LOW|MEDIUM|HIGH|CRITICAL",
      "estimated_tokens": 0
    }
  ],
  "resource_envelope": {"max_tokens": 0, "max_provider_calls": 0, "max_seconds": 0},
  "evidence_requirements": ["string"]
}
```

Rules:

- The proposal is data. It has no authority.
- The proposal cannot name an unregistered specialist or a capability outside its manifest.
- The proposal cannot raise its own budget above the workspace policy.
- A task with an external side effect requires an action contract reference.

### 3.4 `ExecutionGrant/v1`

```json
{
  "schema": "kdo.execution-grant.v1",
  "workspace_id": "ws_...",
  "mission_id": "mission_...",
  "task_id": "task_...",
  "engine_id": "string",
  "capability": "string",
  "decision_id": "dec_...",
  "admission_id": "adm_...",
  "approval_id": "apr_...",
  "resource_lease_id": "lease_...",
  "expires_at": "timestamp",
  "granted_by": "principal_...",
  "constraints": {"max_tokens": 0, "max_seconds": 0}
}
```

Rules:

- The Director must present a valid grant to invoke an adapter.
- The grant is scoped to one workspace, mission, task, engine and capability.
- The grant expires.
- A grant does not authorize a different task, engine or workspace.
- An external action still needs a DecisionGate decision and an Action Kernel contract.

### 3.5 `EvidenceRecord/v1`

```json
{
  "schema": "kdo.evidence-record.v1",
  "evidence_id": "ev_...",
  "workspace_id": "ws_...",
  "mission_id": "mission_...",
  "task_id": "task_...",
  "producer_id": "specialist_...",
  "source": {"kind": "provider_receipt|document|observation|human", "uri": "string"},
  "captured_at": "timestamp",
  "content_hash": "sha256",
  "provenance": [{"actor": "string", "action": "string", "at": "timestamp"}],
  "trust_class": "VERIFIED|ATTESTED|UNVERIFIED|UNCERTAIN",
  "limitations": ["string"]
}
```

Rules:

- Evidence without a source and hash is `UNVERIFIED`.
- A provider receipt is not a business outcome.
- An uncertain receipt is `UNCERTAIN`, not success.
- Evidence is immutable. A correction is a new record linked to the old one.

### 3.6 `VerificationRecord/v1`

```json
{
  "schema": "kdo.verification-record.v1",
  "verification_id": "ver_...",
  "workspace_id": "ws_...",
  "mission_id": "mission_...",
  "task_id": "task_...",
  "producer_id": "specialist_...",
  "verifier_id": "reviewer_...",
  "method": "independent_review|deterministic_check|provider_receipt|operator_attestation",
  "checked_evidence": ["ev_..."],
  "result": "PASS|FAIL|UNCERTAIN|INSUFFICIENT_EVIDENCE",
  "independence": "INDEPENDENT|SAME_ACTOR|OPERATOR_ATTESTED",
  "reason": "string",
  "created_at": "timestamp"
}
```

Rules:

- `INDEPENDENT` requires `verifier_id != producer_id`.
- Operator attestation is valid but must not be reported as independent verification.
- `INSUFFICIENT_EVIDENCE` cannot complete a task.
- A failed verification cannot be overwritten by a later success without a new evidence record.

### 3.7 `OutcomeObservation/v1`

```json
{
  "schema": "kdo.outcome-observation.v1",
  "outcome_id": "out_...",
  "workspace_id": "ws_...",
  "mission_id": "mission_...",
  "objective_id": "obj_...",
  "observed_at": "timestamp",
  "metric": "string",
  "value": 0,
  "source_ref": "ev_...",
  "attribution": {"method": "direct|assisted|correlational", "confidence": 0.0},
  "verified": false
}
```

Rules:

- A business outcome is not inferred from an execution receipt.
- Attribution states its method. Correlation is not causation.
- Only verified outcomes feed learning as successes.

### 3.8 `ResourceLease/v1`

```json
{
  "schema": "kdo.resource-lease.v1",
  "lease_id": "lease_...",
  "workspace_id": "ws_...",
  "mission_id": "mission_...",
  "task_id": "task_...",
  "tokens": 0,
  "provider_calls": 0,
  "worker_seconds": 0,
  "expires_at": "timestamp",
  "state": "RESERVED|CONSUMED|RELEASED|EXPIRED"
}
```

Rules:

- A lease is reserved before invocation and released or consumed after.
- A lease cannot be reused across tasks.
- Concurrent missions cannot overdraw the workspace quota.
- An expired lease cannot authorize execution.

## 4. End-to-end mission sequence

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant Brain as AI Brain
    participant Director
    participant Admission
    participant Gate as DecisionGate
    participant Planner
    participant Swarm
    participant Registry
    participant Adapter
    participant Kernel as Action Kernel
    participant Evidence
    participant Verifier
    participant Learning
    participant CC as Command Center

    Operator->>Director: Mission proposal and objective
    Director->>Brain: Request context and options
    Brain-->>Director: Advisory recommendation, no authority
    Director->>Admission: Evaluate workspace policy and proposal
    Admission-->>Director: ADMIT, REQUIRE_APPROVAL, HOLD or REJECT
    Director->>Gate: Obtain decision for governed action
    Gate-->>Director: Persisted decision
    Director->>Planner: Build task DAG, forecast and uncertainty
    Planner-->>Director: Bounded plan and resource envelope
    Director->>Swarm: Spawn authorized specialists
    Swarm->>Registry: Resolve manifest and workspace grant
    Registry-->>Swarm: Registered and authorized specialist
    Swarm->>Adapter: Invoke with ExecutionGrant
    Adapter-->>Evidence: Contribution and source references
    Adapter->>Kernel: Consequential action, if contracted
    Kernel-->>Evidence: Receipt and ledger reference
    Evidence->>Verifier: Evidence package
    Verifier-->>Director: PASS, FAIL, UNCERTAIN or INSUFFICIENT
    Director->>Learning: Verified outcome observation
    Learning-->>Director: Advisory learning signal
    Director-->>CC: Mission truth projection
    CC-->>Operator: State, evidence, freshness and limitations
```

**Sequence invariants**

- The Brain response is a recommendation. It cannot carry a decision ID.
- Admission cannot spawn. The Director cannot admit itself.
- Planning cannot approve. Approval cannot execute.
- The Swarm cannot invent an engine or capability. It resolves from the registry and the grant.
- The Adapter cannot call a provider outside the Action Kernel for a consequential action.
- The Verifier cannot be the producer for an independent result.
- Learning cannot mutate policy. It can propose a policy change for review.

## 5. Specialist lifecycle

```mermaid
stateDiagram-v2
    [*] --> DRAFT
    DRAFT --> VALIDATED: schema, contract, resource and compatibility checks
    VALIDATED --> REGISTERED: registry record and signature
    REGISTERED --> AUTHORIZED: workspace policy grants engine and capability
    AUTHORIZED --> ACTIVE: first successful certification run
    ACTIVE --> DEPRECATED: newer version or operator decision
    DEPRECATED --> RETIRED: no new grants, existing grants expire
    RETIRED --> [*]
    VALIDATED --> REJECTED: validation failure
    REGISTERED --> SUSPENDED: security or health incident
    SUSPENDED --> REGISTERED: incident cleared
```

**Registration versus authorization**

| Question | Registry answer | Workspace authorization answer |
|---|---|---|
| Does the specialist exist? | Yes | Not applicable |
| Does it declare this capability? | Yes | Not applicable |
| May this workspace use it? | No | Yes or no |
| May this mission use it? | No | Yes or no, scoped to mission and task |
| May it execute an external action? | No | No; a DecisionGate decision and Action Kernel contract are still required |

The target makes one authorization function mandatory on every path that spawns or executes a specialist. `spawn_agent`, `assign_task`, `spawn_swarm`, `execute_agent` and `execute_approved_task` must all call it. A registered adapter alone is never enough.

## 6. Domain discovery and onboarding

```mermaid
sequenceDiagram
    autonumber
    actor Operator
    participant Discovery
    participant Evidence
    participant Pack as Sector pack registry
    participant Policy
    participant Cert as Certification

    Operator->>Discovery: Organisation description and source access
    Discovery->>Evidence: Capture documents, interviews and system facts
    Evidence-->>Discovery: Provenanced facts
    Discovery->>Discovery: Build DomainProfile draft
    Discovery->>Pack: Match declared capabilities and gaps
    Pack-->>Discovery: Candidate pack and unsupported capabilities
    Discovery->>Policy: Propose workspace policy and specialist allowlist
    Policy-->>Operator: Reviewable policy proposal, no activation
    Operator->>Policy: Approve or reject
    Discovery->>Cert: Run shadow mission in a bounded workspace
    Cert-->>Operator: Certification evidence and limitations
    Operator->>Pack: Activate confirmed pack version
```

**Onboarding rules**

- Discovery reads; it does not write policy or execute.
- A domain profile is confirmed by an operator.
- A sector pack is a candidate until a shadow mission produces evidence.
- An unsupported capability is reported as a gap, not simulated.
- Activation is a reviewed policy change with a rollback version.
- Cross-domain missions are composed from explicit domain profiles and contracts, not fuzzy routing.

## 7. Adaptive planning, replanning and worker lifecycle

**Planning**

- Decompose the objective into a DAG with explicit dependencies.
- Attach forecast, assumptions, uncertainty and success criteria to each task.
- Bound the plan by the admitted resource envelope.
- Select specialists only from registered and workspace-authorized capabilities.
- Record the decision memory consulted and its influence.

**Dispatch**

- Reserve a resource lease.
- Persist the task and agent assignment before invocation.
- Issue an `ExecutionGrant` scoped to workspace, mission, task, engine and capability.
- Invoke through the adapter registry with timeout and concurrency bounds.

**Worker lifecycle**

```mermaid
stateDiagram-v2
    [*] --> SPAWNED
    SPAWNED --> RUNNING: grant valid and lease reserved
    RUNNING --> COMPLETED: contribution and evidence recorded
    RUNNING --> FAILED: deterministic failure
    RUNNING --> TIMEOUT: bounded time exceeded
    RUNNING --> UNCERTAIN: provider result unconfirmed
    TIMEOUT --> RECONCILING
    UNCERTAIN --> RECONCILING
    RECONCILING --> COMPLETED: receipt confirms success
    RECONCILING --> FAILED: receipt confirms failure
    RECONCILING --> UNCERTAIN: still unconfirmed
    FAILED --> REPLANNING: policy allows a bounded retry or alternative
    UNCERTAIN --> HOLD: operator review required
    COMPLETED --> VERIFYING
    VERIFYING --> [*]: verified
    VERIFYING --> REPLANNING: insufficient evidence
```

**Replanning rules**

- A replan is triggered by a typed reason: dependency failure, timeout, uncertain receipt, insufficient evidence, budget exhaustion or new verified evidence.
- A replan cannot increase risk, budget or scope without a new admission and approval.
- A replan preserves prior evidence and decisions.
- A replan has a maximum count and a maximum cost.
- An uncertain outcome enters reconciliation, not blind retry.

## 8. Evidence and independent verification

**Evidence path**

1. Adapter returns a contribution with source references and limitations.
2. Evidence service stores an immutable record with a content hash and provenance.
3. The verifier receives the evidence package, not the producer's conclusion.
4. The verifier checks the source, the claim and the success criteria.
5. The verifier records independence and method.
6. The Director derives task completion only from a passing verification or a valid operator attestation.

**Verification rules**

- Producer and independent verifier identities must differ.
- A deterministic check is preferred where the criterion is machine-checkable.
- A provider receipt verifies execution, not business value.
- An operator attestation is recorded as `OPERATOR_ATTESTED`.
- `INSUFFICIENT_EVIDENCE` and `UNCERTAIN` cannot become `PASS`.
- A failed verification is evidence and must remain visible.

## 9. Outcome feedback and learning

```mermaid
flowchart LR
    E[Evidence record] --> V[Verification record]
    V --> O[Outcome observation]
    O --> A[Attribution]
    A --> L[Learning signal]
    L --> P[Policy proposal]
    P --> R[Human review]
    R -->|approved| C[Policy change with version and rollback]
    R -->|rejected| X[No change]
    L -. advisory only .-> D[Director planning]
```

**Learning rules**

- Only verified outcomes become learned successes.
- Attribution declares direct, assisted or correlational method.
- A learning signal is advisory and cannot grant authority or mutate policy.
- A policy change requires proposal, review, approval, activation and rollback metadata.
- Learning records survive restart and are queryable by workspace and mission.
- A learned pattern must carry its evidence and limitations.

## 10. Resource and model routing controller

**Resource controller**

- One lease per task.
- One accounting path for tokens, provider calls, worker seconds and external action cost.
- Reservation before invocation; consumption or release after.
- Workspace quota, mission envelope and task lease are checked together.
- Exhaustion fails closed with a stable reason code.

**Model routing**

- Task classification is deterministic.
- Routing uses task class, caller, context size and output budget.
- A larger model is not selected merely because the prompt is large.
- Fallback is ordered and recorded.
- Routing outcomes include provider, model, reason, latency, tokens and cost.
- A future adaptive policy may use observed quality and cost, but only as an advisory input to a reviewed routing policy.

## 11. Risk and action approval matrix

| Class | Examples | Minimum control | Execution authority |
|---|---|---|---|
| R0 Read-only | Analysis, retrieval, forecast, draft with no side effect | Authenticated workspace, evidence record | Specialist advisory only |
| R1 Internal reversible | Draft saved, internal note, non-public record | Workspace policy, audit, rollback path | Director within admitted task |
| R2 Bounded external reversible | Send an approved message, create a reversible record | DecisionGate where governed, exact action contract, idempotency, before/after evidence | Action Kernel |
| R3 Consequential external | Publish, payment, merge, staging release, customer communication | R2 plus risk-specific approval and independent review | Action Kernel after human approval |
| R4 Critical authority | Production deploy, credential or permission change, broad revocation | R3 plus dual control, step-up authentication, release authority and rollback proof | Named human authority; no machine-only path |

**Approval rules**

- Approval is action-specific and risk-specific. There is no blanket approval for every action.
- An approval is bound to workspace, action, target, parameters hash and expiry.
- A changed parameter invalidates the approval.
- A species override is a verified, audited exception, not a normal path.
- The AI Brain can recommend. It cannot approve.

## 12. Command-center truth model

The command center is an operator and evidence surface, not an execution surface.

**Truth contract**

- Every section has `state`, `dataClass`, `authoritySource`, `freshness`, `confidence`, `evidence`, `data` and `actionsAllowed`.
- `actionAuthorityGranted` is always false in the read model.
- Missing data is `UNAVAILABLE` or `UNKNOWN`.
- Stale data is visibly stale.
- A read model cannot trigger a job, adapter or provider.
- A UI action must call a separate governed API with its own admission, decision and approval.

**Minimum sections**

- Business health, objectives, opportunities, risks and decisions.
- Workforce, operations and outcomes.
- Evidence and verification coverage.
- Governance state, policy versions and approvals.
- Resource usage and quota.
- Specialist registry and workspace authorization state.

## 13. Security boundaries and failure modes

**Boundaries**

- Identity: authenticated principal and workspace from request context.
- Workload identity: token, DPoP proof, key, method, URI and nonce.
- Tenant: workspace-scoped queries, RLS and explicit predicates.
- Policy: persisted workspace policy and versioned approvals.
- Execution: Action Kernel for consequential actions.
- Evidence: immutable records and provenance.
- Operator: command center is read-only.

**Failure modes**

| Failure | Required behaviour |
|---|---|
| Admission policy missing | Do not admit. Return a typed denial. |
| Decision missing or forged | Do not execute. Fail closed. |
| DPoP replay store unavailable | Reject the proof. Fail closed. |
| Workspace mismatch | Deny before adapter invocation. |
| Adapter timeout | Mark uncertain and reconcile. Do not blind retry. |
| Worker crash | Detect stale wave, reconcile, do not auto-complete. |
| Provider receipt without object identity | Classify uncertain, not success. |
| Evidence missing | Hold or fail verification. |
| Verifier equals producer | Not independent. Record `SAME_ACTOR`. |
| Budget exhausted | Fail closed with `ai_quota_exceeded` or resource denial. |
| Registry DSN compromised | Separate per-workspace credentials or trusted broker required. |
| Command-center source missing | Report `UNAVAILABLE`, never fabricate. |
| Retired specialist selected | Reject before spawn. |
| Policy change without approval | Reject activation. |

## 14. Grounding in current repository patterns

The target intentionally follows existing KDO patterns:

- Fail-closed policy evaluation, as in `services/director/scheduled_mission_admission.py`.
- Explicit adapter registration, as in `services/director/orchestration/contracts.py`.
- Durable state transitions, as in `services/director/orchestration/runtime.py`.
- Bounded worker waves, as in `services/director/orchestration/worker_loop.py`.
- One execution boundary, as in `services/action_kernel.py`.
- Truthful unknown states, as in `services/v72_2_command_center_read_model.py`.
- Advisory learning, as in `services/v72_8_business_outcome_closed_loop_learning.py`.
- Deterministic routing, as in `services/ai_policy.py`.
- DPoP and workload identity, as in `core/director_workload_identity.py`.

The target does not assume a new database, a new queue, a new provider or a new deployment model. It assumes the existing KDO planes and adds the missing contracts and enforcement points.

## 15. What would make the target claim defensible

A UDO claim would require, at minimum:

1. A validated domain profile and specialist manifest for every active domain and specialist.
2. One workspace authorization gate on every spawn and execute path.
3. Independent verification for mission evidence, with producer and verifier separation.
4. A mission-level rollback or explicit unrecoverable state.
5. A resource controller that prevents quota overdraw under concurrency.
6. A learning loop that persists verified outcomes and survives restart.
7. A command center whose every section has source, freshness and evidence.
8. Staging runtime proof for admission, dispatch, execution, reconciliation and rollback.
9. Operator acceptance sign-off.
10. No unresolved critical security finding, including the shared registry DSN boundary.

Until then, the correct description is: KDO has a governed execution core and a partial Director-based organism architecture. It is not yet a Universal Digital Organism.
