# Universal Digital Organism Roadmap

**Status:** Dependency-ordered implementation roadmap
**Audit base:** `bb210697e3eb8ccad93ef47e700c5b036b2a7c71`
**Rule:** This roadmap is documentation only. It does not authorize runtime changes, schema changes, policy changes, deployments or feature-flag changes. Each work package must be its own bounded change with its own review.

## 1. Planning assumptions

- Reuse the existing KDO planes. Do not build a second Director, policy engine, Action Kernel, evidence store or command center.
- Fix authorization, verification, planning, rollback and truth gaps before adding new domains or a UI.
- Keep every work package small enough for one reviewable pull request.
- Do not widen an active pull request to absorb this roadmap.
- No work package is complete because code exists. Completion requires tests, evidence, operator acceptance where required, and a rollback path.

## 2. Dependency graph

```mermaid
flowchart LR
    WP01[WP-01 Truth baseline]
    WP02[WP-02 Specialist manifest]
    WP03[WP-03 Workspace authorization gate]
    WP04[WP-04 Evidence and independent verification]
    WP05[WP-05 Domain onboarding]
    WP06[WP-06 Planning and replanning]
    WP07[WP-07 Resource controller]
    WP08[WP-08 Learning loop]
    WP09[WP-09 Command center truth]
    WP10[WP-10 Cross-domain certification]

    WP01 --> WP02
    WP02 --> WP03
    WP03 --> WP04
    WP02 --> WP05
    WP03 --> WP06
    WP04 --> WP06
    WP03 --> WP07
    WP04 --> WP08
    WP07 --> WP08
    WP04 --> WP09
    WP07 --> WP09
    WP08 --> WP09
    WP05 --> WP10
    WP06 --> WP10
    WP07 --> WP10
    WP08 --> WP10
    WP09 --> WP10
```

**Safe parallelism**

- WP-04 and WP-05 can run in parallel after WP-02 and WP-03, because verification and domain onboarding touch different code areas.
- WP-07 can run in parallel with WP-04 once WP-03 is complete.
- WP-09 must wait for WP-04, WP-07 and WP-08 so it does not display unverified or unaccounted truth.

**Sequential constraints**

- WP-03 must follow WP-02 because authorization needs a manifest to authorize.
- WP-06 must follow WP-03 and WP-04 because replanning needs an authorization gate and verified failure reasons.
- WP-08 must follow WP-04 and WP-07 because learning needs verified outcomes and accounted resources.
- WP-10 must be last because it certifies the integrated result.

## 3. Work packages

### WP-01 — Truth baseline and regression register

**Objective:** Turn this audit into a maintained, testable baseline with explicit definitions for all five statuses, area-level roll-ups, a sub-capability gap register, exact regression records and evidence classes.

**In scope**

- Add a machine-readable capability baseline at sub-capability level, including explicit status definitions and area-level roll-up rules.
- Keep MISSING findings distinct from UNVERIFIED evidence gaps.
- Register known failing tests and their owners, separately from aggregate CI workflow failures.
- Record the evidence class and inspected snapshot for every claim.
- Add a documentation validation script for referenced repository paths and allowed status values.

**Out of scope**

- Runtime code, schema, policy, providers, deployments.
- Fixing the failing tests. Fixes belong to the owning work package.

**Likely areas**

- `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_READINESS.md`
- `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_TARGET_ARCHITECTURE.md`
- `docs/architecture/UNIVERSAL_DIGITAL_ORGANISM_ROADMAP.md`
- `docs/architecture/udo_readiness_baseline.json` — machine-readable area, sub-capability, evidence and regression register.
- `scripts/validate_udo_readiness_baseline.py` — standard-library validator for statuses, roll-ups, evidence paths and exact test identifiers.
- `tests/architecture/test_udo_readiness_baseline.py` — validator regression tests.
- `.github/workflows/architect-remediation.yml` — runs the validator and its focused tests on pull requests.

**Dependencies:** None.

**Risks and constraints**

- Do not turn the baseline into a dashboard claim.
- Do not mark a claim verified from code presence.
- Do not change the governing `CANONICAL_ARCHITECTURE.md` in this package.

**Acceptance tests**

- Every referenced repository path exists.
- Every sub-capability status is one of the five allowed values and follows the documented rubric.
- Every row has a path, a test or an explicit missing-evidence note.
- Area-level counts are derived from area ratings and are not confused with sub-capability counts.
- Local test failures and aggregate workflow failures are recorded as separate evidence.
- A checker fails on a broken path or an unknown status.

**Exit criteria**

- Baseline is committed and reviewed.
- Known failures are listed with exact test IDs.
- No unsupported “fully autonomous”, “self-evolving”, “universal” or “production ready” claim remains.

**Rollout and rollback**

- Documentation-only. Rollback is a revert of the documentation commit.

**Proof required**

- `python scripts/validate_udo_readiness_baseline.py` output.
- `python -m pytest -q tests/architecture/test_udo_readiness_baseline.py` transcript.
- CI evidence showing the validator runs before the broader remediation suites.
- Reviewer sign-off that no claim exceeds evidence.

---

### WP-02 — Specialist manifest and registry validation

**Objective:** Make specialist capability explicit, versioned, validated and distinct from workspace authorization.

**In scope**

- Define a versioned specialist manifest.
- Add schema, capability, resource, compatibility and side-effect validation.
- Add registry states: draft, validated, registered, deprecated, retired.
- Reject duplicate capability declarations and invalid external-action manifests.
- Keep the existing `AdapterRegistry` as the invocation surface.

**Out of scope**

- Granting any workspace access.
- Changing existing adapter behaviour.
- Adding new production specialists.
- Provider certification.

**Likely areas**

- `plugins/industries/base.py` for the sector manifest pattern.
- `services/director/orchestration/contracts.py` for adapter declarations.
- `services/director/orchestration/registry_factory.py` for registration.
- `services/v71_19_agent_registry_postgres_repository.py` for durable registry records.
- A new manifest validator module under `services/director/`.
- Tests under `tests/` or `tests/architecture/`.

**Dependencies:** WP-01.

**Risks and constraints**

- Do not let a manifest become an authorization grant.
- Do not break existing sector packs.
- Do not add a second registry.
- Do not allow a manifest to name a tool outside the Action Kernel contract.

**Acceptance tests**

- Valid manifest is accepted.
- Missing capability, duplicate capability, invalid resource bound, incompatible version and missing contract are rejected.
- A retired manifest cannot be selected.
- An external-action manifest without an Action Kernel contract is rejected.
- Existing adapter tests still pass.

**Exit criteria**

- Every native adapter has a validated manifest.
- Registry state transitions are tested.
- No workspace authorization is granted by registration.
- A compatibility policy is documented.

**Rollout and rollback**

- Register manifests in shadow mode first.
- Keep the old adapter declarations until parity is proven.
- Rollback by removing the manifest registration and keeping the existing adapter path.

**Proof required**

- Validator test output.
- Registry transition test output.
- A review note confirming registration is not authorization.

---

### WP-03 — One workspace authorization gate for spawn and execute

**Objective:** Ensure a registered specialist cannot be spawned or executed unless the workspace policy explicitly allows its engine and capability for that mission and task.

**In scope**

- One authorization function used by `spawn_agent`, `spawn_swarm`, `assign_task`, `execute_agent` and `execute_approved_task`.
- Bind authorization to workspace, mission, task, engine, capability, policy version and expiry.
- Enforce the persisted `allowed_specialists` policy on every path.
- Reject cross-workspace and retired-specialist use before any event is written.
- Audit allow and deny decisions.

**Out of scope**

- Changing approval policy content.
- Adding new specialists.
- Changing DecisionGate or Action Kernel semantics.
- Production rollout.

**Likely areas**

- `services/director/orchestration/runtime.py`.
- `services/director/workspace_admission_policy_store.py`.
- `services/director/scheduled_mission_admission.py`.
- `services/director/execution_authority.py`.
- `services/director/api.py` routes.
- Tests under `tests/` and `tests/reliability/`.

**Dependencies:** WP-02.

**Risks and constraints**

- This is a security boundary. Do not add a fallback that allows a registered specialist when policy is missing.
- Do not trust client-supplied engine or capability.
- Do not write an agent or task event before authorization.
- Preserve the existing operator and workload identity checks.

**Acceptance tests**

- Authorized workspace, mission, task, engine and capability succeeds.
- Missing policy denies.
- Engine not in policy denies.
- Capability not in policy denies.
- Cross-workspace denies.
- Retired specialist denies.
- Denial writes no agent, task or execution event.
- Existing advisory dependency tests still pass.
- A multi-worker test proves no duplicate claim.

**Exit criteria**

- Every spawn and execute path calls the gate.
- A grep-based test or import-level check proves there is no bypass.
- Deny reasons are stable and documented.
- The gate is covered by DB-backed tests in a disposable database.

**Rollout and rollback**

- Enable in shadow mode: evaluate and record would-deny, do not block, for one review cycle.
- Then enforce for new missions only.
- Rollback by disabling enforcement for new missions, never by deleting audit records.

**Proof required**

- Authorization matrix test output.
- No-bypass check output.
- DB-backed cross-tenant test output.
- Security review sign-off.

---

### WP-04 — Evidence contract and independent verification

**Objective:** Make mission evidence immutable, provenanced and independently verifiable, and stop operator attestation from being reported as independent verification.

**In scope**

- Evidence record with source, hash, provenance, trust class and limitations.
- Verification record with method, independence, checked evidence and result.
- Producer and verifier separation.
- Typed `PASS`, `FAIL`, `UNCERTAIN`, `INSUFFICIENT_EVIDENCE`.
- Fix the knowledge create and bulk-create path so the expected lightweight check runs.
- Make uncertain evidence unable to complete a task or become a learned success.

**Out of scope**

- New business KPI definitions.
- Replacing the existing evidence graph.
- Adding a new evidence database.
- Production data backfill.

**Likely areas**

- `services/intelligence_evidence_graph.py`.
- `core/evidence_provenance.py`.
- `services/outcome_verification.py`.
- `services/director/orchestration/runtime.py`.
- `services/director/api.py`.
- `api/routers/knowledge.py`.
- `services/autonomous_knowledge_evidence_reviewer.py`.
- Tests under `tests/` and `tests/reliability/`.

**Dependencies:** WP-03.

**Risks and constraints**

- Do not let the producer sign its own independent verification.
- Do not treat an execution receipt as a business outcome.
- Do not overwrite a failed verification.
- Do not break the existing operator-attested path; relabel it truthfully.

**Acceptance tests**

- Producer and verifier separation is enforced.
- Same-actor verification is `SAME_ACTOR`, not `INDEPENDENT`.
- Operator attestation is `OPERATOR_ATTESTED`.
- Missing evidence returns `INSUFFICIENT_EVIDENCE`.
- Uncertain receipt cannot complete a task.
- Knowledge create and bulk-create tests pass.
- Evidence hash and provenance are stable across replay.

**Exit criteria**

- Every mission task completion has a verification record.
- The API never reports an operator attestation as independent.
- The knowledge ingestion regression is fixed and tested.
- Evidence records are immutable.

**Rollout and rollback**

- Start with new missions only.
- Keep operator attestation available as a fallback, clearly labelled.
- Rollback by reverting the verification enforcement for new missions; existing evidence remains.

**Proof required**

- Verification matrix test output.
- Knowledge route test output.
- Replay and immutability test output.
- Review sign-off on independence semantics.

---

### WP-05 — Domain discovery and onboarding

**Objective:** Onboard a new domain from real context without core code changes, while keeping discovery advisory and policy activation reviewed.

**In scope**

- Domain profile with field-level provenance and operator confirmation.
- Capability-gap analysis against registered sector packs.
- Policy proposal and specialist allowlist proposal.
- Shadow mission certification in a bounded workspace.
- Explicit unsupported-capability reporting.

**Out of scope**

- Automatic policy activation.
- New production sector packs.
- Provider credentials.
- Cross-tenant discovery.

**Likely areas**

- `services/business_onboarding.py`.
- `services/business_discovery.py`.
- `plugins/industries/base.py`.
- `services/vnext_sector_platform_read_model.py`.
- `services/sector_action_contract_registry.py`.
- `services/director/workspace_admission_policy_store.py`.
- Tests under `tests/` and `tests/architecture/`.

**Dependencies:** WP-02.

**Risks and constraints**

- Discovery must not write policy or execute actions.
- A missing capability must be a gap, not a fabricated adapter.
- A sector pack must not gain execution authority.
- Do not use a single pilot domain as the design centre.

**Acceptance tests**

- Three source types produce a domain profile with provenance.
- Operator confirmation is required before admission.
- Unsupported capability is reported and blocks the relevant task.
- Shadow mission produces evidence and limitations.
- Policy proposal cannot activate itself.
- Synthetic new domain test passes without core changes.

**Exit criteria**

- A new domain can be onboarded end to end in a local integration test.
- The profile and policy proposal are reviewable data.
- No discovery path grants authority.
- At least one cross-domain scenario uses two confirmed domain profiles.

**Rollout and rollback**

- Run discovery in read-only mode.
- Require operator confirmation for the profile.
- Run one shadow mission before activation.
- Rollback by rejecting the profile or reverting to the prior policy version.

**Proof required**

- Onboarding test output.
- Provenance coverage report.
- Operator confirmation record.
- Shadow mission evidence.

---

### WP-06 — Planning, uncertainty and bounded replanning

**Objective:** Make plans explicit about forecast, uncertainty and assumptions, and allow bounded replanning from verified failure reasons without raising risk or budget.

**In scope**

- Plan contract with per-task forecast, assumptions and uncertainty.
- Deterministic tie-break and cap rationale.
- Replanning triggers from verified failure, timeout, uncertain receipt, insufficient evidence or budget exhaustion.
- Replan count and cost bounds.
- Decision-memory read path and influence record.
- Fix the two failing swarm planning tests.

**Out of scope**

- Autonomous goal generation.
- Causal inference claims.
- Unbounded retries.
- Changing admission or approval policy.

**Likely areas**

- `services/director/planning.py`.
- `services/director/cognition/forecast.py`.
- `services/director/cognition/planning.py`.
- `services/director/cognition/causality.py`.
- `services/director/orchestration/swarm_planning.py`.
- `services/director/orchestration/runtime.py`.
- `services/director/api.py`.
- `tests/test_director_swarm_planning.py`.
- `tests/test_director_mission_runtime.py`.

**Dependencies:** WP-03 and WP-04.

**Risks and constraints**

- A replan cannot increase scope, risk or budget without a new admission and approval.
- A forecast is not a fact.
- Attribution is not causation.
- The planner must be deterministic for the same inputs.

**Acceptance tests**

- Swarm planner tests pass, including cap rationale and deterministic tie-break.
- A plan exposes forecast and uncertainty per task.
- A verified failure triggers a bounded replan.
- A replan that raises risk or budget requires a new approval.
- Replan count and cost stop at the bound.
- Decision-memory influence is recorded.

**Exit criteria**

- All planner tests pass.
- Replanning is bounded and auditable.
- No causal claim is emitted without supporting evidence.
- A local integration test covers plan, failure, replan and completion.

**Rollout and rollback**

- Enable replanning for new missions only.
- Cap at one replan in the first rollout.
- Rollback by disabling replanning and leaving the mission in a held state.

**Proof required**

- Planner test output.
- Replan-bound test output.
- Decision-memory test output.
- Review note on uncertainty semantics.

---

### WP-07 — Unified resource and model-routing controller

**Objective:** Prevent budget overdraw and make provider routing accountable across missions, workers and workspaces.

**In scope**

- Resource lease tied to workspace, mission and task.
- One accounting path for tokens, provider calls, worker seconds and external action cost.
- Combined check of workspace quota, mission envelope and task lease.
- Deterministic routing record with provider, model, reason, latency, tokens and cost.
- Bounded fallback and stable exhaustion reason codes.
- Concurrency tests for quota exhaustion.

**Out of scope**

- New providers.
- Dynamic pricing models.
- Changing plan limits.
- Production quota changes.

**Likely areas**

- `core/metabolism.py`.
- `ai/gateway.py`.
- `services/ai_policy.py`.
- `services/director/orchestration/state_machine.py`.
- `services/director/orchestration/runtime.py`.
- `services/v71_6_agent_budgets.py`.
- Tests under `tests/` and `tests/reliability/`.

**Dependencies:** WP-03.

**Risks and constraints**

- Do not create a second budget store.
- Do not allow a lease to be reused.
- Do not let a fallback bypass the budget.
- Do not let concurrent missions overdraw a workspace.
- Preserve fail-closed behaviour when the budget store is unavailable.

**Acceptance tests**

- A mission cannot exceed its admitted token and call budget.
- Concurrent missions cannot overdraw the workspace quota.
- An expired lease cannot authorize execution.
- A fallback is recorded with reason and cost.
- Quota exhaustion returns a stable reason code.
- Routing decisions are queryable by mission.

**Exit criteria**

- One lease per task.
- One accounting path.
- Concurrency tests pass against a disposable database.
- Routing records are available to the command center.

**Rollout and rollback**

- Shadow-account first without blocking.
- Then enforce for new missions.
- Rollback by disabling enforcement and preserving accounting records.

**Proof required**

- Concurrency test output.
- Quota exhaustion test output.
- Routing record sample.
- Finance or operator review of quota semantics.

---

### WP-08 — Learning from verified outcomes

**Objective:** Make learning durable, evidence-backed and advisory, with a reviewed path from a learning signal to a policy proposal.

**In scope**

- Durable learning record with evidence references.
- Retrieval by planning.
- Influence record when a learning signal changes a recommendation or plan.
- Policy-proposal path with human review, approval, activation and rollback metadata.
- Restart and replay tests.
- Rule that unverified outcomes never become learned successes.

**Out of scope**

- Automatic policy mutation.
- Self-modifying code.
- Unbounded exploration.
- Production model training.

**Likely areas**

- `services/v72_8_business_outcome_closed_loop_learning.py`.
- `core/autonomous_loop.py`.
- `core/dreams.py` and `core/memory.py`.
- `services/director/cognition/causality.py`.
- `services/director/planning.py`.
- Tests under `tests/` and `tests/reliability/`.

**Dependencies:** WP-04 and WP-07.

**Risks and constraints**

- Learning must not grant authority.
- Correlation must not be reported as causation.
- A restart must not lose a verified learning record.
- A policy proposal must not activate itself.

**Acceptance tests**

- Verified outcome creates a durable learning record.
- Unverified outcome creates no learned success.
- Restart preserves the record.
- Planning retrieves the record and records its influence.
- Policy proposal requires review and approval.
- Rejected proposal changes nothing.

**Exit criteria**

- Learning is durable and evidence-backed.
- Influence is auditable.
- No learning path mutates policy directly.
- A local integration test covers outcome, learning, retrieval and proposal.

**Rollout and rollback**

- Start in advisory-only mode.
- Require human approval for any policy proposal.
- Rollback by disabling retrieval and keeping the learning records.

**Proof required**

- Restart and replay test output.
- Unverified-outcome test output.
- Policy-proposal review record.
- Review sign-off on advisory-only semantics.

---

### WP-09 — Command-center truth and operator surface

**Objective:** Make every operator-visible section truthful, sourced, fresh and non-executing, and prove it with tests that run in this repository.

**In scope**

- Truth contract for every section.
- Real source, freshness and evidence for each section.
- `UNAVAILABLE` and `UNKNOWN` for missing data.
- Read-only command-center API.
- UI that consumes the read model and cannot execute.
- Cross-process metrics export or durable aggregation.
- Fix or relocate tests that depend on missing sibling repositories.

**Out of scope**

- New action authority.
- Provider calls from the UI.
- A cosmetic dashboard with no source.
- Changing admission or approval policy.

**Likely areas**

- `services/v72_2_command_center_read_model.py`.
- `services/vnext_platform_control_plane_read_model.py`.
- `routes/command_center_routes.py`.
- `utils/metrics.py`.
- `core/slo_metrics.py`.
- `monitoring/prometheus` and `monitoring/grafana`.
- `tests/test_v72_2_command_center_read_model.py`.
- `tests/test_phase94_command_center_truth.py`.

**Dependencies:** WP-04, WP-07 and WP-08.

**Risks and constraints**

- The UI must not create authority.
- Missing data must not be filled with a plausible value.
- A stale source must be visibly stale.
- Metrics must not have unbounded cardinality.
- Tests must not depend on absent sibling repositories.

**Acceptance tests**

- Every section has state, source, freshness and evidence.
- Missing source returns `UNAVAILABLE` or `UNKNOWN`.
- Stale source is visible.
- UI cannot execute an action.
- Metrics survive restart or are exported.
- Command-center tests pass in this repository.

**Exit criteria**

- The operator surface is truthful and read-only.
- Every section has a named source.
- No fabricated value remains.
- Operator acceptance is recorded.

**Rollout and rollback**

- Ship the read model first.
- Ship the UI behind a read-only route.
- Rollback by hiding the UI; the API remains read-only.

**Proof required**

- Truth-contract test output.
- UI read-only test output.
- Metrics export evidence.
- Operator acceptance record.

---

### WP-10 — Cross-domain certification and staging proof

**Objective:** Certify the integrated organism on a cross-domain mission with staging evidence, rollback proof and operator acceptance.

**In scope**

- At least two confirmed domain profiles.
- At least three specialist capabilities, including one external action through the Action Kernel.
- Admission, decision, dispatch, evidence, independent verification, learning and command-center truth in one mission.
- Failure injection: timeout, uncertain receipt, insufficient evidence, budget exhaustion, worker crash.
- Rollback or explicit unrecoverable state.
- Staging runtime evidence and operator sign-off.

**Out of scope**

- Production deployment.
- Broad rewrite.
- New domains beyond the certification set.
- Unbounded autonomy.

**Likely areas**

- `tests/reliability/` for the integrated harness.
- `services/director/orchestration/` for runtime behaviour.
- `services/action_kernel.py` for external action.
- `services/v72_2_command_center_read_model.py` for truth.
- Staging configuration and runbooks, without changing production.

**Dependencies:** WP-05, WP-06, WP-07, WP-08 and WP-09.

**Risks and constraints**

- Do not certify with synthetic-only tests.
- Do not treat a local pass as staging proof.
- Do not deploy to production.
- Do not hide an uncertain outcome to make the certification pass.
- Do not claim UDO from a single pilot.

**Acceptance tests**

- Cross-domain mission completes with verified evidence.
- A timeout becomes uncertain and reconciles.
- Insufficient evidence holds the task.
- Budget exhaustion fails closed.
- Worker crash is detected and reconciled.
- Rollback or unrecoverable state is recorded.
- Command center shows the same truth as the mission record.
- Staging evidence matches the local test.

**Exit criteria**

- Staging runbook executed.
- Evidence bundle retained.
- Operator acceptance signed.
- Known limitations documented.
- No critical security finding open.

**Rollout and rollback**

- Run in a staging workspace.
- Use a canary mission.
- Roll back by reverting the policy version and disabling the new specialist grants.
- Do not promote to production in this package.

**Proof required**

- Staging evidence bundle.
- Failure-injection results.
- Rollback result.
- Operator acceptance.
- Security review.

## 4. Cross-package rules

1. **One package, one pull request.** Do not combine unrelated packages.
2. **No authority from registration.** Every package must preserve the distinction between registered and workspace-authorized.
3. **No success from uncertainty.** A timeout, missing receipt or insufficient evidence is not success.
4. **No policy change without review.** A learning signal can propose; it cannot activate.
5. **No UI authority.** The command center reads; governed APIs execute.
6. **No production change in this roadmap.** Production rollout requires a separate reviewed release decision.
7. **No synthetic-only completion.** A package that changes runtime behaviour needs DB-backed or staging proof.
8. **No broad rewrite.** Extend the existing KDO planes.

## 5. Definition of done for the roadmap

The roadmap is complete only when:

- All ten work packages have met their exit criteria.
- The readiness matrix has at least one area at VERIFIED IMPLEMENTED, with runtime evidence.
- No area remains PARTIAL without a named blocker and owner.
- A cross-domain staging mission has passed.
- Independent verification is real, not operator-attested.
- Workspace authorization is enforced on every spawn and execute path.
- Resource quotas cannot be overdrawn under concurrency.
- Learning survives restart and remains advisory.
- The command center is truthful and read-only.
- Operator acceptance is recorded.

Until then, the correct status is the one in `UNIVERSAL_DIGITAL_ORGANISM_READINESS.md`: partial, governed, and not yet universal.
