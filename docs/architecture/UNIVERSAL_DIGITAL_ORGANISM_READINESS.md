# Universal Digital Organism Readiness

**Status:** Audit report, documentation only
**Audit base:** `bb210697e3eb8ccad93ef47e700c5b036b2a7c71` (`staging`)
**Scope:** KDO at HEAD and working tree
**Claim boundary:** This report does not declare KDO a Universal Digital Organism, production ready, fully autonomous, or self-evolving. It records what the repository currently proves, what it only partially proves, and what remains unverified.

## 1. Executive finding

No capability area in this audit meets the full production-capability bar. All ten areas are **PARTIAL**. That does not mean the areas are absent. It means each area has real, test-backed components, but each also has a material gap that prevents a truthful end-to-end claim.

The strongest verified property is architectural separation:

- Intelligence is advisory.
- Admission is separate from planning.
- Planning is separate from approval.
- Approval is separate from dispatch.
- Dispatch is separate from external side effects.
- External side effects flow through one Action Kernel boundary.
- Workspace identity and persisted policy remain authoritative.
- Missing truth is reported as unknown, not fabricated.

The strongest implementation cluster is the Director mission runtime and its bounded advisory swarm. The weakest areas are generic domain discovery, universal specialist lifecycle and sandboxing, independent verification, rollback, truthful production observability, and runtime proof outside local tests.

**Counts by status**

| Status | Count |
|---|---:|
| VERIFIED IMPLEMENTED | 0 |
| PARTIAL | 10 |
| DESIGN ONLY | 0 |
| MISSING | 0 |
| UNVERIFIED | 0 |

`UNVERIFIED` is used for individual claims that could not be checked, not for a whole area when code and local tests exist. Section 7 lists those claims.
### Status definitions and assignment rules

| Status | Required evidence and meaning |
|---|---|
| VERIFIED IMPLEMENTED | The complete stated capability is implemented at its declared scope, has passing acceptance tests, and has evidence from the environment required by the claim. A production/runtime claim requires current runtime evidence; source presence or local tests alone never qualify. |
| PARTIAL | Some material part is implemented and evidenced, but at least one required behaviour, boundary, acceptance test or operating condition is incomplete or failing. Name the implemented slice and decisive gap. |
| DESIGN ONLY | A contract, proposal, architecture or roadmap exists, but no working implementation of the stated capability has been demonstrated. |
| MISSING | The capability is in scope and the audit found no implementation or design artifact that provides it. This applies only to the inspected repository snapshot. |
| UNVERIFIED | Evidence is unavailable, inaccessible, stale or insufficient to determine whether the capability exists or works. Do not use this as a synonym for PARTIAL or to hide a documented test failure. |

Assignment rules:
- Assess each independently testable sub-capability before rolling it up to an area.
- A broad area is PARTIAL when at least one material sub-capability is implemented but the area does not meet its complete acceptance bar.
- A sub-capability is MISSING only after repository inspection found no implementation or design; it is UNVERIFIED when the relevant evidence could not be inspected.
- A failed acceptance test is recorded as a failure and normally keeps the affected implemented capability PARTIAL.
- Roll-up counts state whether they count areas or sub-capabilities. The counts above are area-level counts.


## 2. Method and evidence standard

The audit inspected source, migrations, tests, workflows and architecture documents at the base commit. It then ran focused local tests. It did not connect to staging or production, did not run migrations, did not call providers, did not start workers, and did not inspect live data.

Evidence classes used below:

| Class | Meaning |
|---|---|
| Source | The symbol and call path exist in the repository. Presence alone is not runtime proof. |
| Unit | Isolated tests with fakes or in-memory stores. |
| Local integration | Multiple real components composed in-process with local stores, fakes or disposable files. No external service. |
| DB integration | PostgreSQL-backed tests. Skipped here because no database was available. |
| Runtime | Deployed process or staging/production evidence. Not obtained. |
| Synthetic | A test-defined domain or provider used to certify an extension seam. Not a production adapter. |

The strongest local integration evidence is `tests/reliability/test_wp7_end_to_end_integration.py`. Its harness explicitly states that it uses in-process stores, a Supabase-shaped outbox fake and disposable SQLite files. It does not start a worker, call a provider, run a migration or read production data.

## 3. End-to-end call path that actually exists

```mermaid
flowchart LR
    G[Goal or scheduled proposal] --> C[Context and AI Brain]
    C --> D[Director]
    D --> A[Admission and DecisionGate]
    A --> P[Strategic plan and task DAG]
    P --> S[Persisted swarm spawn]
    S --> W[Bounded worker wave]
    W --> R[AdapterRegistry]
    R --> N[Native engine adapter]
    N --> E[Evidence contribution]
    E --> V[Operator or receipt verification]
    V --> O[Outcome and learning signals]
    O --> D
    N -. consequential action .-> K[Action Kernel]
    K --> X[External provider]
    X --> L[Execution ledger and receipt]
    L --> V
```

### 3.1 Mission intake and admission

- `services/director/api.py` exposes mission, strategic-plan, swarm, worker-wave, task, evidence and verification routes.
- `services/director/scheduled_mission_admission.py` validates a workspace policy and returns a fail-closed decision. It never admits, writes, spawns or executes.
- `services/director/workspace_admission_policy_store.py` persists the workspace policy.
- `services/director/workspace_mission_admission_store.py` stores admission records and builds the workspace mission plan.
- `migrations/214_director_workspace_admission_policy.sql`, `migrations/215_director_workspace_mission_admission_contract.sql`, `migrations/216_director_atomic_workspace_mission_admission.sql`, `migrations/227_director_manual_mission_intake.sql` and `migrations/228_director_manual_content_admission_policy.sql` define the durable admission surface.
- `migrations/205_director_durable_admission_authority.sql` defines the durable authority used by `services/director/execution_authority.py`.

### 3.2 Director planning and runtime

- `services/director/planning.py` contains the strategic-plan contract and DAG validation.
- `services/director/orchestration/runtime.py` defines `MissionOrchestrationRuntime`.
- `execute_approved_task` requires a persisted task in `approved` status with a persisted `approved_by`, calls `MissionExecutionAuthority.require_mission`, checks dependencies, checks the assignment and capability, checks budget, and only then invokes the adapter.
- `services/director/orchestration/state_machine.py` owns allowed transitions and rejects invalid transitions.
- `services/director/orchestration/recovery.py` and the recovery routes assess interrupted work. Interrupted execution is flagged for reconciliation rather than blindly retried.

### 3.3 Swarm planning and worker execution

- `services/director/orchestration/swarm_planning.py` defines `SwarmLimits`, `SwarmCandidate` and `SwarmPlan`.
- `MissionOrchestrationRuntime.spawn_swarm` plans and durably registers agents. It does not execute them.
- `services/director/orchestration/worker_loop.py` defines `run_spawned_wave`. It re-reads the durable mission snapshot, accepts at most `MAX_AGENTS_PER_RUN = 4`, caps a run at `MAX_RUN_SECONDS = 120.0`, and trusts only persisted task, engine and capability assignments.
- The route `POST /missions/{mission_id}/orchestration/worker-wave` in `services/director/api.py` hydrates each agent from the workspace and mission scoped task store. Client-supplied objective text is not authoritative.
- The worker wave is advisory. The module docstring says it does not select tools, admit tasks or grant authority.

### 3.4 Specialist adapters

- `services/director/orchestration/contracts.py` defines `NativeEngineAdapter`, `EngineContribution` and `AdapterRegistry`.
- `AdapterRegistry.register` is explicit. Observer discovery or an LLM persona label does not register an adapter.
- `AdapterRegistry` enforces bounded per-engine concurrency and timeouts through a capacity store.
- `services/director/orchestration/registry_factory.py` builds four adapters: `content_intelligence`, `content_drafting`, `meta_engine` and `condition_engine`.
- The capability sets are narrow, for example `research.analyze`, `content.draft_text`, `platform.health.snapshot` and `calculate_brand_health`.

### 3.5 Consequential execution

- `services/action_kernel.py` defines `ActionKernel`, `ActionContract`, `ActionIntent` and `ActionResult`.
- The kernel is the common boundary for consequential external actions. It persists intents, enforces idempotency, uses the outbox path, records an execution ledger and requires durable decisions for governed actions.
- `services/outcome_verification.py` verifies an execution receipt, not a business KPI. `TrustedOutcomeVerification.business_outcome_verified` defaults to `False`.
- `services/intelligence_policy_governance.py` can produce a governed `ActionIntent` but explicitly cannot authorize external execution or invoke the Action Kernel.
- `core/decision_gate.py` requires a persisted decision for governed actions and rejects forged species overrides.

### 3.6 Evidence, verification and feedback

- `services/intelligence_evidence_graph.py` defines `EvidenceNode`, `EvidenceEdge` and `IntelligenceEvidenceGraph`.
- `core/evidence_provenance.py` attaches provenance to evidence.
- `services/autonomous_knowledge_evidence_reviewer.py` implements an independent knowledge-evidence reviewer.
- The mission verification route in `services/director/api.py` records **operator-attested** verification. Its response explicitly reports `verification_reference_independently_validated: False`.
- `core/autonomous_loop.py` implements an OODA loop. `lifecycle.py` boots it through `_boot_autonomous_loop`.
- `services/v72_8_business_outcome_closed_loop_learning.py` produces advisory learning signals. Its output states `actionAuthorityGranted: False` and `policyMutationAllowed: False`.

## 4. Capability matrix

The canonical machine-readable counterpart is `docs/architecture/udo_readiness_baseline.json`. It records the inspected snapshot, five status definitions, area-level roll-up, sub-capability evidence, exact regression IDs and separate local/CI validation runs. Validate it from the repository root with:

```bash
python scripts/validate_udo_readiness_baseline.py
python -m pytest -q tests/architecture/test_udo_readiness_baseline.py
```

The checker verifies repository-relative evidence paths, exact test identifiers, status vocabulary, evidence notes and area-level count consistency. It does not certify runtime behaviour or upgrade any capability status by itself.


| Area | Status | Strongest evidence | Decisive gap |
|---|---|---|---|
| A. Domain and context understanding | PARTIAL | 13 sector manifests, business onboarding, fact-slot discovery, deterministic cross-domain scenarios | No generic discovery from arbitrary organisational context; packs are code, not validated runtime manifests |
| B. Adaptive specialist ecosystem | PARTIAL | Explicit adapter registry, workload identity, key/session lifecycle, admission allowlists | No universal specialist manifest lifecycle, sandbox or retirement; allowlist enforcement is not uniform for every spawn path |
| C. Mission intelligence and planning | PARTIAL | Strategic plans, DAG validation, forecast model, plan evaluator, decision memory | Swarm planner tests fail; no uncertainty-aware replanning or causal reasoning proven end to end |
| D. Governed execution | PARTIAL | Admission, DecisionGate, execution authority, bounded workers, Action Kernel, recovery | No proven general rollback/compensation; no staging runtime proof; verification is operator-attested |
| E. Evidence and verification | PARTIAL | Evidence graph, provenance, execution receipts, knowledge reviewer | Knowledge create route bypasses the lightweight check; no independent mission verifier; business outcomes not verified |
| F. OODA and learning | PARTIAL | `AutonomousLoop`, outcome attribution, advisory closed-loop learning | Learning is advisory; no proof it persists, survives restart and changes future planning under policy |
| G. Resource, model routing and budgets | PARTIAL | Deterministic AI policy routing, daily gateway budget, monthly metabolism quota, mission budget checks | No unified adaptive resource controller across missions, providers, workers and workspaces |
| H. Native integrations and tool contracts | PARTIAL | Action Kernel, connector fabric catalog, receipts, idempotency, reconciliation | Catalog health and certification are `NOT_EXPOSED`; not all integrations are certified in runtime |
| I. Truthful observability and command center | PARTIAL | `CommandCenterReadModel`, control-plane read model, diagnostics route, metrics collector | No UI in this repository; metrics are process-local; command-center source tests fail in this checkout |
| J. Security and governance across layers | PARTIAL | DPoP, workload identity, RLS migrations, DecisionGate, policy governor, tenant boundary | Shared registry DSN is not an independent tenant boundary; policy enforcement is uneven across all spawn paths |

### Sub-capability gap register

This register makes material gaps visible beneath the ten PARTIAL area-level ratings. Statuses apply to the named sub-capability, not the whole area.

| Area | Sub-capability | Status | Evidence boundary / reason |
|---|---|---|---|
| A. Domain and context | Generic discovery from arbitrary organisational documents, interviews and connected systems | MISSING | The inspected repository has fact-slot discovery and predefined sector packs, but no general multi-source discovery pipeline producing a validated, provenance-bearing domain model. |
| A. Domain and context | Runtime validation, compatibility and activation lifecycle for domain manifests | MISSING | Sector declarations exist as code; a complete schema-validation, compatibility, signing and activation lifecycle was not found. |
| B. Specialist ecosystem | Universal specialist manifest lifecycle, including sandbox profile and retirement | MISSING | Native adapter contracts and identity lifecycle exist, but not the complete universal manifest and lifecycle contract. |
| B. Specialist ecosystem | Workspace policy authorization on every specialist spawn and execution path | PARTIAL | Scheduled/advisory paths enforce allowlists; operator-initiated paths are not uniformly covered. |
| C. Mission intelligence | Deterministic swarm candidate ordering and cap-rationale acceptance | PARTIAL | The local planner test command records two failing behavioural tests; the capability exists but does not meet its acceptance bar. |
| C. Mission intelligence | Evidence-driven bounded replanning with uncertainty propagation | MISSING | Manual plan revision exists; an end-to-end evidence-driven replanning loop satisfying the stated contract was not found. |
| D. Governed execution | General compensating rollback for consequential multi-step missions | MISSING | Recovery and reconciliation exist, but a general rollback/compensation mechanism was not found. |
| D. Governed execution | Staging runtime proof of the integrated execution path | UNVERIFIED | No staging connection or runtime evidence was obtained in this audit. |
| E. Evidence and verification | Independent mission-level verifier, distinct from operator attestation | MISSING | A knowledge reviewer exists, but mission verification is operator-attested and explicitly not independently validated. |
| E. Evidence and verification | Business outcome verification against an independently sourced KPI | MISSING | Receipt verification exists; trusted business-outcome verification defaults false. |
| F. OODA and learning | Durable learning that survives restart and demonstrably influences later planning | UNVERIFIED | Advisory learning signals exist; restart persistence and subsequent planning influence were not demonstrated. |
| G. Resources and routing | Unified adaptive resource controller across workspaces, missions, workers and providers | MISSING | Separate budget and routing components exist; the unified lease/accounting/controller contract is not present. |
| H. Integrations | Live provider certification and health evidence for every declared integration | UNVERIFIED | Catalog health/certification is not exposed and live provider checks were not run. |
| I. Command center | Working command-center UI backed by the inspected repository | UNVERIFIED | Read models and diagnostics exist, but this backend repository does not contain the command-center UI evidence. |
| J. Security and governance | Independent tenant isolation for the shared specialist registry | PARTIAL | Workspace/RLS controls exist, but a shared registry DSN is not proof of independent tenant isolation. |

These classifications are bounded to the inspected repository snapshot and evidence gathered for this audit. MISSING means no implementation/design was found for that specific capability in the inspected scope; it does not mean the broader area is absent. UNVERIFIED means the required evidence was not obtained. The area-level summary remains ten PARTIAL areas; sub-capability statuses are reported separately.

## 5. Area-by-area assessment

### A. Domain and context understanding

**Status: PARTIAL**

**Paths and symbols**

- `services/business_onboarding.py`: `BusinessOnboardingKernel`, `BusinessProfile`, `Playbook`.
- `playbooks/coffee_shop.yaml`, `playbooks/creative_agency.yaml`, `playbooks/generic.yaml`.
- `plugins/industries/base.py`: `SectorPackManifest`, `IndustryPlugin`.
- `services/vnext_sector_platform_read_model.py`: `PORTFOLIO`, 13 sector packs.
- `services/sector_action_contract_registry.py`: `build_sector_action_contract_registry`, which is a contract layer only and reports `sector_pack_grants_execution: False`.
- `services/business_discovery.py`: `BusinessDiscoveryService`, fact-slot discovery.
- `services/v70_11_cross_domain_business_orchestration.py`: `CrossDomainBusinessOrchestrator`, deterministic business scenarios.

**Demonstrated behaviour**

- A business profile can be extracted deterministically or through the internal gateway.
- A sector pack exposes a stable manifest with pack ID, version, capabilities, resources, policies, workflows, events and external actions.
- A synthetic fleet pack can be added in a test without changing the core, and it inherits workspace isolation.
- A synthetic sector action can use the canonical Action Kernel with idempotent replay.
- Cross-domain business scenarios are explicit and deterministic, not fuzzy AI routing.

**Tests**

- `tests/test_business_onboarding.py`.
- `tests/architecture/test_synthetic_sector_pack_certification.py`.
- `tests/architecture/test_cross_sector_execution_contract.py`.

**Gaps and risks**

- There is no generic domain-discovery pipeline that reads arbitrary documents, interviews, systems or environments and produces a validated domain model.
- Business discovery is a fact-slot questionnaire, not open-world context understanding.
- The 13 sector manifests are Python declarations. There is no schema validator, compatibility check, signing or runtime activation state.
- Cross-domain orchestration is a fixed scenario catalog, not general cross-domain planning.
- A manifest name is not evidence that the sector's external actions are production-certified.

**Prerequisites**

- A versioned domain-profile contract.
- Manifest validation and compatibility rules.
- A discovery pipeline with source provenance and operator confirmation.
- A capability-gap analysis that can select or reject a sector pack.

**Measurable acceptance criteria**

- A new domain can be onboarded from at least three source types without core code changes.
- The resulting profile has field-level provenance and an operator confirmation record.
- The domain manifest passes schema and compatibility validation.
- At least one synthetic domain completes discovery, planning, execution and evidence review in a local integration test.
- No discovery step can write policy, admit a mission or execute an action.

### B. Adaptive specialist ecosystem

**Status: PARTIAL**

**Paths and symbols**

- `plugins/industries/base.py`: `SectorPackManifest`.
- `services/director/orchestration/contracts.py`: `NativeEngineAdapter`, `AdapterRegistry`, `AdapterCapacityUnavailable`, `AdapterInvocationTimeout`.
- `services/director/orchestration/registry_factory.py`: `build_default_adapter_registry`.
- `services/v71_19_agent_registry_postgres_repository.py`: `PostgresAgentRegistryRepository`, identity, key and session methods.
- `services/director/workload_identity_api.py`: workload identity routes.
- `core/director_workload_identity.py`: DPoP issuer, verifier, replay store.
- `services/director/workspace_admission_policy_store.py`: persisted workspace policy.
- `services/director/scheduled_mission_admission.py`: `allowed_specialists` validation.

**Demonstrated behaviour**

- Adapter registration is explicit. A registered adapter declares its `engine_id` and `capabilities`.
- The registry bounds concurrency and invocation time.
- Specialist identities, workload keys and sessions have create, activate, renew and revoke operations.
- DPoP verification binds a proof to the exact access token, method, target URI and key. Replay is rejected. A missing replay store fails closed.
- Scheduled admission validates an explicit `allowed_specialists` list and rejects a task whose engine and capability are not allowed.
- Scheduled mission processing builds tasks only from registered workspace advisory adapters and policy pairs.

**Tests**

- `tests/test_director_workload_identity.py`.
- `tests/test_director_workload_identity_api.py`.
- `tests/test_workspace_admission_policy_store.py`.
- `tests/test_scheduled_mission_admission_policy.py`.
- `tests/architecture/test_synthetic_sector_pack_certification.py`.

**Gaps and risks**

- The four native adapters are a narrow specialist set. They are not a universal specialist ecosystem.
- There is no validated specialist manifest with lifecycle states, compatibility, sandbox requirements, resource class and retirement.
- Registration and workspace authorization are separate in the scheduled path, which is correct. The operator-initiated `spawn_swarm` path checks a registered capability and workspace operator identity, but it does not itself consult the workspace `allowed_specialists` policy for every engine type.
- `spawn_agent` and `assign_task` verify that the adapter declares the capability. They do not, by themselves, prove that the workspace policy allows that engine and capability pair.
- The runtime enforces `allowed_specialists` for the advisory dependency path for `content_intelligence` and `content_drafting`. That is not a general enforcement point for every adapter.
- There is no specialist sandbox or retirement proof. There is no evidence that a retired specialist cannot be spawned.

**Prerequisites**

- A specialist manifest schema with version, capability, risk class, isolation mode, resource limits and lifecycle.
- One authorization check that every spawn and execute path must call.
- A registry that distinguishes registered, workspace-authorized, active, deprecated and retired.
- Sandbox and retirement tests.

**Measurable acceptance criteria**

- Every spawn and execute path calls one workspace authorization function.
- A registered but non-authorized specialist is rejected before any task or agent event is written.
- A retired specialist cannot be spawned or executed.
- Manifest version incompatibility is rejected.
- At least one specialist runs in a declared sandbox profile with resource limits.
- Cross-workspace specialist use is denied in a DB-backed test.

### C. Mission intelligence and planning

**Status: PARTIAL**

**Paths and symbols**

- `services/director/planning.py`: strategic plan and DAG validation.
- `services/director/cognition/forecast.py`: `ForecastModel`, `ForecastReport`.
- `services/director/cognition/planning.py`: `PlanEvaluator`, `PlanCandidate`, `PlanReport`.
- `services/director/cognition/causality.py`: `OutcomeAttributor`, `AttributionReport`.
- `services/director/orchestration/swarm_planning.py`: `SwarmLimits`, `SwarmCandidate`, `SwarmPlan`.
- `services/director/orchestration/runtime.py`: `preview_swarm`, `spawn_swarm`, `ensure_task_dependencies_ready`.
- `services/director/api.py`: `PATCH /strategic-plans/{plan_id}/revise`.

**Demonstrated behaviour**

- Strategic plans are validated before admission.
- Tasks carry dependencies and the runtime checks dependency readiness.
- A forecast model produces a bounded forecast report.
- A plan evaluator can compare plan candidates.
- Outcome attribution groups observed outcomes.
- Swarm planning bounds total agents and parallel agents, and records rationale.

**Tests**

- `tests/test_director_mission_runtime.py`.
- `tests/test_director_swarm_planning.py`.
- `tests/test_adaptive_ai_routing.py` covers model routing, not mission planning.

**Observed test failure**

`tests/test_director_swarm_planning.py` has two failing tests in this checkout:

- `test_plan_records_binding_caps_in_rationale` expects `deferred_per_task_cap:1`, which is absent from the rationale.
- `test_swarm_plan_selects_one_candidate_per_task_before_second_candidate` expects `a1` before `a2`, but the planner selects `a2`.

These are planning-behaviour failures, not documentation issues. They are direct evidence that the planner is not yet at a trustworthy acceptance bar.

**Gaps and risks**

- Forecast and attribution exist, but causal reasoning is not established. `OutcomeAttributor` attributes observed outcomes; it does not prove a causal effect.
- Uncertainty is not consistently carried from forecast through plan selection, admission and execution.
- Replanning is a manual strategic-plan revision, not an evidence-driven autonomous replanning loop.
- Decision memory exists in parts, but there is no proof that prior decisions are retrieved and change a later plan under policy.
- The swarm planner has failing behavioural tests.

**Prerequisites**

- A plan contract that carries uncertainty and forecast assumptions.
- A replanning trigger based on verified evidence, budget and failure state.
- A decision-memory read path used by planning.
- Fixed planner tests and a deterministic tie-break rule.

**Measurable acceptance criteria**

- A plan exposes per-task forecast, uncertainty and assumptions.
- A failed or uncertain task can trigger a bounded replan without operator-authored task text.
- Replanning cannot increase budget or risk without a new approval.
- Decision memory is read during planning and the influence is recorded.
- All swarm planner tests pass, including deterministic tie-break and cap rationale.
- A causal claim is rejected unless it has an evidence path that supports it.

### D. Governed execution

**Status: PARTIAL**

**Paths and symbols**

- `services/director/execution_authority.py`: `MissionExecutionAuthority`, `MissionAuthorityDenied`, `MissionAuthorityStore`.
- `services/director/orchestration/runtime.py`: `execute_approved_task`, `execute_agent`, `approve_task`, `cancel_task`, `reconcile_task_attempt`.
- `services/director/orchestration/worker_loop.py`: `run_spawned_wave`.
- `services/director/orchestration/tenant_boundary.py`: `audit_event_scope`, `ScopeViolation`.
- `services/action_kernel.py`: `ActionKernel`, `ActionContract`, `ActionIntent`.
- `core/decision_gate.py`: `DecisionGate`, `DecisionSource`, `require_for_action`.
- `services/intelligence_policy_governance.py`: `IntelligencePolicyGovernor`.

**Demonstrated behaviour**

- A task must be persisted as approved with an approver before execution.
- Execution authority is checked before adapter invocation.
- Dependency readiness is checked.
- The assignment must match the requested engine.
- The adapter must declare the capability.
- Budget is checked before invocation.
- Worker waves are bounded to four agents and 120 seconds.
- Worker objectives are derived from persisted task context, not client text.
- Consequential external actions have one Action Kernel path with idempotency and an execution ledger.
- DecisionGate rejects missing, cross-workspace and forged decisions.
- Intelligence governance cannot execute external actions.

**Tests**

- `tests/test_director_mission_runtime.py`.
- `tests/test_director_admission_authority.py`.
- `tests/test_director_admission_api.py`.
- `tests/reliability/test_wp7_end_to_end_integration.py`.
- `tests/reliability/test_execution_ledger.py`.
- `tests/reliability/test_external_action_executor.py`.

**Gaps and risks**

- No general rollback or compensation contract is proven for a partially completed mission. There are local compensation paths in `services/director/core.py` and policy rollback metadata in workforce policy modules, but not a universal mission rollback.
- The verification step is operator-attested. It does not independently validate the evidence reference.
- No staging runtime proof was obtained.
- The worker wave lock is process-local. Durable status and version transitions are the cross-process protection, but that needs a multi-worker test.
- Admission and execution authority are strong, but specialist authorization is not uniformly enforced at every spawn path.

**Prerequisites**

- A mission-level compensation and rollback contract.
- A multi-worker concurrency test against the durable store.
- Staging evidence for admission, dispatch, worker execution and reconciliation.
- One authorization gate for every spawn and execute path.

**Measurable acceptance criteria**

- Every executed task has a persisted admission, decision and approval where required.
- A cross-workspace task cannot be executed even with a valid adapter.
- A task with an unapproved or mismatched assignment is rejected before adapter invocation.
- A worker wave cannot exceed its agent and time bounds.
- A failed multi-step mission produces a recorded compensation outcome or an explicit unrecoverable state.
- Two workers cannot claim the same task.
- Staging proof shows the same behaviour.

### E. Evidence and verification

**Status: PARTIAL**

**Paths and symbols**

- `services/intelligence_evidence_graph.py`: `EvidenceNode`, `EvidenceEdge`, `IntelligenceEvidenceGraph`.
- `core/evidence_provenance.py`.
- `services/outcome_verification.py`: `TrustedOutcomeVerification`, `OutcomeVerificationError`.
- `services/director/orchestration/runtime.py`: `verify_task`.
- `services/director/api.py`: `POST /missions/{mission_id}/orchestration/tasks/{task_id}/verify`.
- `services/autonomous_knowledge_evidence_reviewer.py`: `AutonomousKnowledgeEvidenceReviewer`.
- `api/routers/knowledge.py`: knowledge create and bulk create routes.

**Demonstrated behaviour**

- Evidence nodes and edges can be stored and linked.
- Provenance is attached to evidence.
- Execution receipts can be verified server-side.
- The verification route records an operator-attested verification event and reports that the reference was not independently validated.
- The knowledge reviewer has an independent-auditor prompt and trusted-source checks.
- Outcome verification distinguishes an execution receipt from a business outcome.

**Tests**

- `tests/test_evidence_provenance.py`.
- `tests/test_director_outcome_verification.py`.
- `tests/test_autonomous_knowledge_evidence_reviewer.py`.
- `tests/reliability/test_wp7_end_to_end_integration.py` includes `test_unverified_outcome_is_not_learned`.

**Observed test failure**

`tests/test_autonomous_knowledge_evidence_reviewer.py::test_knowledge_ingestion_uses_lightweight_checks_not_case_management` fails. The test expects `check_knowledge_entry(` in the create and bulk-create routes. The actual `create_knowledge_entry` route writes through `KnowledgeBase.add_document` and returns `review_status: "disabled"`. This is a real verification gap in the ingestion path, not a missing test.

**Gaps and risks**

- Mission verification is operator-attested, not independent.
- The verification response explicitly says the reference is not independently validated.
- The knowledge create route can write an entry without the expected lightweight check.
- There is no general independent reviewer for mission evidence.
- Business outcomes are not verified by `TrustedOutcomeVerification`.
- Uncertain provider results are handled in the execution plane, but the mission evidence contract does not yet prove the same discipline for every specialist contribution.

**Prerequisites**

- A source-snapshot and attestation contract for mission evidence.
- A reviewer identity separate from the producing agent.
- A verification record that states what was checked, by whom and against which source.
- A rule that uncertain evidence cannot complete a task or produce a success outcome.

**Measurable acceptance criteria**

- Every mission evidence item has a source, timestamp, hash and provenance chain.
- The verifier identity differs from the producer identity.
- A verification without an independently checked reference is recorded as `OPERATOR_ATTESTED`, not `VERIFIED`.
- The knowledge create and bulk-create paths run the required check and the failing test passes.
- An uncertain outcome cannot be promoted to a learned success.
- Business outcome verification is separate from execution receipt verification.

### F. OODA and learning

**Status: PARTIAL**

**Paths and symbols**

- `core/autonomous_loop.py`: `AutonomousLoop`, `_ooda_cycle`, `_process_event`.
- `lifecycle.py`: `_boot_autonomous_loop`.
- `services/director/cognition/causality.py`: `OutcomeAttributor`.
- `services/v72_8_business_outcome_closed_loop_learning.py`: `BusinessOutcomeClosedLoopLearning`, `LearningSignal`.
- `core/dreams.py` and `core/memory.py` provide memory primitives.

**Demonstrated behaviour**

- The OODA loop is implemented and booted in the application lifecycle.
- The loop observes events, orients, decides and acts with adaptive frequency.
- Outcome attribution and learning signals are produced.
- Learning signals are explicitly advisory and cannot mutate policy or grant authority.

**Tests**

- `tests/reliability/test_wp7_end_to_end_integration.py` includes an AI Brain to Director to Action Kernel to OODA path and an unverified-outcome learning test.
- OODA-specific tests exist in the broader suite, but no live runtime evidence was obtained.

**Gaps and risks**

- Learning is advisory. There is no proven path from a learned signal to a policy proposal, review, approval and activation.
- No proof that learning survives a restart and is retrieved by a later mission.
- No proof that the loop uses only verified evidence in production.
- The loop's in-process memory may not be the durable source of truth.
- No causal learning. Attribution is not causation.

**Prerequisites**

- A durable learning record with evidence references.
- A retrieval path used by planning.
- A policy-proposal path that requires human approval.
- A restart and replay test.
- A rule that unverified outcomes never become learned successes.

**Measurable acceptance criteria**

- A verified outcome produces a durable learning record.
- The record is retrieved in a later mission and changes a recommendation or plan, with the influence recorded.
- An unverified outcome produces no learned success.
- Restart does not lose the learning record.
- No learning path can mutate policy or grant authority without a separate approval.

### G. Adaptive resource, model routing and budgets

**Status: PARTIAL**

**Paths and symbols**

- `services/ai_policy.py`: `classify_ai_workload`, `select_ai_route`.
- `ai/gateway.py`: `LLMGateway`, `_Budget`, daily token budget.
- `core/metabolism.py`: `Metabolism`, `MetabolismError`, `ai_quota_exceeded`, monthly AI token budget.
- `services/director/orchestration/state_machine.py`: budget availability check.
- `services/v71_6_agent_budgets.py` and `tests/test_v71_6_agent_budgets.py`.

**Demonstrated behaviour**

- Model routing is deterministic and task-aware. An LLM does not choose the LLM.
- Routine classification stays on the smaller model; complex synthesis routes to the larger model; a cross-provider fallback exists.
- The gateway enforces a daily token budget.
- Metabolism enforces a monthly AI token budget and raises `ai_quota_exceeded`.
- Mission execution checks estimated tokens before adapter invocation.

**Tests**

- `tests/test_adaptive_ai_routing.py`.
- `tests/test_v71_6_agent_budgets.py`.
- `tests/reliability/test_wp7_end_to_end_integration.py` covers budget and outbox boundaries.

**Gaps and risks**

- There is no single resource controller that reserves budget across missions, agents, provider calls and workers.
- Mission budget, gateway daily budget and metabolism monthly budget are separate controls. Their interaction is not proven end to end.
- Routing is task-aware, not adaptive from observed cost, latency, failure or quality.
- No proof of quota fairness across workspaces or of hard stop behaviour under concurrent spend.
- Provider live calls were not tested.

**Prerequisites**

- A resource lease or reservation contract tied to mission and task.
- A single accounting path for tokens, provider calls and worker time.
- A routing feedback loop based on verified cost and quality.
- Concurrency tests for quota exhaustion.

**Measurable acceptance criteria**

- A mission cannot exceed its admitted token and call budget.
- Concurrent missions cannot overdraw a workspace quota.
- A provider fallback is recorded with the reason and cost.
- Routing decisions and outcomes are queryable by mission.
- Quota exhaustion fails closed with a stable reason code.

### H. Native integrations and tool contracts

**Status: PARTIAL**

**Paths and symbols**

- `services/action_kernel.py`: action contracts, idempotency, outbox, ledger.
- `services/vnext_connector_fabric_read_model.py`: `connector_fabric_catalog`, `connector_fabric_registry_integrity`, `build_connector_fabric_read_model`.
- `services/sector_action_contract_registry.py`: sector action contracts.
- `services/receipt_protocol.py`: canonical action types.
- `services/outcome_verification.py`: receipt verification.
- `services/external_reconciliation.py` and `services/v71_43_coordinated_result_verification_handoff.py`.

**Demonstrated behaviour**

- The connector fabric separates provider, capability, action contract, adapter, receipt, verification and reconciliation.
- The catalog reports registry integrity and explicitly reports health and certification as `NOT_EXPOSED`.
- The Action Kernel supports idempotent replay and durable execution records.
- Sector actions are declared as contracts, not executed by the sector pack.
- Receipts and reconciliation semantics exist.

**Tests**

- `tests/architecture/test_cross_sector_execution_contract.py`.
- `tests/reliability/test_execution_ledger.py`.
- `tests/reliability/test_external_action_executor.py`.
- `tests/reliability/test_external_reconciliation.py`.
- `tests/reliability/test_governed_connector.py`.

**Gaps and risks**

- Health and certification are not exposed. The catalog is architecture evidence, not operational proof.
- Not every declared sector action is bound to a contract. The read model uses `NOT_BOUND` for missing contracts.
- The connector catalog is read-only and does not prove a provider is reachable.
- Retry, idempotency and reconciliation are strong in the Action Kernel, but not uniformly proven for every native adapter or specialist tool.
- There is no universal tool permission model separate from Action Kernel action contracts.

**Prerequisites**

- A tool contract with permissions, risk class, idempotency, retry and timeout semantics.
- Health and certification sources that are real and queryable.
- A coverage test that fails when a declared external action has no contract.
- Runtime certification for each production connector.

**Measurable acceptance criteria**

- Every declared external action has a contract or is explicitly disabled.
- Every tool invocation has an idempotency key and an audit record.
- Retries are bounded and do not duplicate side effects.
- Health and certification are sourced from a real probe, not a static label.
- Reconciliation covers uncertain provider outcomes.

### I. Truthful observability and command center

**Status: PARTIAL**

**Paths and symbols**

- `services/v72_2_command_center_read_model.py`: `TruthValue`, `CommandCenterReadModel`, `build_command_center_read_model`.
- `services/vnext_platform_control_plane_read_model.py`: `build_platform_control_plane_read_model`, `commandCenterRole: OPERATOR_AND_EVIDENCE_UI`.
- `routes/command_center_routes.py`: `command_center_diagnostics`.
- `utils/metrics.py`: `MetricsCollector`.
- `core/slo_metrics.py`.
- `monitoring/prometheus` and `monitoring/grafana` configuration.

**Demonstrated behaviour**

- The command-center read model aggregates business health, objectives, opportunities, risks, decisions, workforce, operations, outcomes, evidence and governance.
- Missing truth is represented as unavailable or unknown.
- The read model never grants action authority.
- The diagnostics route is read-only and reports `UNKNOWN` when the production runtime is not installed.
- Metrics use bounded history and route templates to avoid unbounded cardinality.

**Tests**

- `tests/test_v72_2_command_center_read_model.py`.
- `tests/test_phase94_command_center_truth.py`.
- `tests/test_metrics_truth_contract.py`.

**Observed test failures**

`tests/test_phase94_command_center_truth.py` has two failures in this checkout:

- `test_command_center_critical_source_uses_canonical_system_health_key` cannot read `/workspace/project/gateway/src/routes/commandCenter.js`.
- `test_event_api_wrapper_source_contains_summary_field` cannot read `/workspace/project/kdo19/core/event_api.py`.

The tests depend on sibling repositories that are not present. The command-center truth tests therefore do not pass in this workspace.

**Gaps and risks**

- There is no frontend application in this repository. The command center is a backend read model and API, not a verified UI.
- Metrics are process-local. There is no Prometheus client export or durable cross-process aggregation in this repository.
- The monitoring configuration exists, but the application does not prove that it exports the expected metrics.
- Some truth tests are source-contract tests that depend on other repositories.
- No live command-center evidence was obtained.

**Prerequisites**

- A single truth source for each section with freshness and provenance.
- Real health and certification probes.
- A UI that consumes only the read model and never creates authority.
- Cross-process metric export.
- Tests that run without missing sibling repositories.

**Measurable acceptance criteria**

- Every command-center section has a state, source, freshness and evidence.
- Missing data is `UNAVAILABLE` or `UNKNOWN`, never a fabricated value.
- The UI cannot execute an action.
- A stale source is visibly stale.
- Metrics survive a process restart or are exported to a real metrics backend.
- The command-center truth tests pass in the repository that owns them.

### J. Security and governance across all layers

**Status: PARTIAL**

**Paths and symbols**

- `core/director_workload_identity.py`: DPoP issuance and verification.
- `middleware/request_context_middleware.py`: request context and Director DPoP workload detection.
- `services/director/workload_identity_api.py`: workload identity routes.
- `services/v71_19_agent_registry_postgres_repository.py`: registry writer and RLS.
- `migrations/212_v71_19_agent_registry_writer_rls.sql`, `migrations/213_v71_20_director_workload_key_sessions.sql`, `migrations/221_director_workload_identity_provisioning_audit.sql`, `migrations/224_workload_identity_audit_event_types.sql`, `migrations/225_director_swarm_authority_audit_event.sql`.
- `services/director/orchestration/tenant_boundary.py`: `audit_event_scope`.
- `core/plugin_execution.py`: `resolve_plugin_workspace`, `run_plugin`.
- `core/decision_gate.py`.
- `services/intelligence_policy_governance.py`.

**Demonstrated behaviour**

- DPoP binds a proof to the token, method, URI and key. Replay is rejected. The verifier fails closed when the replay store is unavailable.
- Workload identity routes are separated from the general service-role client.
- RLS is enabled and forced in the admission and registry migrations.
- Request context carries principal, workspace, role and permissions.
- Plugin execution resolves workspace through the platform boundary, not the client value.
- DecisionGate rejects missing, cross-workspace and forged decisions.
- The policy governor cannot execute external actions.
- The sector action registry reports that a sector pack grants no execution authority.

**Tests**

- `tests/test_director_workload_identity.py`.
- `tests/test_director_workload_identity_api.py`.
- `tests/test_director_workload_runtime.py`.
- `tests/test_v82_tenant_workspace_isolation.py`.
- `tests/test_director_admission_authority.py`.
- `tests/reliability/test_wp7_end_to_end_integration.py` includes cross-workspace denial and tamper-fail-closed cases.

**Gaps and risks**

- `PostgresAgentRegistryRepository` documents that `app.workspace_id` is set by the application process and is not an independent tenant-authentication boundary against a compromised process holding the shared DSN. Strong isolation requires a per-workspace credential or a trusted workspace-binding broker.
- The shared DSN is a real residual risk for the universal claim.
- Specialist authorization is not uniformly enforced on every spawn path.
- RLS migrations exist, but no live database verification was performed here.
- No live DPoP or workload identity runtime test was performed.
- The security posture is strong in code and local tests, but not proven in staging or production.

**Prerequisites**

- Per-workspace credentials or a trusted workspace-binding broker for the registry.
- One authorization gate for all specialist spawn and execute paths.
- Live RLS verification in a disposable database.
- Live DPoP and workload identity verification in staging.
- A cross-tenant adversarial test suite that runs against the real database.

**Measurable acceptance criteria**

- A compromised shared registry process cannot read or write another workspace's rows.
- Every specialist spawn and execute path checks workspace authorization.
- RLS is verified with positive and negative cross-tenant tests.
- DPoP replay, wrong key, wrong URI, wrong method and missing nonce all fail closed in staging.
- A forged species override is rejected.
- No sector pack can execute a consequential action directly.

## 6. Strongest verified strengths

1. **One execution boundary.** `ActionKernel` is the common path for consequential external actions, with idempotency, outbox and ledger.
2. **Admission is fail-closed.** Missing policy does not mean auto-admit. `evaluate_scheduled_mission_admission` returns a decision and does not write or execute.
3. **Execution authority is separate from planning.** `MissionExecutionAuthority` is checked before adapter invocation.
4. **Worker waves are bounded.** Four agents, 120 seconds, durable re-read of agent and task identity.
5. **Adapter registration is explicit.** A name or persona does not become a native capability.
6. **DPoP and workload identity are serious.** Token, method, URI, key and replay are bound and tested.
7. **DecisionGate rejects forged authority.** Missing, cross-workspace and forged species overrides are rejected.
8. **Truthful read models.** Command-center and control-plane models report unknown or unavailable rather than fabricate.
9. **Sector packs declare but do not execute.** The sector contract layer reports no execution authority.
10. **Local end-to-end integration exists.** WP7 composes AI Brain, Director, swarm, DecisionGate and Action Kernel in-process.

## 7. Unverified claims and missing evidence

The following claims cannot be made from this audit:

- KDO is a Universal Digital Organism.
- KDO is production ready or fully autonomous.
- KDO is self-evolving.
- All 13 sector packs are operational in production.
- All declared sector actions have working provider adapters.
- Connector health and certification are live.
- The command center has a working UI.
- The OODA loop improves future missions in production.
- Learning survives restart and changes planning.
- Every specialist spawn is authorized by workspace policy.
- Mission verification is independent.
- A failed mission can be rolled back.
- The shared registry DSN provides independent tenant isolation.
- Staging and production match the repository.
- Provider routing and fallback work against live providers.

Missing evidence includes staging runtime traces, live database RLS results, provider certification, multi-worker concurrency results, restart and replay results, UI evidence, and operator acceptance sign-off.

## 8. Validation performed

Focused local commands and outcomes at the audit base:

```text
python -m pytest -q --tb=short \
  tests/test_director_admission_authority.py \
  tests/test_scheduled_mission_admission_policy.py \
  tests/test_workspace_mission_admission_store.py \
  tests/test_director_native_engine_adapters.py \
  tests/test_director_mission_runtime.py \
  tests/test_evidence_provenance.py \
  tests/test_director_outcome_verification.py \
  tests/test_autonomous_knowledge_evidence_reviewer.py \
  tests/test_phase94_command_center_truth.py \
  tests/test_v82_tenant_workspace_isolation.py \
  tests/architecture/test_synthetic_sector_pack_certification.py \
  tests/architecture/test_cross_sector_execution_contract.py

Result: 161 passed, 3 failed
```

```text
python -m pytest -q --tb=short \
  tests/test_director_swarm_planning.py \
  tests/test_adaptive_ai_routing.py \
  tests/test_v71_6_agent_budgets.py

Result: 33 passed, 2 failed
```

```text
python -m pytest -q --tb=short \
  tests/test_director_admission_postgres.py \
  tests/test_workspace_admission_policy_postgres.py \
  tests/test_workspace_mission_admission_contract_postgres.py

Result: 3 skipped
```

```text
python -m pytest -q --tb=short tests/reliability/test_wp7_end_to_end_integration.py

Result: 7 passed
```

The failures are recorded in sections C, E and I. The PostgreSQL tests skipped because no database was available. No test result is treated as runtime proof.
Workflow evidence is reported separately from the local pytest transcripts above:

- GitHub Actions workflow run 49120909481 (run #596) failed in the aggregate step WP4-WP15 acceptance scripts (deterministic local fakes); its subsequent focused suite was skipped. The run metadata alone does not identify the failing assertion.
- On the updated PR head, workflow run 49123725183 also failed in that aggregate step. Its job log identifies exactly two failures: `tests/test_director_swarm_planning.py::test_plan_records_binding_caps_in_rationale` and `tests/test_director_swarm_planning.py::test_swarm_plan_selects_one_candidate_per_task_before_second_candidate`.
- That updated workflow step reported 2 failed and 75 passed. The two failing test IDs match the planner failures recorded in section C and in the local test transcript.
- This confirms the planner failures explain the updated run's aggregate-step failure; it does not retroactively prove the cause of the earlier run 49120909481.

## 9. Audit conclusion

KDO has a credible governed execution core and a real, bounded Director runtime. It does not yet have a universal specialist ecosystem, generic domain discovery, independent mission verification, a proven learning loop, a unified resource controller, or production-grade observability.

The correct next step is not a broad rewrite. It is to close the authorization, verification, planner, rollback and truth-model gaps in dependency order, with staging proof and operator acceptance. The target architecture and roadmap are in the companion documents.
