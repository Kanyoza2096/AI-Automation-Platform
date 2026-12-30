# Capability retirement record (2026-12-29)

Scope: execute the approved legacy-capability elimination on
`feat/kdo-simplification-phase2` (PR #974), without changing publish
authority, the one-service / two-process topology, or any production state.

## Retired

### Trend

- `services/smart_sensor.py` was reachable only from the trend sensor test and
  is deleted. `council/personas/trend.py` is **not** deleted: the Council
  persona set is still live (see below) and its size is contract-tested.
- Stale tests that imported modules already absent from the tree
  (`plugins.trend_intelligence.plugin`, `services.trend_publish_bridge`) are
  removed, together with the two trend entries in the publish-path governance
  test. The remaining governance assertions in that test are unchanged.

### News

Removed end to end: `services/news_scraper.py`, the scheduler news slots
(`brand_scheduler`), the post-scheduler news worker and safe-hold
(`post_scheduler`), the owner commands `!news` / `!technews` / `!malawinews` /
`!trending` and the `/news` slash command, `news_posting_hours_utc` (settings),
`news_hours_utc` (API model), the tenant `news_hours` field, the `NEWS_POST` /
`NEWS_PUBLISH` workflow enums and the orphaned `generate_news_post` generator.

A queued `news` job is now rejected explicitly in both the enqueue and worker
paths instead of falling through to an unhandled branch, so a job left over
from a previous deploy cannot be silently dropped or silently published.

### Card Renderer

Removed: `services/card_renderer.py`, the whole `services/rendering/` package
and `core/render_queue.py`, plus every runtime declaration that referred to
them — service definitions, the lifecycle boot step and its health provider,
engine topology and dependency graph, meta-engine and director getters,
director analysis, engine health handlers, circulation monitor, and the
`CardRendererStep` pipeline stage.

LLM image generation is preserved and remains the only image source:
`services/image_engine.py` is untouched. When it returns nothing, the render
stage records `skipped` and the post publishes text-only — the behaviour that
already existed when both sources failed. A brand configuration that still
selects the retired `card` visual strategy is normalised to AI image rather
than silently producing no media.

## Not retired, with evidence

### Council — retained (governance wiring, not decoration)

Only the two dead facades `plugins/council/` and `organism/council/` were
deleted; neither had a runtime importer. The canonical `council/` package stays
because it is live:

- `services/director/{core,api,utils,models}.py` and
  `services/condition_engine/{core,api,utils,analysis,models}.py` resolve
  `council.integration.get_council`.
- `lifecycle.py` calls `bind_condition_engine_with_council(ce)`, which wires the
  Condition Engine's action executor through Council. Removing Council falls
  back to `default_action_executor`, i.e. it removes an approval layer in front
  of condition-engine actions.
- `domain/publishing/canonical_pipeline.py` deliberates through Council for
  `medium`/`high`/`critical` risk and blocks the publish when Council is
  required but unavailable.
- `dependency_registry.py` consults it on the publish path.

Retiring Council therefore changes which publishes and actions are gated. That
is a governance decision, not a cleanup edit, and it was not taken unilaterally
here. A future change must first decide what replaces the risk-tiered
deliberation gate and prove the Action Kernel covers it.

### Explicitly untouched (unresolved decisions)

- **Gmail cleanup** — scheduler-only removal vs full capability retirement is
  still undecided. No file, route, scheduler entry or test was changed.
- **Reliability Engine** — delete vs intentional integration is still
  undecided. No file was changed.

## Verification

- `tests/test_engine_truth.py`, `tests/test_import_reachability_audit.py`,
  `tests/test_director_cognition_control_plane.py`,
  `tests/test_director_observation_bridge.py`,
  `tests/test_route_wiring_audit.py`: pass after the changes.
- `tests/test_c7_1_runtime_authority_convergence.py`: 6 passed.
- `tests/test_phase47_publish_path.py` has 4 failures that are **pre-existing**:
  they assert source shapes in `workflows/post_workflow.py` and `api.py`, files
  this work did not modify (`git diff` shows no source change in either).
- The reachability audit now fails closed if the card-renderer modules
  reappear.
