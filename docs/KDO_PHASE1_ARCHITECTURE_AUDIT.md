# Phase 1 — Backend architecture audit (read-only)

Status: **evidence collected, no production behaviour changed.** Every number in this
document was produced by running code in this sandbox against this commit, or by static
analysis that is named next to it. Where something is *not* verified, it says so.

Scope: what actually runs, what it costs, what is duplicated, and what could be retired —
with dependencies and risks. This is the input to Phases 2–8, not a decision to delete.

## 1. Method and its limits

| Signal | How it was produced | What it can and cannot prove |
| --- | --- | --- |
| Route inventory | Built the real app (`main.create_app()`) and read `app.routes` | Proves a handler is mounted at import time. Cannot prove traffic. |
| Import graph | AST parse of all non-test modules, resolving relative imports (`/tmp/audit/import_graph.py`) | Proves static import edges. Cannot see string-based loading. |
| Reachability | Transitive closure from every real entrypoint — `main`, `services.kdo_process_launcher`, `workers.*`, `scripts.*`, plugin `plugin` modules, and every module-path string named in `main.py` | Proves "not reachable statically from any entrypoint". |
| Dynamic loading | Located `importlib.import_module` / `__import__` sites and the data-driven mount table in `main.py` | Proves which modules can be reached by name only. |
| Reference surfaces | For each candidate: `grep` across `.py/.md/.sql/.yml/.yaml/.json/Procfile`, split by directory (tests / docs / migrations / CI) | Proves where a name is mentioned. Mentions are not usage. |
| Startup cost | Fresh process: time `import main`, time `create_app()`, `ru_maxrss` | Real, repeatable, sandbox-specific. |
| Boot cost | `uvicorn main:app` → first HTTP 200 on `/health/live`, then `VmRSS` | Real end-to-end boot including lifespan. |
| Memory | PSS from `/proc/<pid>/smaps_rollup`, VmHWM from `/proc/<pid>/status` | PSS is the correct proxy for a cgroup limit; it is not kernel accounting. |

Limits that matter for reading the tables below:

- Static reachability **cannot see** string loading. `main.py` mounts routers from a table of
  `(name, module_path, attr)` strings, so a route module legitimately has zero import edges
  and still serves traffic. Every route module in this document was cross-checked against the
  runtime route inventory.
- Absence of a mention proves nothing about external consumers (other repos, clients calling
  the HTTP API). Retiring a *route* is a contract decision; retiring a *module with no route*
  is not.
- Memory and boot numbers are sandbox numbers (Python 3.13, this machine). They rank
  contributors; they are not Render measurements.

## 2. Verified runtime topology

```
Procfile
├── web          python -m services.kdo_process_launcher web
│                 └── gunicorn -k uvicorn.workers.UvicornWorker  (Procfile/launcher)
│                      └── main:app  → lifespan → boot_infrastructure() → serve
└── automation   python -m workers.automation_worker
                   ├── action-outbox-drainer  → ActionOutboxWorker → services.action_kernel
                   ├── business-automation    → services.business_automation_worker
                   └── automation-heartbeat   → health evidence
```

Facts verified in code, not assumed:

- `main.py` mounts **477 HTTP routes** from **77 endpoint modules** at construction time.
  Route mounting is data-driven: `_mount_routes` walks a table of module-path strings
  (`main.py:964` onward), which is why static import analysis alone under-reports usage.
- Director runs **in-process** in the web app; the proxy path is disabled
  (`main.py` logs `Director proxy DISABLED`). `services.verification.proxy` is therefore
  dead in this topology and a guard test asserts it is not imported.
- The automation process imports neither `lifecycle` nor `workers.runtime`, so it does not
  call `boot_infrastructure` — no duplicate publish-outbox drainer, SLO monitor, sector
  reconcilers, plugin registry or event consumers.
- Publishing authority is unchanged: the drainer executes already-authorized work through
  `services.action_kernel`; nothing in the worker admits missions or approves publishing.

## 3. Inventory (measured)

| Item | Count | Source |
| --- | --- | --- |
| Python modules (non-test) | 1276 | AST walk |
| Static import edges | 3250 | AST walk |
| HTTP routes | 477 | runtime `app.routes` |
| Endpoint modules | 77 | runtime `app.routes` |
| Declared scheduler loops | 15 | `services/scheduler_registry.py` |
| `asyncio.create_task` sites in `main.py` | 5 | source |
| `asyncio.create_task` sites in `lifecycle.py` | 1 | source |
| Distinct `KDO_*` flags (non-test) | 291 | source scan |
| `os.getenv` / `os.environ.get` sites (non-test) | 491 | source scan |
| Procfile processes | 2 | `Procfile` |

Two findings already visible in the counts:

1. **291 flags with 491 read sites** is the single largest source of behavioural branching in
   the codebase. Any "what does this system do" question has 291 possible answers.
2. **`services/scheduler_registry.py` has no runtime importer.** Its only references are tests,
   memory notes and CI. It is a static inventory of loops, not a supervisor: nothing at runtime
   consults `SCHEDULER_LOOPS`, `EXTERNAL_HOSTS` or the owner map. Treat its output as
   documentation, and note that "the registry says a loop is owned" is not evidence that the
   loop runs.

## 4. Reachability findings

Entrypoints used: `main`, `services.kdo_process_launcher`, `workers.automation_worker`,
`workers.action_outbox`, `workers.runtime`, `services.verification.service`,
`services.kdo_engineering_worker_process`, all `scripts.*`, all `plugins.*/plugin.py`, plus
every module-path string in `main.py`.

- Reachable: 936 modules.
- Not reachable from any entrypoint: 340 modules (78 of them package `__init__` shims, which
  are imported implicitly and are not evidence of anything).
- Non-package modules with no entrypoint path: **262**, totalling 44,865 lines.

The 262 are **not** a deletion list. They fall into four groups, and only the first is a
retirement candidate:

| Group | Example | Why it exists |
| --- | --- | --- |
| Certification / evidence modules written for a past phase | `services/v68_objective_certification.py`, `services/v7*_*_certification.py`, `services/phase9_*` | Ran once as proofs, then nothing imported them |
| Superseded implementations | `services/publish_worker.py`, `services/verification/proxy.py`, `services/verification/process_launcher.py` | Replaced by the governed outbox / in-process verifier |
| Optional subsystems never mounted | `services/reliability/*`, `services/email_cleanup_scheduler.py`, `services/billing.py` | Gated features that no code path wires in |
| Test-only helpers and package shims | `products.*`, `domain.*` re-export shims | Imported by tests, not by the app |

## 5. Candidate clusters, with every reference surface checked

Confidence: **VERIFIED** = no static importer *and* no string reference outside docs/tests;
**STRONG** = no static importer but referenced by a test or CI job that must move with it;
**WEAK** = reachable through a path this analysis cannot see; needs runtime confirmation.

### 5.1 Card Renderer cluster — STRONG (user reports it unused; code agrees, one caveat) — CORRECTED: KEEP

> **Correction (2026-12-29).** The table below came from a top-level `import` scan
> and missed the function-local imports that reach this cluster.
> `domain/publishing/canonical_pipeline.py`, `core/render_queue.py` and
> `services/content_engine.py` all import the renderer inside a function body, and
> `scripts/audit_import_reachability.py` resolves them: the cluster is reachable
> from `lifecycle`, and the renderer is the deterministic image fallback on the
> live publish path. It is **not** a retirement candidate. See
> `docs/KDO_PHASE3_RETIREMENT_LEDGER.md`. The rest of this section is kept as
> originally written, for the record.

| Module | Static importers | String references | Notes |
| --- | --- | --- | --- |
| `services/html_card_engine.py` | 0 | docs only | No route, no test, no migration |
| `services/svg_renderer.py` | 0 | imports `services.rendering.layout` | Not imported by anything |
| `services/rendering/*` (engine, layout) | 0 direct | `core/service_definitions.py:8x` imports `services.rendering.engine.card_renderer`; `services/card_renderer.py` imports it | The only live-looking edge |
| `services/card_renderer.py` | 0 | none outside the cluster | Nothing imports it |

The caveat is `core/service_definitions.py`. It is the one non-cluster file that names the
renderer, so retiring the cluster requires answering: is `core.service_definitions` itself
reachable, and does anything call the renderer through it? That is a Phase 5 task with a
specific check, not an assumption.

### 5.2 Personal Gmail cleanup — VERIFIED for the scheduler, needs scope confirmation

`services/email_cleanup_scheduler.py`: 0 importers, 0 tests, referenced only by
`.github/workflows/personal-gmail-cleanup-tests.yml` and the simplification audit doc. The
capability (mail triage) lives elsewhere: `routes/email_triage_routes.py` and
`routes/email_routes.py` are mounted (10 + 8 routes). So the *scheduler* can be unmounted
without deleting the capability — but the user's desired scope must be confirmed before
anything is removed, because "unmount" and "delete" are different outcomes.

### 5.3 Reliability Engine — VERIFIED unused at runtime

`services/reliability/*` (engine, executor, planner, diagnostician, memory, models, policies,
pulse): the package has no importer outside itself; 2 test files reference it; 2 docs describe it.
It is a self-contained remediation engine that nothing calls. Disabling is a flag question;
deleting is a Phase 5 decision with the tests.

### 5.4 Verifier leftovers — VERIFIED dead in the current topology

`services/verification/proxy.py` and `services/verification/process_launcher.py` have no
importer; the in-process integration replaced them and `Procfile` no longer declares a
`verifier:` process. A guard test asserts the proxy is not imported. They are rollback
material: keeping them costs nothing at runtime (never imported) and they are the documented
rollback path for the in-process verifier. Recommendation: **KEEP**, do not delete, until the
in-process verifier has run in production for a release.

### 5.5 Legacy publishing path — STRONG

`services/publish_worker.py`: 0 static importers, but a dedicated CI workflow
(`publish-worker-authorization-regression.yml`) and 2 tests
(`test_phase61_legacy_execution_convergence.py`, `test_staging_e2e_publish.py`) reference it.
Retiring it means moving those tests first, and confirming no scheduled or manual publish path
still routes through it. This is the highest-value consolidation target in Phase 6 because a
second publishing implementation is a governance risk, not just dead weight.

### 5.6 Woven subsystems — do not treat as candidates

`council` (162 non-test files, 42 test files, 7 migrations), `organism` (165 files),
`species` (208 files) are referenced from `main.py`, `lifecycle.py`, `dependency_registry.py`, routes, migrations and
tests. They may be decorative at runtime, but that has to be established per subsystem by
tracing execution, not by counting imports. Deferring them is correct; deleting them on the
basis of this audit would be reckless.

## 6. Startup and memory (measured here)

Fresh process, `ENVIRONMENT=development`:

| Stage | Time | Peak RSS |
| --- | --- | --- |
| `import main` | 2.1–2.2 s | 124.6–125.0 MB |
| `main.create_app()` | +0.2 s | 128.4–128.9 MB |
| `uvicorn main:app` → first 200 on `/health/live` | 14.5 s total | 173.6 MB |

Two-process totals measured with the real processes (see
`docs/AUTOMATION_PROCESS_TOPOLOGY.md`):

| Process | PSS | Peak RSS |
| --- | --- | --- |
| web (gunicorn master + 1 uvicorn worker) | 180.3 MB | 171.9 MB |
| automation (idle, database unconfigured) | 30.5 MB | 40.8 MB |
| **combined** | **210.8 MB** | **212.7 MB** |
| automation worst case (kernel + provider I/O + recovery imports) | — | 67.6 MB |

Reading of these numbers:

- **~14.5 s to first healthy response** is a real availability cost: on Render Free every
  cold start after sleep pays it, and a rolling deploy pays it twice.
- Import of `main` alone is 2.1–2.2 s and ~125 MB, before a single request. Eager import is
  the dominant cost of both startup and resident memory.
- Memory is **not** the binding constraint at idle (≈213 MB of 512 MB). Startup time and eager
  imports are the constraint worth attacking in Phase 3.

## 7. KEEP / SIMPLIFY / CONSOLIDATE / RETIRE

| Verdict | Item | Evidence | Dependency order |
| --- | --- | --- | --- |
| KEEP | Action Outbox + Action Kernel + governed handoff | Only governed execution path; most robust component | — |
| KEEP | In-process verifier + rollback files | `proxy.py`/`process_launcher.py` unused but are the rollback path | — |
| KEEP | Director in-process, colony, dispatch gate | Runtime path for missions; contracts pinned by tests | — |
| SIMPLIFY | Eager import graph (`main` 2.1 s / 125 MB) | §6 | Phase 3 |
| SIMPLIFY | 291 flags / 491 read sites | §3 | Phase 3 (collapse, do not remove behaviour) |
| SIMPLIFY | 477 routes across 77 modules | §2 | Phase 2 (inventory per route, not bulk removal) |
| CONSOLIDATE | `services/publish_worker.py` vs governed outbox | §5.5 | Phase 6, after tests move |
| CONSOLIDATE | `scheduler_registry` presented as runtime truth | §3 — no runtime importer | Phase 3 (make it enforced or clearly doc-only) |
| RETIRE (candidate) | Card Renderer cluster | §5.1 — one edge to resolve | Phase 5 |
| RETIRE (candidate) | `email_cleanup_scheduler` | §5.2 — capability stays | Phase 5, after scope confirmation |
| RETIRE (candidate) | `services/reliability/*` | §5.3 — no caller | Phase 5, after scope confirmation |
| RETIRE (candidate) | `v6x/v7x/phase9` certification modules (~30 files) | §4 — no entrypoint path | Phase 5, batch, tests move with them |
| DEFER | `council`, `organism`, `species` | §5.6 — woven | Phase 2 analysis, not Phase 5 |

## 8. Not verified by this audit

Stated explicitly so no later phase assumes it:

- Route-level traffic. Nothing here shows which of the 477 routes are called.
- External consumers of any HTTP contract.
- Whether `core/service_definitions` reaches the renderer at runtime (the one edge that gates
  the Card Renderer decision).
- Which of the 262 unreachable modules are imported by *dynamic* code outside `main.py`
  (the plugin loader in `lifecycle.py:862` is accounted for; anything else is not).
- Render-side memory, CPU and restart behaviour. The Render service has been suspended since
  2026-12-12, so no instance metrics exist to compare against §6.
- Behaviour of `council`/`organism`/`species` at runtime.

## 9. What this implies for the next phases

1. **Phase 2 (target architecture):** the minimum architecture is already visible — one web
   process, one automation process, one governed execution path, one verifier topology. The
   rationalization work is deciding which of the 477 routes and 291 flags belong to it.
2. **Phase 3 (runtime simplification):** attack eager import (2.1 s / 125 MB) and boot
   (14.6 s), and make `scheduler_registry` either enforced or explicitly documentation.
3. **Phase 5 (retirement):** start with the clusters whose reference surface is fully
   enumerated here (Card Renderer, Gmail scheduler, Reliability Engine, certification batch),
   each as its own reversible commit with tests moved in the same change.
4. **Phase 6 (execution consolidation):** `publish_worker` is the one place where a second
   publishing implementation could contradict the governed path. Verify and retire.
