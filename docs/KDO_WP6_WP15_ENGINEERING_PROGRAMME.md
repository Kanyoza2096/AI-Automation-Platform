# KDO WP6–WP15 Engineering Programme

Status: local engineering programme. Not a production, deployment or live-provider
certification. Independent ChatGPT review remains pending for every WP.

This document is the durable programme plan. The machine-readable companion is
`docs/kdo_programme_manifest.json`; the read-only resume helper is
`scripts/kdo_programme_status.py`.

## Operating boundaries

- The user is Founder/Owner and final authority.
- ChatGPT is Chief Principal Software Engineer, Chief Architect and independent
  reviewer.
- This agent is the implementation agent. Intelligence and recommendations are
  advisory.
- Execution requires canonical mission admission, independent DecisionGate
  authorization and Action Kernel enforcement.
- No autonomous execution activation.
- No worker activation or deactivation, production data operation, live
  migration, Render/Supabase change, secret/config/flag change, deployment,
  merge, PR or push without separate explicit authorization.
- Local branches and local commits in this sandbox are allowed.
- Tests use deterministic local fakes, disposable SQLite files and in-process
  stores. No provider side effect is used as a test shortcut.
- WP1–WP5 are historical baselines and must not be modified.

## Current state

| WP | State | Evidence |
|---|---|---|
| WP1 Authorization | Historical baseline | WP4 regression suite |
| WP2 Durable Action Outbox | Historical baseline | WP4 regression suite |
| WP3 Unified mission execution authority | Historical baseline | WP4 regression suite |
| WP4 Regression/reconciliation | Pushed baseline at `8063577` | `docs/WP4_REGRESSION_RECONCILIATION.md` |
| WP5 Local end-to-end mission proof | Local baseline at `bcd89f6` | `docs/WP5_END_TO_END_MISSION_PROOF.md` |
| WP6 Truthful readiness/observability | Local implementation and acceptance evidence at `29701b4`; independent review pending | `docs/WP6_TRUTHFUL_OPERATIONAL_READINESS.md`, `docs/WP6_ACCEPTANCE_REPORT.md` |
| WP7 Governed end-to-end integration | Local implementation and acceptance evidence at `cf3a0e1`; independent review pending | `docs/WP7_END_TO_END_INTEGRATION.md` |
| WP8 Operational resilience | Local implementation and acceptance evidence at `ae2d4b1`; independent review pending | `docs/WP8_OPERATIONAL_RESILIENCE.md` |
| WP9 Adaptive intelligence | Local implementation and acceptance evidence at `77099ce`; independent review pending | `docs/WP9_ADAPTIVE_INTELLIGENCE.md` |
| WP10 Mission Control | Local implementation and acceptance evidence at `6e846db`; independent review pending | `docs/WP10_MISSION_CONTROL.md` |
| WP11 OODA learning | Local implementation and acceptance evidence at `aa44be6`; independent review pending | `docs/WP11_OODA_LEARNING.md` |
| WP12 Controlled autonomy | Local implementation and acceptance evidence at `d3afa5e`; independent review pending | `docs/WP12_CONTROLLED_AUTONOMY.md` |
| WP13 Organisational intelligence | Local implementation and acceptance evidence at `f05e641`; independent review pending | `docs/WP13_ORGANISATIONAL_INTELLIGENCE.md` |
| WP14 Multi-organisation platform | Local implementation and acceptance evidence at `9699512`; independent review pending | `docs/WP14_MULTI_ORGANISATION_PLATFORM.md` |
| WP15 Ecosystem expansion | Local implementation and acceptance evidence at `2c8264f`; independent review pending | `docs/WP15_ECOSYSTEM_EXPANSION.md` |

WP4 is pushed. WP5–WP15 are local only and must not be assumed to exist on the
remote.

## Dependency graph

```text
WP6
  |
  v
WP7 End-to-end integration
  |\
  | +--> WP9 Adaptive intelligence
  | +--> WP11 OODA learning
  | +--> WP12 Controlled autonomy
  |
  +--> WP8 Operational resilience
          |
          +--> WP10 Mission control (also needs WP9)
          +--> WP13 Organisational intelligence (also needs WP11)
          +--> WP14 Multi-organisation platform (also needs WP13)
                  |
                  +--> WP15 Ecosystem expansion (also needs WP12)
```

Dependent WPs do not start until their prerequisites have local implementation,
focused tests, regression evidence and a committed checkpoint.

## Programme gates

Every WP must satisfy these gates in order:

1. **G0 — Isolation:** clean tree, correct branch, verified base SHA, ancestry.
2. **G1 — Bounded implementation:** smallest reusable change; no speculative
   redesign; preserve working components.
3. **G2 — Focused proof:** deterministic local tests for the WP acceptance
   criteria, including denial and replay cases.
4. **G3 — Regression:** the unchanged WP4 and WP5 scripts plus relevant
   Director/reliability suites.
5. **G4 — Broad parity:** broad-suite failure set compared with the prior
   baseline; inherited and new failures classified separately.
6. **G5 — Security/architecture self-review:** authority, tenancy, replay,
   evidence provenance and side-effect boundaries reviewed.
7. **G6 — Evidence report:** exact commands, counts, branch/HEAD, residual
   defects and explicit unverified items.
8. **G7 — Checkpoint:** local commit only. Independent review remains pending.

## WP7 — End-to-end integration

### Objective

Prove the governed request-to-outcome path across the existing components:

```text
organisational request / AI Brain interpretation
  -> decision and recommendation
  -> intelligence policy governance
  -> admitted ActionIntent
  -> canonical authorization pipeline
  -> Director mission admission and orchestration
  -> bounded swarm runtime / specialist contribution
  -> engineering-worker task handoff evidence
  -> Action Kernel durable outbox admission
  -> bounded outbox execution (no worker process started)
  -> receipt linking mission/task/intent/workspace/decision
  -> verified OODA outcome
```

### Bounded sub-WPs

| Sub-WP | Scope | Acceptance |
|---|---|---|
| WP7.1 | AI Brain → policy → admitted ActionIntent | Recommendation only crosses when governance disposition is `APPROVED`; denied/held recommendations create no executable intent. |
| WP7.2 | Director admission + swarm runtime + worker handoff | Mission admission is required; swarm runtime executes only persisted agents; engineering-worker handoff is coordination-only and grants no execution authority. |
| WP7.3 | Canonical handoff → Action Kernel outbox → bounded execution | One side effect occurs exactly once; replay returns the terminal receipt without a second side effect; receipt links mission, task, intent, workspace and decision. |
| WP7.4 | OODA and integration regression | Only verified terminal evidence reaches OODA; unverified/partial claims do not; WP4/WP5 remain green. |

### Out of scope for WP7

- Activating the Engineering Worker, Action Outbox worker or any service worker.
- Real Postgres/Supabase, Docker builds, provider HTTP or production data.
- WP6 observability expansion, WP8 retry/recovery implementation, WP9 adaptive
  policy, WP10 UI, WP11 learning, WP12 autonomy policy, WP13 organisational
  memory, WP14 tenant platform or WP15 ecosystem contracts.
- Fixing the deferred WP6 defects. They stay in the consolidated register.

## WP8 — Operational resilience

### Objective

Add bounded retries, timeouts, cancellation, recovery, partial-failure handling,
restart persistence, duplicate prevention and reconciliation around the WP7
path.

### Acceptance themes

- Every retry has a bound, a reason and terminal evidence.
- Cancellation cannot be reported as success.
- Restart rehydrates durable state without repeating a side effect.
- Uncertain outcomes become `reconciliation_required`, never success.
- Duplicate delivery is fenced by idempotency and durable lease evidence.

## WP9 — Adaptive intelligence

### Objective

Assess complexity, decompose work, select specialists, spawn conditionally,
enforce budgets and stop conditions, and adapt only from evidence.

### Acceptance themes

- Complexity and specialist selection are deterministic under a fixed local
  gateway fake.
- No specialist is selected outside the registered catalogue.
- Budget and concurrency limits are enforced before spawn.
- Stop conditions are explicit and produce bounded partial outcomes.
- Adaptation cites the evidence that justified the change.

## WP10 — Mission Control

### Objective

Provide conversational request entry, Director interpretation, mission/task
progress, specialist activity, evidence, disagreements, approvals and outcomes
without a manual form-heavy workflow.

### Acceptance themes

- A conversational request becomes an advisory plan before execution.
- Progress is projected from durable mission events, not optimistic UI state.
- Approvals and disagreements are attributable and evidence-linked.
- No UI action bypasses admission, DecisionGate or Action Kernel.

## WP11 — OODA learning

### Objective

Learn only from verified outcomes with provenance; prevent unverified claims
from updating organisational knowledge.

### Acceptance themes

- Verified success/failure/partial outcomes update learning; unverified and
  uncertain outcomes do not.
- Every learned item carries mission, task, intent, decision and evidence
  provenance.
- Replay does not double-count the same outcome.

## WP12 — Controlled autonomy

### Objective

Enable policy-bounded autonomy with independent DecisionGate authorization,
Action Kernel execution, risk tiers, approval, audit, expiry and revocation.

### Acceptance themes

- Autonomy level is a policy input, never an execution grant.
- High/critical risk requires independent approval.
- Expired/revoked decisions fail closed before the handler.
- Audit evidence is durable and attributable.

## WP13 — Organisational intelligence

### Objective

Persist workspace-scoped context, goals, knowledge, operational state and
memory provenance with measurable outcomes.

### Acceptance themes

- Context is workspace-scoped and provenance-linked.
- Memory writes require verified evidence.
- Goals and outcomes are measurable and replay-safe.
- Cross-workspace reads are denied.

## WP14 — Multi-organisation platform

### Objective

Enforce strict tenant isolation, explicit cross-organisation authorization,
per-tenant budgets/policies/observability and isolation tests.

### Acceptance themes

- Every store, decision, receipt and worker handoff is tenant-fenced.
- Cross-tenant access requires explicit authorization and is audited.
- Per-tenant budgets and policies are enforced independently.
- Isolation tests cover read, write, replay and evidence paths.

## WP15 — Ecosystem expansion

### Objective

Provide safe developer/platform extension points, agent/engine/tool
integrations, capability contracts, versioning, governance and compatibility.

### Acceptance themes

- Extensions declare capabilities and authority explicitly.
- Versioned contracts reject incompatible or unsigned extensions.
- Extension execution remains behind the Action Kernel boundary.
- Compatibility tests cover old and new contract versions.

## Consolidated non-blocking defect register

These are tracked for coordinated hardening and must not derail the current WP:

1. DecisionGate cache-first revocation freshness.
2. Post-side-effect revocation/replay tradeoff.
3. Gmail raw provider HTTP boundary.
4. Approval metadata documentation mismatch.
5. Reliability hardening where evidence exists but no bounded probe adapter has
   been built.
6. `HealthMonitorService._snapshot_age_seconds()` uses
   `asyncio.get_event_loop().time()` and can raise outside a running loop.

## Resume model

This repository can resume implementation through a human or agent following the
manifest and the commands below. It does **not** contain a durable background
scheduler or autonomous orchestrator. A separately deployed scheduler would be
required for unattended continuation.

```bash
# Inspect programme state.
python scripts/kdo_programme_status.py

# WP6 focused proof.
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp6_readiness.sh

# WP4 and WP5 baselines.
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp4_regression.sh
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp5_mission_proof.sh

# WP7 focused proof (once implemented).
ALLOWED_ORIGINS='*' PYTHONDONTWRITEBYTECODE=1 ./scripts/run_wp7_integration.sh
```

## Next eligible work

WP6–WP15 have local implementation checkpoints and local fake-backed proofs only.
They are not production integration, deployed, or live-verified. The independent
architect remediation branch is `fix/architect-remediation-20261207` (draft PR
#603, base `staging`, not merged). Blocked follow-ons are listed in
`docs/ARCHITECT_REMEDIATION_REPORT.md`; no work package is claimed complete.
