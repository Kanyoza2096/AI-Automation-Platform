# Phase 5 — Retirement ledger (decisions, evidence, coordination)

Rule applied throughout: an implementation is retired only when every reference surface has
been checked — static imports, string/dynamic loading, routes, health/topology declarations,
migrations, tests, CI workflows, docs. A declared *name* is not an implementation, and a
capability is not an implementation.

## Done

| Module | Evidence before deletion | Verified after |
| --- | --- | --- |
| `services/html_card_engine.py` | 0 importers, 0 tests, 0 routes, 0 SQL, 0 CI; only the Phase 1 audit and one docs line mentioned it | app constructs, 477 routes, cognition/observation and pipeline tests pass |
| `services/svg_renderer.py` | 0 importers, 0 tests, 0 routes, 0 SQL, 0 CI; only a stale comment in `services/rendering/layout.py` | same |

Commit `b6?ab?e2` — `refactor(kdo): retire two unused card-renderer modules`.

## Deferred with a concrete reason (not forgotten)

### Card Renderer implementation (`services/rendering/*`, `services/card_renderer.py`)

The implementation is only reached lazily (`core/service_definitions.py::_resolve_card_renderer`
→ `define_service("card_renderer", ..., critical=False)`), but the **name** is declared in six
runtime surfaces:

| Surface | Declaration | Consequence of deleting the module alone |
| --- | --- | --- |
| `core/service_definitions.py:18x` | lazy resolver + service registration | container resolution raises instead of returning a renderer |
| `core/engine_topology.py:28` | `"card_renderer": ("render_queue", "content_engine")` | topology lists a node with no implementation |
| `services/pipeline/pipeline.py` | pipeline stage named `card_renderer` | stage fails at import time |
| `services/director/analysis.py` | `("services.card_renderer", "card_renderer", "card_renderer", Sector.CONTENT)` | Director analysis observes a module that cannot import |
| `services/director/cognition/world_model.py` | `"card_renderer"` in the known-entity list | world model reports a permanently failed observer |
| `services/engine_health_handlers.py` | `"card_renderer": card_renderer_health` | health reports degraded for a removed engine |

Required order for retirement (each step reversible, tests move with the step):

1. Remove the `card_renderer` pipeline stage and its tests.
2. Remove the topology node and the analysis observer entry; update
   `tests/test_director_cognition_control_plane.py` expectations.
3. Remove the health handler mapping entry.
4. Remove `define_service("card_renderer", ...)` and the resolver.
5. Delete `services/rendering/` and `services/card_renderer.py`, then drop `pycairo` from
   `requirements.txt` (its only consumer is `services/rendering/cairo_text.py`), and update
   `scripts/runtime_preflight.py` and the certification gate's expected-package list.

Doing 1–4 without 5 leaves dead declarations; doing 5 first breaks Director cognition. The
order above is why this is a separate, coordinated change rather than a deletion.

### `services/email_cleanup_scheduler.py`

Zero importers, zero tests, zero routes. Referenced only by
`.github/workflows/personal-gmail-cleanup-tests.yml` and the audit doc. The capability stays in
`routes/email_routes.py` (8 routes) and `routes/email_triage_routes.py` (10 routes), which are
mounted. Retirement is safe at the code level; it is deferred because the user asked for the
*desired scope* to be confirmed before irreversible removal (unmount vs delete), and because the
CI workflow must be retired in the same commit or it will keep testing a deleted file.

### `services/reliability/*`

No importer outside the package; 2 test files; 2 docs. It is an unmounted remediation engine.
Two options, both valid: (a) delete package + tests + docs, (b) keep and wire deliberately.
Deferred until the user picks one, since "keep the capability, retire the implementation" is not
possible here — there is no other implementation of remediation.

### `services/publish_worker.py` (Phase 6 item, not a plain deletion)

Zero static importers, but a dedicated CI workflow
(`publish-worker-authorization-regression.yml`) and 2 tests. It is a **second publishing
implementation**. Retiring it is governance work: move
`tests/test_phase61_legacy_execution_convergence.py` and `tests/test_staging_e2e_publish.py` to
the governed path first, then delete, then retire the workflow. Until then it stays, because a
legacy publishing path that is merely unreferenced is still a risk if anything re-enables it.

### Verifier rollback files — KEEP (decision, not deferral)

`services/verification/proxy.py` and `services/verification/process_launcher.py` have no
importer and the in-process verifier replaced them. They cost nothing at runtime (never
imported) and are the documented rollback path. Keep until the in-process verifier has a
production release behind it.

### Certification / evidence modules (`services/v6x_*`, `v7x_*`, `phase9_*`, ~30 files)

No entrypoint path reaches them. They are proofs written for past phases, not runtime code.
Batch retirement is safe in principle but must happen **after** the Phase 4 Director
consolidation, because some of them pin Director contract expectations in tests that Phase 4
will rewrite anyway. Retiring them first would mean rewriting the same tests twice.

## Ordering summary

1. ~~`html_card_engine`, `svg_renderer`~~ (done)
2. Card Renderer coordinated retirement (1–5 above) — Phase 4-adjacent, needs the analysis and
   world-model edits in one review.
3. `email_cleanup_scheduler` + its CI workflow — one commit, after scope confirmation.
4. `reliability/*` — after the user picks delete-or-wire.
5. `publish_worker` — Phase 6, tests move first.
6. Certification batch — after Phase 4.
