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

## Done (later retirement, 2026-12-29)

### Card Renderer cluster — RETIRED (this section previously said KEEP)

This ledger once argued the opposite, and the argument was sound at the time: a
function-local import chain
(`services.content_engine` → `services.card_renderer` → `services.rendering.engine`)
put the deterministic card renderer on the live publish path as an image fallback,
so deleting it would have turned "LLM image generation returned nothing" into
"publish with no image".

That is no longer the code. The cluster is gone
(`services/card_renderer.py`, `services/rendering/`, `core/render_queue.py`) and
the publish path was migrated first: `domain/publishing/canonical_pipeline.py`
now resolves images through `services.image_engine` only and, when that returns
nothing, fails closed with `all_image_sources_returned_empty` instead of silently
publishing an imageless post. The declaration surfaces were cleaned in the same
retirement: no service definition, engine-topology entry, pipeline stage, health
handler, analysis string or world-model reference names the renderer.

```
grep -rn "card_renderer|svg_renderer" --include=*.py --include=*.yaml --include=*.json .
-> only tests/test_import_reachability_audit.py
```

Guards, in both directions: `::test_card_renderer_cluster_is_retired` fails if any
of the three modules resolves again or if `services.image_engine` stops being
reachable, and `::test_card_renderer_is_absent_from_runtime_declarations` fails if
`core/service_definitions.py`, `core/engine_topology.py`,
`services/engine_health_handlers.py` or the other declaration files re-introduce
the name. LLM image generation and publication are untouched.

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

## Deferred with a concrete reason (not forgotten)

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
