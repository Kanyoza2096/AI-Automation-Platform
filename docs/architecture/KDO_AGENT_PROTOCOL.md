# KDO Multi-Agent Engineering Protocol

## 0. Mandatory adherence to KDO's permanent final architecture

KDO's fixed final destination is the **Universal Digital Organism**: a universal, intelligent, adaptive and governed Digital Organism capable of understanding, managing, coordinating and continuously improving almost any type of organisation or complex operation.

Every agent must treat `README.md`, `docs/architecture/KDO_CANONICAL_ARCHITECTURE.md` and `docs/architecture/KDO_SWARM_MISSION_ROADMAP.md` as the governing architectural direction. The destination is not open for independent redesign by agents.

- Do not redefine KDO as only a chatbot, agent marketplace, social-publishing tool or business-only automation product.
- Build a sector- and organisation-neutral core with bounded organisation profiles and specialised domain/sector capabilities.
- Preserve persistent organisational context, intelligence, Director coordination, adaptive swarm runtime, native engines, governed execution, evidence, telemetry, OODA adaptation and measurable outcomes.
- Treat businesses and organisations as the initial commercial entry point; preserve the universal long-term scope and future developer/organisation ecosystem.
- Technical proposals may improve how the architecture is implemented, but must preserve its identity, invariants and final destination.
- A material change to the final architecture requires explicit project-owner approval and a reviewed update to the governing documents. No agent may unilaterally change it.
- If an assigned task conflicts with this constitution, stop and report the conflict to the coordinating Director; do not silently reinterpret the architecture.

**Coordination model:** Agent A is the Phase 0 engineering owner and coordinating Director/supervisor for Agents B–E. Agent A tracks submitted progress and evidence, coordinates dependencies and overlap, and synchronizes shared documentation. Each specialist remains responsible for reporting its own work. Coordination is not a claim of continuous autonomous monitoring; progress must be supported by agent reports, repository evidence, tests and runtime verification.

**Designated specialist responsibilities:** Agent A — Phase 0 intelligence/consultation reliability and overall coordination; Agent B — Phase 1 Swarm Runtime/task lifecycle; Agent C — Phase 4 failure recovery/evidence-aware degradation; Agent D — Phase 3 engine/agent collaboration; Agent E — Phase 6 governance/mission admission. Designation does not imply an agent has accepted, started or completed a task; status must be recorded truthfully in the active work register.

**Applies to:** every AI agent, coding agent, engineer and engineering conversation contributing to KDO.

## 1. Mandatory onboarding

Before proposing implementation or changing files, read these documents on the active project branch:

1. `docs/architecture/KDO_SWARM_MISSION_ROADMAP.md`
2. `docs/architecture/KDO_ENGINEERING_STATE.md`
3. `docs/architecture/KDO_AGENT_PROTOCOL.md`
4. `docs/architecture/KDO_ACTIVE_WORK_REGISTER.md`

Then inspect the actual code, current branch/head, open PRs, migrations and tests relevant to the task. These documents are coordination aids, not substitutes for source-code verification.

## 2. Source-of-truth hierarchy

When information conflicts, use this order and report the conflict:

1. Current production/runtime evidence for what is deployed and operating.
2. Current repository source, migrations and tests for what is implemented.
3. Reviewed/merged commits and PR records for delivery history.
4. Engineering state and active work register for coordination.
5. Roadmap for intended architecture and acceptance criteria.
6. Chat history, agent summaries and assumptions as supplementary context only.

Never treat a roadmap checkbox, draft PR, passing build or agent statement as proof of deployed functionality.

## 3. Task ownership and coordination

- Claim one bounded task in the active work register before implementation.
- Each task has one implementation owner. Other agents may review or investigate but must coordinate before editing the same subsystem.
- Include scope, exclusions, branch, files/subsystems, dependencies, acceptance criteria and status.
- Do not create duplicate PRs for an already active task.
- Check recent commits and open PRs before starting.
- If work overlaps, stop and coordinate ownership rather than race.
- Release ownership on completion or handoff, including partial work and blockers.
- Use separate branches/PRs for independent work. Avoid concurrent changes to the same files or migrations.

## 4. Engineering and governance rules

- Evolve existing KDO; do not rewrite functioning infrastructure without an explicit decision.
- Intelligence is not authority. Recommendations are not approvals.
- Director coordinates; native engines retain their specialised execution capabilities.
- Preserve Action Kernel, permissions, approval gates, audit, idempotency, tenant/workspace isolation and execution boundaries.
- Never bypass governance through a direct tool, agent, engine, background worker or API path.
- Treat uncertain dispatch as an unresolved transaction: reconcile before retry.
- Treat partial agent failure as a first-class mission outcome; retain valid successes and disclose missing evidence.
- Distinguish verified evidence, inference, unknown, contradicted and unavailable.
- Bound retries, agent count, depth, concurrency, time and cost.
- Do not perform destructive or irreversible changes, production database mutations/schema changes, secret/auth/security changes, publishing schedule changes, or sensitive external actions without explicit authorization.
- Do not publish test content to real social accounts.
- Both existing publishing brands are to remain ACTIVE; do not pause or alter their statuses without explicit owner authorization.
- Never expose credentials, tokens, private user data or secrets in commits, logs, PRs or reports.

## 5. Required implementation workflow

1. **Orient:** read the four documents and inspect branch, source, tests, PRs and runtime dependencies.
2. **Claim:** register a unique task and owner before code changes.
3. **Baseline:** describe current behavior and reproduce the issue where safe.
4. **Plan:** define smallest viable change, dependencies, risks and acceptance tests.
5. **Implement:** keep scope narrow; avoid unrelated refactors.
6. **Test:** run focused tests and relevant regression suites; report exact commands/results.
7. **Review:** inspect the full diff, migration effects, authorization, idempotency, tenant boundaries and failure paths.
8. **Deliver:** create/update PR with evidence; do not claim merge/deploy until verified.
9. **Verify:** inspect actual deployment and runtime behavior when authorized and available.
10. **Synchronize:** update engineering state, task register and roadmap checklists; release ownership.

## 6. Required task completion report

Every agent must report:

- **Task ID and title**
- **Roadmap phase / priority**
- **Objective and scope**
- **Files/subsystems changed**
- **Implementation summary**
- **Tests:** exact command/workflow and pass/fail/blocked result
- **Evidence:** commit SHA, PR URL, logs, runtime/deployment reference
- **Risks and remaining work**
- **Checklist:** items completed and items still open
- **Handoff:** next owner/action and task-register update

Use precise statuses: NOT STARTED, IN PROGRESS, BLOCKED, READY FOR REVIEW, MERGED, DEPLOYED, VERIFIED. MERGED does not mean DEPLOYED; DEPLOYED does not mean VERIFIED.

## 7. Stop and escalate conditions

Stop implementation and report the blocker if:
- Required permissions or approval are missing.
- Production state is uncertain or a mutation could be destructive.
- The same transaction's outcome is uncertain.
- Another agent owns overlapping implementation.
- A required dependency or acceptance gate has failed.
- Tests cannot run and the risk cannot be assessed.
- The task would weaken governance, isolation, auditability or safety.

Do not repeatedly retry the same failing operation without new evidence or a changed hypothesis.

## 8. Checklists and truthfulness

- Checkboxes represent evidence-backed work, not intention.
- Keep incomplete items unchecked.
- A task is complete only when its acceptance criteria and tests are satisfied.
- A phase is complete only when its roadmap gate is reviewed and passed.
- Record unknowns explicitly. Never fill gaps with invented details.
- Update shared documents in the same PR as the relevant implementation when practical; otherwise submit a coordinated documentation update immediately after merge.

## 9. Agent start prompt

Use this prompt when onboarding a new agent:

> You are joining the existing Kanyoza Digital Organism (KDO) engineering project. Do not redesign it. First read the four documents under `docs/architecture/` listed in the Multi-Agent Engineering Protocol. Inspect the active branch, open PRs, source and tests. Report the current verified state and any conflicts. Check the active work register and claim one unowned, dependency-ready task before implementation. Follow the roadmap gates, preserve governance and tenant boundaries, and update the shared checklist/state with evidence. Do not claim tests, merges or deployments that you have not verified.
