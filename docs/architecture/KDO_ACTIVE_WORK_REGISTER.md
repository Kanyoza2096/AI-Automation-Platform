# KDO Active Work Register

> Shared coordination ledger for all human and AI agents. Keep one implementation owner per task. Update this file when claiming, changing status, handing off or completing work.

**Repository:** Kanyoza2096/AI-Automation-Platform  
**Branch baseline:** `staging` (verify current default/target branch before each task)  
**Rule:** An empty register does not prove there are no open PRs or unrecorded changes. Reconcile GitHub before claiming work.

## 1. Status definitions

- **NOT STARTED:** registered but not begun.
- **IN PROGRESS:** one named owner is actively implementing.
- **BLOCKED:** cannot proceed; blocker and evidence are recorded.
- **READY FOR REVIEW:** implementation and tests are complete; review is pending.
- **MERGED:** PR merged; deployment not implied.
- **DEPLOYED:** target service reports the intended commit deployed; runtime verification not implied.
- **VERIFIED:** required runtime behavior and acceptance criteria have been checked.
- **CLOSED:** no further work required; reason recorded.

## 2. Active task table

| Task ID | Priority / Phase | Task | Owner / Agent | Branch / PR | Status | Updated |
|---|---|---|---|---|---|---|
| KDO-P0-001 | P0 / Phase 0 | Audit and establish verified state of consultation dispatch, uncertain-outcome reconciliation and persisted results | Agent A (also coordinating Director) | Issue #444; PR #445 (separate event-contract fix) | IN PROGRESS | 2026-11-28 |
| KDO-P1-001 | P1 / Phase 1 | Assess and establish durable Swarm Runtime and task lifecycle | Agent B (designated; acceptance pending) | To be assigned | NOT STARTED | 2026-11-28 |
| KDO-P4-001 | P4 / Phase 4 | Assess failure recovery and evidence-aware degradation | Agent C (designated; acceptance pending) | To be assigned | NOT STARTED | 2026-11-28 |
| KDO-P3-001 | P3 / Phase 3 | Assess structured engine/agent collaboration and evidence exchange | Agent D (designated; acceptance pending) | To be assigned | NOT STARTED | 2026-11-28 |
| KDO-P6-001 | P6 / Phase 6 | Assess governance, permissions and mission admission | Agent E (designated; acceptance pending) | To be assigned | NOT STARTED | 2026-11-28 |

## 2A. Permanent architecture and coordination

**Final destination:** KDO is a Universal Digital Organism: universal, intelligent, adaptive and governed, capable of understanding, managing, coordinating and continuously improving almost any organisation or complex operation. This destination is fixed by the project owner. Agents may improve implementation but may not independently redefine it. Material architectural changes require explicit owner approval and reviewed updates to the governing documents.

**Agent A / Director:** owns Phase 0 and coordinates Agents B–E; tracks submitted progress, dependencies, overlap, evidence and documentation. Agent A is not a claim of continuous background monitoring. Reports and repository/runtime evidence are required.

**Designated ownership (acceptance and progress must be confirmed):**
- Agent A — Phase 0: AI Brain and consultation reliability; coordinating Director.
- Agent B — Phase 1: Swarm Runtime and task lifecycle.
- Agent C — Phase 4: failure recovery and evidence-aware degradation.
- Agent D — Phase 3: engine and agent collaboration.
- Agent E — Phase 6: governance and mission admission.

Every agent must read the permanent constitution and four coordination documents before implementation. Designated tasks remain NOT STARTED until the respective agent confirms ownership and begins work. Each task has one implementation owner; dependencies and integration are coordinated by Agent A.

## 3. Task detail and checklist

### KDO-P0-001 — Phase 0 baseline audit
**Objective:** establish the current verified implementation/runtime state before selecting the next code change.

**Scope:** read-only audit of active branch, consultation dispatch lifecycle, transaction reconciliation, persisted outputs, AI Brain/OODA/Content Engine consultation states, relevant tests, open PRs and deployment commit.

**Exclusions:** no production data mutation, no transaction retry, no secret/auth/security change, no publishing action.

**Acceptance checklist:**
- [ ] Confirm active repository branch and latest commit SHA.
- [ ] Inspect relevant source paths and map the dispatch lifecycle.
- [ ] Inspect current open PRs/issues and check for overlapping work.
- [ ] Trace uncertain dispatch behavior and identify reconciliation source of truth.
- [ ] Verify whether consultation outputs are durably persisted.
- [ ] Verify consultation status semantics and zero-record vs error distinction.
- [ ] Inspect focused tests and identify missing regression coverage.
- [ ] Compare repository commit with deployed service commit, if accessible.
- [ ] Record verified facts, assumptions, unknowns and blockers in engineering state.
- [ ] Recommend one bounded next implementation task with acceptance criteria.

**Current evidence checkpoint (2026-11-28):** issue #444 records aggregate persisted collaboration evidence and structured-output route diagnostics from prior inspection; correlation attribution is incomplete. Source policy and PR #445 contract fix are under review. Dispatch idempotency/reconciliation and restart recovery remain unestablished. Phase 0 is NOT PASSED. PR #445 is draft, unmerged, and its tests were not executed by the author.\n\n**Completion report:** pending. No implementation or runtime verification is claimed by this checkpoint.

## 4. New task template

Copy this section for each new task:

### [TASK-ID] — [Short title]
- **Priority / roadmap phase:**
- **Owner / agent:**
- **Created / last updated:**
- **Status:**
- **Branch / PR:**
- **Objective:**
- **Scope:**
- **Explicit exclusions:**
- **Dependencies:**
- **Acceptance criteria:**

**Work checklist**
- [ ] Read shared roadmap, state, protocol and register.
- [ ] Verify branch, current source and open PRs.
- [ ] Confirm no overlapping owner or conflicting change.
- [ ] Record baseline and evidence.
- [ ] Implement the agreed bounded scope.
- [ ] Run focused tests.
- [ ] Run relevant regression tests.
- [ ] Review diff and governance/security implications.
- [ ] Obtain review and merge through agreed workflow.
- [ ] Verify deployment separately from merge.
- [ ] Verify runtime behavior separately from deployment.
- [ ] Update engineering state and roadmap gate with evidence.
- [ ] Release ownership and record handoff.

**Completion evidence**
- Commit SHA:
- PR URL:
- Test commands/results:
- Deployment reference:
- Runtime verification:
- Remaining risks / follow-up:
- Handoff owner / next task:

## 5. Ownership rules

1. One implementation owner per task.
2. A reviewer may be a different agent; reviewer does not silently become implementation owner.
3. Do not claim a task until current PRs, branches and recent commits have been checked.
4. Do not edit the same subsystem or migration concurrently without explicit coordination.
5. When blocked, record the precise blocker and stop duplicate retries.
6. On handoff, record partial changes, branch/commit, test state and remaining checklist.
7. Close only with evidence; retain links to PRs and commits.
8. Keep this register and `KDO_ENGINEERING_STATE.md` synchronized.
