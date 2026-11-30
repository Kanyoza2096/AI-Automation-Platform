# Kanyoza Digital Organism (KDO)

Multi-tenant governed autonomous execution platform with a canonical Action Kernel, durable execution, receipt propagation, verification/reconciliation, observability, Mission Control, and pluggable sector packs. Social publishing is one sector/application specialization, not the definition of the core platform.

**Stack:** Python 3.12 · FastAPI · Gunicorn/Uvicorn · Supabase · Gemini · Playwright (cards) · Socket.IO

> Historical docs (`KANYOZA_MASTER_CONTEXT.md`, old version stamps) may describe Flask or other stacks. **This README matches the current code.**

---

## What works as designed

| Area | Path |
|------|------|
| Content pipeline | `ContentGenerationPipeline.execute_async` — plan → research → LLM → validate → render → publish → analytics |
| Scheduling | `BrandScheduler` / `BrandSchedulerManager` + durable `AutomationJob` |
| Social plugins | Facebook (primary); Twitter/LinkedIn when tokens set |
| Engines | Director capabilities, Condition executor, Meta recovery handlers |
| Council | `council/` package — deliberation on publish and sensitive actions |
| Industry MIS | Church, Hospital, School, CRM, PDF merger under `plugins/industries/` |

---

## Enterprise provider adapters

GitHub and Render adapters are pre-added behind the Connector Fabric. They provide repository/issue/PR/workflow operations and Render service/deployment operations, with read-only defaults, explicit mutation/high-risk gates, Action Kernel registration helpers, canonical receipt handling, and reconciliation-oriented status checks. See `docs/architecture/GITHUB_RENDER_ADAPTERS.md`. They are implemented and locally tested; live credentials and production staging certification are not implied.

## KDO final architecture — Universal Digital Organism

## Permanent strategic constitution — final destination

**KDO's final architecture is fixed as a Universal Digital Organism.** Kanyoza Digital Organism is a universal, intelligent, adaptive and governed Digital Organism capable of understanding, managing, coordinating and continuously improving almost any type of organisation or complex operation.

This is the permanent architectural destination for KDO. It is not a temporary product experiment or a roadmap option. Every human contributor, AI agent, subsystem and future implementation must align with it.

- **Initial commercial entry point:** businesses and organisations.
- **Long-term scope:** adapt to almost any organisational environment and complex operation.
- **Future ecosystem:** allow developers and organisations to build and operate their own governed digital organisms on KDO architecture.
- **Core differentiator:** persistent organisational intelligence, specialised coordinated agents and native engines, governed operational execution, continuous awareness, evidence-based adaptation and measurable outcomes—not merely multi-agent chat.

The universal core must remain sector- and organisation-neutral. Each organisation supplies its own identity, goals, knowledge, memory, policies, agents, workflows, resources and performance measures through bounded configuration and specialised domain/sector capabilities. The organism metaphor does not authorize uncontrolled autonomy or duplicate execution authorities.

**Architecture change control:** no agent may redefine, replace, narrow or independently fork this final destination. Agents may propose technical improvements that preserve it. A material change to the final architecture requires explicit approval from the project owner and a reviewed update to this constitution and all dependent documents. Ordinary implementation details, phase sequencing and acceptance checklists may evolve without changing the destination.

KDO's canonical architecture is specified in `docs/architecture/KDO_CANONICAL_ARCHITECTURE.md`; the implementation roadmap and acceptance gates are in `docs/architecture/KDO_SWARM_MISSION_ROADMAP.md`. The KDO Core remains sector-neutral; the Connector Fabric provides governed external connectivity; organisation profiles and sector packs provide bounded specialisation; and Observability + Mission Control provide cross-cutting operational awareness.

The core correctness property for consequential external execution is the **Receipt Propagation Invariant**. See `docs/architecture/RECEIPT_PROPAGATION_INVARIANT.md`.

**Every agent must follow:** `docs/architecture/KDO_AGENT_PROTOCOL.md`, maintain ownership in `docs/architecture/KDO_ACTIVE_WORK_REGISTER.md`, and keep `docs/architecture/KDO_ENGINEERING_STATE.md` synchronized.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# Card rendering (optional):
playwright install chromium

export ENVIRONMENT=development
export GEMINI_KEY=your-key
export MASTER_API_TOKEN=your-secret
# Optional: SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_SERVICE_ROLE_KEY
# Optional: ENCRYPTION_KEY (Fernet), FACEBOOK_* tokens

uvicorn main:app --host 0.0.0.0 --port 10000
```

Before pushing, install the local CI gate (critical lint + unit tests, same as CircleCI):

```bash
pip install pre-commit flake8 && pre-commit install
```

Health: `GET /health/live` · `GET /health/ready`

API docs: only when `ENVIRONMENT=development` (OpenAPI).

---

## Required vs optional env

| Variable | Required | Notes |
|----------|----------|--------|
| `GEMINI_KEY` | Production yes | Content generation |
| `MASTER_API_TOKEN` | Yes for admin routes | Fail-closed if empty |
| `SUPABASE_*` | For persistence | Jobs, workspaces, events |
| `ENCRYPTION_KEY` | Production | Fernet key for secrets |
| `FACEBOOK_*` / page tokens | For live publish | Dry-run pipeline works without |
| `SERVICE_MODE` | Default `full` | See table below |

See `ENV.md` and `config/settings.py` for the full list.

---

## SERVICE_MODE

| Mode | Role |
|------|------|
| `full` | API + engines + workers in one process (default local) |
| `api` | HTTP/API surface |
| `core` | Core services without full API extras |
| `director` / `meta` / `condition` | Split engine processes (`worker.py`) |
| `workers` / `monitor` / `github` | Background / ops |
| `chaos` | Chaos testing |

Cross-process messaging uses **SharedEventBus** (Supabase). In-process uses **UnifiedEventBus** (with legacy DomainEvent bridge).

---

## Project layout (important)

```
main.py                 # FastAPI app, lifespan, mounts
lifecycle.py            # Phased boot / shutdown / health
dependency_registry.py  # DI + engine capability binding
council/                # Democratic governance (canonical package)
services/pipeline/      # 10-stage content pipeline
scheduler/              # Brand / post schedulers
plugins/                # Social + industry + ops plugins
api/v1.py               # Large REST surface (split later)
products/               # Legacy — converter is Flask and NOT mounted
```

---

## Industry plugins

| Plugin | Domain models |
|--------|----------------|
| `church_mis` | Members, attendance, donations, events |
| `hospital` | Patients, visits, payments, clinic events |
| `school_mis` | Students, class attendance, fees, school events |
| `crm` | Contacts, deals, follow-ups |
| `pdf_merger` | PDF utilities |

Discovered at boot when `SERVICE_MODE` includes industry plugins (`full` / `api`).

---

## Security notes

- Do **not** commit tokens (`gh.txt` must stay empty of secrets).
- Admin routes require `MASTER_API_TOKEN` (no fail-open).
- Prefer authenticated `/api/v1/workspaces` — public tenant dump removed.
- Enable Supabase RLS in production (platform assumes you configure it).

---

## Phases completed in this tree

| Phase | Outcome |
|-------|---------|
| 0 | Boot honesty: Council, mounts, health, worker, auth fail-closed |
| 1 | UnifiedEventBus + legacy bridge; SharedEventBus = workers only |
| 2 | Async pipeline path, job mark published/failed, dry_run publish |
| 3 | Engines bind after boot; Director → scheduler/pipeline; Council imports fixed |
| 4 | Domain models for hospital/school; README; deprecate duplicate products |

---

## License / ownership

Internal Kanyoza Systems platform. Configure credentials for your own environments.

## Governed Action Execution Kernel

Business mutations now enter the typed `services/action_kernel.py` boundary.
The kernel validates `ActionIntent` against an `ActionContract`, enforces risk
and approval policy, records a durable `action_outbox` intent, and executes via
the existing `ExecutionLedger` and `ExternalActionExecutor` reliability plane.
The first governed family is CRM (`crm_add_contact`, `crm_add_deal`,
`crm_schedule_followup`, `crm_add_meeting`). See `docs/ACTION_EXECUTION_KERNEL.md`.

## V71.11
Workforce observability and operator control plane implemented. See `V71.11_STATUS.md`.
