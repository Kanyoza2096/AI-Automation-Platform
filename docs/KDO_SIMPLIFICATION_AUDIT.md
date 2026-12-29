# KDO Simplification Audit — Phase 2: Architecture Inventory

Status: evidence gathered 2026-12-29 on branch `feat/director-leadership-election`
(after rebasing onto `staging`). This is an inventory, not a change proposal that
has been executed. Every row states the evidence used and what is still unproven.

## 1. Method and its limits

Four independent probes, all static:

1. Import scan over every non-test `.py` file: inbound references per module. Only
   top-level modules of each package were scored, so subpackage internals are
   counted as reachable whenever their package is reachable.
2. Entry-point scan for `python -m <module>` in `Procfile`, `Dockerfile`,
   `deploy/`, `scripts/`, `.github/workflows/`.
3. Cross-check of every "no inbound import" module against `tests/`, `scripts/`,
   CI workflows and the legacy-transport audit registry.
4. Direct reading of the boot path: `Procfile` -> `services/kdo_process_launcher.py`
   -> `main.py` lifespan -> `lifecycle.boot_infrastructure`.

Known blind spots, stated so no row over-claims:

- `from services import x` style imports and `importlib.import_module(name)` with a
  computed name are not always resolved. Each candidate was re-checked by hand;
  `services/local_environment_guard.py` was a false positive for exactly this reason.
- "No importer" does not prove "no value". It proves nothing starts it.
- Nothing here was measured at runtime; no production telemetry was read.

## 2. Verified runtime topology — and the defect that falls out of it

`Dockerfile` runs `honcho start --procfile Procfile`. The `Procfile` declares two
processes:

| Process | Command | What it actually starts |
| --- | --- | --- |
| `web` | `services.kdo_process_launcher web` | `gunicorn main:app`; the lifespan boots `lifecycle.boot_infrastructure` (event bus, Redis, task queue, `publish_outbox.start_drainer`, SLO alerter, plugin registry, event consumer, Director) plus three scheduler loops (knowledge review sweep, failed-job sweep, system-testing) |
| `worker` | `services.kdo_process_launcher worker` | `services.kdo_engineering_worker_process` — the engineering vertical only, inert unless its own flag is set |

`workers/runtime.py::run_service` is a **second** topology. It calls the same
`boot_infrastructure`, then starts `business_automation_worker` and
`action_outbox_worker`. It is reached only via `python -m workers.brain`,
`python -m workers.scheduler_worker` and `python -m workers.action_outbox`.

Declared entry points, from the scan:

```
services.kdo_process_launcher     # Procfile (both processes)
workers.action_outbox             # documented launcher, deploy/ docs
workers.brain                     # deploy/docker-compose.yml, deploy/SERVICE_MODE.md
workers.scheduler_worker          # deploy/docker-compose.yml, deploy/SERVICE_MODE.md
scripts.autonomous_knowledge_evidence_review
```

**Defect D1 — the deployment manifest does not start the automation loops.**
`Procfile` has no `workers` entry, so in the honcho/Render deployment
`business_automation_worker` and `action_outbox_worker` are never started. Only the
in-process `publish_outbox.start_drainer` (a different loop, in `lifecycle.py`)
runs. The self-hosted `deploy/docker-compose.yml` does start them. The two
environments therefore execute different scheduling code. This is a correctness
issue, not cosmetics: behaviour verified on the compose stack does not transfer to
the deployed service.

Evidence: `Procfile` (2 lines of process definitions), `services/kdo_process_launcher.py:32`,
`workers/runtime.py` (`if mode in {"workers", ...}`), `lifecycle.py` (`start_drainer`).

## 3. Subsystem inventory

Dispositions follow the mission vocabulary: KEEP, CONSOLIDATE, REPLACE, DEPRECATE, REMOVE.

| Subsystem | Scale | Evidence | Disposition |
| --- | --- | --- | --- |
| Director (`services/director/`) | 79 modules | mounted by `main._mount_director_routes_directly`; `get_director()` starts loops; now has a single-leader lease | KEEP as the single orchestration authority |
| Director swarm substrate (colony, skills, workforce) | ~20 modules under `director/` | migrations 234/242, live `run_coordinated_wave`, flag-gated | KEEP; flag rollout still pending |
| Publishing outbox (`core/publish_outbox.py` + `services/action_outbox_worker.py`) | 2 modules | drainer started in `lifecycle.py`; lease-checked RPCs | KEEP; this is the only durable publish path |
| Canonical publish pipeline (`domain/publishing/canonical_pipeline.py`) | 1 module, five importers | most-imported publishing module after the outbox | KEEP |
| Action Kernel (`services/action_kernel.py`) | 1 module, imported across the service layer (40+ modules) | governed execution boundary | KEEP |
| Legacy publish workers (`services/publish_worker.py`, `scheduler/post_scheduler.py`, `services/sector_brand_schedule_execution.py`) | 3 modules; importers: zero, three, one | `publish_worker` has zero code importers but is compiled by `.github/workflows/publish-worker-authorization-regression.yml` | REMOVAL BLOCKED until the capability map (Phase 3) proves no capability loss; it is publish-path code |
| `workers/` package | 4 modules | `workers/automation_worker.py` is the slim host for the drainer and due-business-automation loops; the owner approved hosting it as a second process inside the existing service, so the manifest declares `web` + `automation` and the loops are manifest-owned | DONE: one service, two processes; supervisor-safe (never exits on loop failure), health evidence wired, combined memory measured - see `docs/AUTOMATION_PROCESS_TOPOLOGY.md` |
| Sector reconciliation schedulers (`scheduler/*_reconciliation_scheduler.py`) | 8 modules | each imported exactly once, by `lifecycle.py` | CONSOLIDATE into one registry-driven reconciler |
| `council/` | 49 modules across subpackages; 9 at top level | 5 of the 9 top-level modules have no importer; `engine.py`/`router.py`/`consensus.py`/`risk.py` only import each other | DEPRECATE (advisory only, no authority) |
| `organism/` | ~10 modules | imported from `core/organism.py` and `organism/lifecycle.py`; `registry.py` orphaned | KEEP the state synthesis path; REMOVE `registry.py` |
| Knowledge base (`services/knowledge_base.py` + `api/routers/knowledge.py`) | 2 + review sweep | sweep scheduler started in `main.py` lifespan | KEEP as the authoritative KB |
| `services/knowledge_evaluation.py`, `knowledge_conflict_resolution.py` | 2 modules | no importer, no test | DEPRECATE (Notion/supplemental era) |
| Health surfaces | `health_monitor_service`, `unified_health`, `core/platform_state_health`, `core/circulation_monitor` + `circulation_path_probes`, `services/worker_health_evidence`, `v69_*_facebook_health_*` (3) | multiple independent reporters, no single owner | CONSOLIDATE behind one health registry |
| Stores/repositories | dozens of `*Store`/`*Repository` classes across `services/`, `core/`, `repositories/` | `services/director/stores.py` alone defines Supabase + Async + InMemory variants | CONSOLIDATE the Director's three variants behind one interface |
| Versioned certification modules (`services/v*`, `c*`, `ipc*`, `phase9*`, `meta_agent*`, `enterprise_*`) | 144 modules: 75 imported by runtime code, 68 imported only by their certification tests, 1 with no static importer | CORRECTED 2026-12-29: an AST import-graph pass disproves the earlier '79 with no importer' claim. `services/phase9_reconciliation.py` is imported by `models/business_state_drift.py`; `services/v67_recovery_lifecycle.py` is imported by `services/action_outbox_worker.py`; the one apparent orphan is named by dotted string from a runtime registry whose installer `main.py` calls at boot | NO wholesale deletion. Classify per module after the capability map; see `docs/KDO_SIMPLIFICATION_DELETION_LEDGER.md` |

## 4. Orphaned code, with the checks that were actually performed

122 modules have no inbound import. After removing declared `python -m` entry
points, modules imported by `scripts/`, and modules named in the legacy-transport
audit contract (`services/twitter.py`, `services/whatsApp.py` are whitelisted by
`services/action_boundary_audit.py`), the genuinely unreferenced set is:

```
core/chaos_monkey.py            core/exceptions.py
council/circuit_breaker.py      council/persistence.py
council/reability.py            council/routes.py           council/schemas.py
guardian/evaluate.py            organism/registry.py        scheduler/scan_scheduler.py
services/article_semantic_reviewer.py                       services/billing.py
services/email_cleanup_scheduler.py                         services/html_card_engine.py
services/kdo_engineering_worker_web.py                      services/legacy_devotional_source.py
services/platform.py            services/prompt_cache.py    services/svg_renderer.py
```

Resolved since this list was written (2026-12-29):

- `core/api_auth.py` - **deleted**; it was a deprecated adapter with no importers
  that delegated to `core.species_auth`. See `docs/KDO_SIMPLIFICATION_DELETION_LEDGER.md`.
- `core/ssrf_guard.py` - **wired**, and it needed a defect fix first: it rejected
  every DNS hostname because `_is_private_ip` treated non-IP input as private.
  It now guards `utils/http_client` (`HttpClient` and `AsyncHttpClient`).


Two of these deserve a warning rather than a deletion:

- `core/ssrf_guard.py` and `core/api_auth.py` look like security controls. An
  unreferenced security control is worse than no control, because it implies
  protection that is not wired. Wiring them or deleting them are both defensible;
  leaving them silently unreferenced is not.
- `services/article_semantic_reviewer.py` is still listed as a trigger path in
  `engineering-vertical-tests.yml` and `post-workflow-evidence-gate.yml`. Either it
  is used and the importer was lost, or the workflow triggers are stale. That
  question must be answered before deletion.

`scheduler/scan_scheduler.py.Disabled` (a `.Disabled` suffix, not importable) is
already dead on disk and should be removed with no further analysis.

## 5. Ranked structural defects

1. **D1 — two runtime topologies** (section 2). Deployment runs fewer loops than
   the documented architecture.
2. **D2 — no single scheduling authority.** `lifecycle.py` starts sector
   reconcilers, `main.py` starts three more loops, `workers/runtime.py` starts two
   more, the Director runs its own `_main_loop`, and `scheduler/brand_scheduler.py`
   runs inside whichever process happens to boot it. Nothing enumerates the
   complete set, so "is the scheduler running?" has no single answer.
3. **D3 — health has no owner.** Six or more independent health reporters, plus a
   lifecycle snapshot cache, plus `unified_health`. A failure can be visible in one
   and absent in another.
4. **D4 — Director store triplication.** `SupabaseStore`, `AsyncSupabaseStore` and
   `InMemoryStore` each implement the same contract; the leadership work already
   hit this (renewal existed in two of three).
5. **D5 — publishing has four candidate entry paths** (`canonical_pipeline`,
   `publish_orchestration`, `publish_worker`, `scheduler/post_scheduler`) with only
   the outbox demonstrably live.

## 6. What Phase 2 did not establish

- Whether the 8 sector reconciliation schedulers are functionally distinct or
  copies of one template. That decides CONSOLIDATE vs REMOVE.
- Whether `services/platform.py`, `services/prompt_cache.py`,
  `services/html_card_engine.py` and `services/svg_renderer.py` are referenced by
  configuration, templates or runtime string lookups outside Python.
- Whether any Render-level service (absent from the repo) starts a `workers`
  process. Only the repository manifest was inspected.

These are the inputs Phase 3 needs before any deletion is proposed.
