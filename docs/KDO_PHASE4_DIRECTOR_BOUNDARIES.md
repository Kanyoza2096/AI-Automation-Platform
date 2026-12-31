# Phase 4 — Director and core boundaries

Status: **contract tests added, no runtime behaviour changed.** This phase was
scoped to small, contract-preserving changes. Nothing here deletes a module,
changes an authority decision or alters a request path.

Reproduce every number in this document with:

```bash
python scripts/audit_import_reachability.py
python scripts/audit_import_reachability.py --explain services.director.orchestration.attribution
python -X importtime -c "import main" 2>&1 | sort -t'|' -k2 -rn | head
```

## 1. The boundary the system depends on

```
Scheduler  ──admits/delegates──►  Director  ──plans, hands off──►  durable outbox row
                                                                        │
                                                    automation process ─┘
                                                            │
                                            Action Kernel ──► provider connector
```

Four statements are now enforced by `tests/test_layer_boundaries.py`, which reads
the import graph rather than trusting a comment:

| Statement | Test | What a violation would mean |
| --- | --- | --- |
| The automation worker imports no `services.director.*` module | `test_automation_worker_holds_no_director_authority` | The governed worker would gain mission-admission or planning authority |
| The `scheduler` package imports no publish-execution module | `test_scheduler_admits_but_never_executes_publishing` | A schedule could publish without crossing the outbox |
| No module inside `services.director` imports `execute_governed_publish` | `test_director_never_executes_through_the_kernel` | The Director would execute publishing instead of handing off |
| Exactly five declared modules reach `execute_governed_publish` | `test_only_declared_modules_reach_the_governed_publish_executor` | A sixth publishing path appears without review |

The five permitted callers are listed in the test with a reason each:
`core.publish_outbox` (the drainer that executes claimed work),
`workflows.post_workflow` and `workflows.article_workflow` (governed workflow
steps), `api.e2e_routes` (test-only surface) and `services.director_bindings`
(explicit-caller binding that refuses source-less autonomous invocations).
Adding a name is a governance decision, and the test forces it to be reviewed as
one.

### The Director's handoff, verified

`services/director/api.py` publishes by issuing an internal decision and calling
`run_canonical_publish(..., durable=True)`, then requiring a durable queue
receipt: the result must be `ok` and `queued`, and its `outbox_id` must equal the
mission's expected outbox identity. The drainer in the automation process then
executes the row through the Action Kernel. That is why the Director package does
not import `execute_governed_publish`, and the boundary test keeps it that way.

`services/director/core.py` does import `services.action_kernel`, but only to
build an in-memory kernel (`db=None, allow_in_memory=True`) and read
`registered_action_types()` and contract metadata for capability discovery. It
cannot execute. `test_director_kernel_access_is_read_only_and_declared` pins the
reader set to that single module so a future import has to justify itself.

## 2. Alleged-unreachable Director modules — investigated, none removed

`docs/KDO_PHASE2_TARGET_ARCHITECTURE.md` listed several Director modules as
unreachable and marked them CONSOLIDATE. An import-graph pass confirms they have
no entrypoint path, but "unreachable" is not the same as "safe to delete": most
are named by tests, and two are contracts delivered by the Director intelligence
work (`AGENTS.md`, increments 1 and 2). Deleting them would delete the tests that
pin those contracts and would not simplify any live path, because no live path
runs them.

| Module | Runtime reach | Test references | Verdict |
| --- | --- | --- | --- |
| `orchestration.attribution` | none | yes | KEEP — claim-attribution contract (intelligence increment 1). Fails closed by design and is not wired yet |
| `workforce.capability_gaps` | none | yes | KEEP — fleet-level gap aggregation contract (increment 1) |
| `observability` | none | no | KEEP — its sensitive-key tuple is the reference for telemetry redaction; now protected by a drift test (section 3) |
| `governance_policy` | none | yes | KEEP for now — policy contract; consolidating it needs a decision about which module owns governance policy |
| `adaptive_learning`, `controlled_autonomy`, `multi_organisation`, `tenant_boundary`, `intervention`, `domain_onboarding`, `extension_contract` | none | some | DEFER — each needs a per-module decision; none is on a live path, so leaving them costs runtime nothing |
| `cross_domain_certification`, `orchestration.system_testing_identity`, `scheduled_mission_lifecycle`, `supervision.reconciliation`, `orchestration.advisory_plan` | none | some | DEFER — batch this with the certification-module retirement (Phase 5 ordering, step 6), which the Phase 3 ledger schedules after Phase 4 |

Why nothing was deleted in this phase:

1. Removal would not reduce boot cost or memory. None of these modules is
   imported by `main`, so deleting them changes no measurement (section 4).
2. Several are the only tests of a contract the mission wants to keep
   (attribution, capability gaps, sensitive-key redaction).
3. The Phase 3 ledger already schedules the certification batch as a single
   later commit with its tests moving in the same change. Splitting it here would
   rewrite the same tests twice.

## 3. Redaction lists — a real drift risk, now contracted

`services/telemetry/sanitize.py` keeps its own sensitive-key tuple instead of
importing `services/director/observability.py`, so telemetry keeps redacting even
if the Director module cannot be imported. The file states it is a superset of
the Director list; that claim was untested.

`tests/test_observability_redaction_alignment.py` now fails if the Director list
gains a marker the telemetry list lacks, which is the case that leaks a value
into a span attribute. It also pins that both lists are lowercase substring
markers, because both are matched with `part in lowered_key`.

## 4. Runtime cost — measured, no change justified

Measured in this sandbox (`python -X importtime`, `resource.getrusage`):

| Measurement | Result |
| --- | --- |
| `import main` | about 2 seconds, ~126 MB peak RSS |
| Optional heavy subsystems at import time | already lazy: `playwright`, `cairo`, `domain.publishing.canonical_pipeline`, `services.verification.runtime`, `anthropic`, `openai`, `torch`, `pandas`, `numpy` (the renderer entries that were on this list, `services.rendering.engine`, `services.card_renderer`, `core.render_queue`, no longer exist) |
| Eager Director modules | `services.content_engine`, `services.director.core` |
| Largest single deferrable block | `core.socket_server` → `socketio` → `engineio`/`aiohttp`/`redis.asyncio` |

Conclusion for Phase 3: the cheap, safe deferrals have already been made. The one
remaining large block is the socket.io transport, and deferring it changes a live
transport (websocket delivery), so it is not a speculative change to make. No
import was deferred in this phase. The numbers above are sandbox numbers and
rank contributors; they are not Render measurements.

## 5. What this phase deliberately did not do

- No Director module was deleted, moved or renamed.
- No authority decision was changed: admission is still not publish authority,
  and the worker still holds none.
- No route was unmounted and no flag was added.
- `council`, `organism` and `species` were not touched; the Phase 2 plan defers
  them until a runtime role is proven.

## 6. One real regression the Council retirement caused, and the fix

Moving governance from `council/` to `services/director/deliberation/` changed
what `organism/cognitive.py` imports:

```
- from council.orchestration.council_orchestrator import CouncilOrchestrator
+ from services.director.deliberation import (...)
```

`council` was a small leaf package. `services.director` is not: its
`__init__.py` re-exported the whole public surface, including
`from .api import create_app, director, ...`. Python executes a package
`__init__` before any submodule, so importing one deliberation module built the
FastAPI route table, the orchestration tree and, through
`domain/content/topic_selector.py`, PyYAML.

Measured, fresh interpreter, before and after:

| Import | Modules loaded | Loads `services.director.api` | Loads `yaml` |
| --- | --- | --- | --- |
| `import services.director.deliberation` (before) | 527 | yes | yes |
| `import services.director.deliberation` (after) | 413 | no | no |

The symptom was CI, not production: `synapse-boot-regression` installs only
pytest, pytest-asyncio, fastapi and httpx, then runs
`tests/test_action_kernel_inline_decision_gate.py`. That test reaches the Action
Kernel, which reaches `organism`, which now reached the Director API, which
imported `yaml`. The job failed with `ModuleNotFoundError: No module named
'yaml'` - a dependency the job never needed before.

Two fixes were available and only one is honest:

- Add `pyyaml` to the job's install list. It makes CI green while leaving a
  governance module importing the entire Director API, including FastAPI and
  every route.
- Make the package surface lazy. `services/director/__init__.py` now resolves
  `create_app`, `director`, `init_director`, `get_director` and
  `shutdown_director` through a module `__getattr__`, so the API is imported on
  first use and a submodule import costs only what the submodule needs.

The second was taken. It is contract-preserving: every name is still importable
from the package root, and `tests/test_import_reachability_audit.py` pins both
directions - a fresh interpreter must not leak `services.director.api`,
`domain.content.topic_selector` or `yaml`, and the four callables must still
resolve.

It also fixes a latent staleness bug that `main.py` had already worked around:
the eager re-export bound `director` to the `None` singleton at import time, so
`from services.director import director` returned a value that
`init_director()` never updated. The lazy attribute reads the live value; the
`main.py` docstring was corrected to say that the remaining hazard is a
module-level `from ... import director` capture, which is why `get_director()`
is still the right accessor.

Verified with the job's own dependency set in a throwaway venv: 15 tests pass and
no module needs PyYAML.


## 7. The second regression the Council retirement caused: dead event consumers

Retiring the Council renamed the decision event. The Director governance plane
publishes `governance.decided` (`core/synapses.py`, five emit sites, every
payload carrying `decision_id`, `action`, `approved`, `workspace_id`,
`correlation_id`). Two consumers were still keyed on the retired `council.decided`
and therefore received nothing:

| Consumer | Was | Now |
| --- | --- | --- |
| `core/autonomous_loop.py` routing table | `"council.decided": _handle_intelligent_decision` | `"governance.decided": _handle_intelligent_decision` |
| `api/organism_body_routes.py` mind projection | `MIND_EVENTS` and the decisions filter keyed on `council.decided` / `intelligent_decision` | both also accept `governance.decided`; the historical names stay for old rows |

Both consumers only observe: the loop counts and logs a decision, the projection
lists events. No approval, authority or publish state is derived from them, so
the migration cannot widen authority. The loop's payload contract is preserved -
`_handle_intelligent_decision` still quarantines a payload with no `action`, and
every `governance.decided` payload carries one.

`tests/test_director_governance_event_migration.py` pins the routing, the count,
the malformed-payload quarantine, the projection, and that no runtime module
outside the historical read surface mentions `council.decided` again.

Compatibility that is deliberately *not* migrated: `DecisionSource.GOVERNANCE`
still serialises as `"council"` (`core/decision_gate.py`) so persisted rows keep
one vocabulary, `core/policies/autonomy_policy.py` keeps `COUNCIL_APPROVAL` with
a `GOVERNANCE_APPROVAL` alias, and `council_decisions` stays a read-only data
source in `services/intelligence_brain_read_model.py`. Those are stored values
and table names, not live capabilities.

## 8. The third leg: Director → Swarm, stated precisely

The diagram in section 1 stops at the durable outbox row, which is the
publishing leg. The engineering leg is the worker wave, and it is worth naming
because it is where "the Director spawns agents" happens and where it is easiest
to assume authority that does not exist.

```
Director  ──POST /missions/{id}/orchestration/worker-wave──►  run_coordinated_wave
                                                                  │  colony claims
                                                                  ▼
                                                          run_spawned_wave
                                                                  │
                                              dispatch_gate (advisory vs executing)
                                                                  ▼
                                                     execute_agent → AdapterRegistry
```

What each layer is allowed to decide:

- **The route** accepts a bounded, workspace-scoped wave for one mission. It
  requires a dispatch context, refuses a reused idempotency key with a different
  agent set, and returns the persisted receipt on replay.
- **`run_coordinated_wave`** allocates work: dependency blockers, capability and
  engine matching, duplicate suppression, a concurrency cap, and expiring claims.
  It plans before it claims, so a capability gap returns `skill_gap_hold` with
  `accepted: false` and no adapter is called.
- **`run_spawned_wave`** executes the plan's dependency groups inside one budget
  and records `skill_step_id` / `skill_id` / `skill_version` per result. A step
  whose declared floor no longer fits is skipped as `wave_deadline_exhausted`,
  never truncated.
- **`dispatch_gate`** separates advisory from executing agents: an agent without
  a backing capability may analyse, review and recommend, but it may not execute
  and may not issue a blocking veto.

What none of these layers may do:

- No layer in this chain calls `execute_governed_publish`. The layer boundary
  test asserts exactly five modules reach it and none of them is in the Director.
  A publish the swarm proposes is still a hand-off that the Action Kernel owns.
- No agent is a verifier. WP-04 is unchanged: model output, peer review and
  council-style agreement are quality signals, never a PASS.
- The skill wave integration is behind `KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED`,
  default off, so the legacy no-plan path (120 s budget) still runs when the flag
  is unset. The skill-bound ceiling is 300 s and the effective budget is derived
  from the plan's critical path plus a 5 s margin.

Reproduce the pieces: `services/director/orchestration/worker_loop.py`
(`run_spawned_wave`), `orchestration/colony.py` (`run_coordinated_wave`),
`orchestration/dispatch_gate.py`, `orchestration/deadlines.py`, and
`tests/test_layer_boundaries.py` for the authority claims.

### Runtime cost, re-measured

`python -X importtime -c "import main"` in this sandbox on this head totals about
1.7 s, with the same rank order the section 4 table recorded: `api.v1`,
`core.socket_server` (socket.io, engine.io, aiohttp, redis.asyncio), `fastapi`
and `services.director.api` are the top contributors and none of them dominates.
Nothing new is deferrable without changing a live transport, so Phase 3 stays
closed on the same evidence rather than a new guess.
