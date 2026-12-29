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

### Card Renderer cluster — KEEP (corrected decision, not a deferral)

**Corrected 2026-12-29 after an AST import-graph pass.** Earlier revisions of this
ledger, and `docs/KDO_PHASE1_ARCHITECTURE_AUDIT.md` section 7.1, recorded this cluster
as unreachable except for one lazy container edge. That was wrong. The evidence
behind it was a *top-level* `import` scan, and every live call site is a
function-local import:

| Call site | Shape | What it does |
| --- | --- | --- |
| `domain/publishing/canonical_pipeline.py` auto-image block | `from services.rendering.engine import card_renderer as _renderer` inside the function | renders a card when `image_engine` returns nothing and sets `image_source="card_renderer_fallback"` |
| `core/render_queue.py::_render_worker` | `from services.card_renderer import card_renderer` inside the loop | primary render for a queued `post_dict` |
| `core/render_queue.py::_render_html_with_brand` | same import, inside the function | brand-aware HTML fallback through `render_legacy` |
| `services/content_engine.py` render chain | `from services.card_renderer import card_renderer` | `card_renderer.render(...)` and `render_html_only(...)` |
| `core/service_definitions.py::_resolve_card_renderer` | lazy resolver | container service `card_renderer` (not critical) |

Reachability from `scripts/audit_import_reachability.py` (AST, nested imports
included; entrypoints are the Procfile processes plus the `main.py` mount-table
strings):

```
lifecycle -> core.render_queue              -> services.card_renderer
lifecycle -> services.content_engine        -> services.card_renderer
lifecycle -> services.publish_orchestration -> domain.publishing.canonical_pipeline -> services.rendering.engine
lifecycle -> core.service_definitions       -> services.rendering.engine
```

Every module in `services/rendering/` is reachable: `engine`, `layout`,
`layout_comparison`, `layout_editorial`, `layout_grid`, `layout_hero`,
`layout_list`, `layout_pipeline`, `layout_quote`, `cairo_text`, `fonts`,
`icon_library`, `typography`, `render_utils`, `brand_style`.

Consequence: retiring the cluster would remove the **deterministic image fallback
from the live publish path**. A post whose LLM image generation returns nothing
would publish with no image instead of a rendered card, which contradicts the
mission constraint to preserve LLM image generation and publication. The cluster
is therefore kept.

Guard: `tests/test_import_reachability_audit.py::test_card_renderer_cluster_is_reachable`
and `::test_whole_rendering_package_is_reachable` fail if the cluster stops being
reachable or disappears.

Still open for a later, separately reviewed change (needs an operator decision):
`services/card_renderer.py` is a two-line re-export shim over
`services/rendering/engine.py`, so one object has two import paths. Collapsing to
one path is safe only if `services/director/analysis.py`, which names the module
path as a *string* for observation, moves in the same change.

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

### `services/publish_worker.py` — DONE (Phase 6)

Retired in `686b79d` (`refactor(kdo): retire the legacy publish worker entry point`).
It was a second entry point into `execute_governed_publish`, reachable from no
entrypoint. The guarantee its two tests guarded is enforced one layer lower, on the
live boundary: `execute_governed_publish` calls
`assert_publish_allowed(decision_id, workspace_id, strict=True)` before an action
kernel exists, so a missing decision is refused there. The wrapper tests were
replaced by `tests/test_governed_publish_decision_required.py`, which asserts the
same invariant against the live path (source metadata never substitutes for a
decision; the kernel is never constructed). The CI workflow now watches
`services/publish_orchestration.py` and the new contract test.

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
2. ~~Card Renderer retirement~~ — CANCELLED: the cluster is live (see the corrected entry above).
3. `email_cleanup_scheduler` + its CI workflow — one commit, after scope confirmation.
4. `reliability/*` — after the user picks delete-or-wire.
5. ~~`publish_worker`~~ (done, tests moved first).
6. Certification batch — after Phase 4.
