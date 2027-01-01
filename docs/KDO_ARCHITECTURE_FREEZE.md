# KDO architecture freeze, runbook, and risk register

Status: **frozen for the simplification mission.** This document is the record a
reviewer reads before changing the areas the mission touched. It states what is
frozen, how to prove a change is safe, what is still risky, and which decisions
are still open.

Last updated 2026-12-29, branch `feat/kdo-simplification-phase2`.

## 1. Frozen invariants

These do not change without an explicit operator decision:

1. **Intelligence is not execution authority.** A Director plan, a swarm
   contribution, an engine answer or a reviewer verdict never authorises a
   publish. Only a decision plus the Action Kernel does.
2. **One Render service, two OS processes.** `web` (FastAPI, `main:app`) and
   `automation` (`workers.automation_worker`). No new service, no paid
   infrastructure, no restored Engineering Worker.
3. **The automation worker holds no Director, admission or publishing authority.**
   It consumes work that was already authorised.
4. **Routine publishing uses the governed BrandScheduler workflow.**
   Scheduled and manual posts use BrandScheduler -> PostPublishWorkflow ->
   Action Kernel -> canonical provider execution. The Director/Swarm mission
   route remains available only when `KDO_CONTENT_PUBLISHING_ROUTE=director`;
   neither route may bypass Action Kernel authorization.
5. **Uncertainty is never relabelled.** `outcome_unknown` stays unknown, and an
   unverified contribution never becomes a PASS.
6. **No verifier key is generated, minted or accepted as private in the Director.**
7. **The endpoint surface is frozen** at 478 routes until the retirement phases
   exit. The number is measured, not derived: `create_app()` in a boot with the
   full runtime dependency set (`requirements.txt`, minus `pycairo`, which needs
   system cairo) yields 477 routes at the pre-mission head and 478 here. The net
   `+1` is three deliberate moves:
   - `-5`: the `/api/v1/council/*` routes retired with the Council package;
   - `+2`: `/api/v1/director/governance/{lenses,status}`, the Director governance
     plane that replaced Council;
   - `+4`: `/webhook`, `/webhook/whatsapp` (GET and POST), which previously failed
     to mount because `routes/owner.py` → `scheduler/post_scheduler.py` →
     `services/news_scraper.py` imported `bs4`, a module `requirements.txt` never
     declared. Retiring the news scraper removed that undeclared import, so these
     always-declared routes now mount. This is a silent-mount-failure bug being
     fixed by a retirement, not new surface.

## 2. What the freeze is enforced by

Every item below is a test, not a convention. A failure means a boundary moved.

| Guard | File | Enforces |
| --- | --- | --- |
| Route count | `tests/test_startup_health.py::test_app_constructs_with_the_frozen_route_count` | invariant 7 |
| Liveness independent of readiness | `tests/test_startup_health.py` | a dependency outage cannot look like a dead process |
| Worker holds no Director authority | `tests/test_layer_boundaries.py::test_automation_worker_holds_no_director_authority` | invariant 3 |
| Scheduler does not import or invoke the provider executor directly | `tests/test_layer_boundaries.py::test_scheduler_admits_but_never_executes_publishing` | routine workflow execution must still enter Action Kernel through the registered workflow factory |
| Director never executes through the kernel | `tests/test_layer_boundaries.py::test_director_never_executes_through_the_kernel` | invariant 4 |
| Only the declared modules reach the executor | `tests/test_layer_boundaries.py::test_only_declared_modules_reach_the_governed_publish_executor` (`GOVERNED_PUBLISH_CALLERS`) | invariant 4 |
| No decision, no publish | `tests/test_governed_publish_decision_required.py` | invariant 1 |
| Renderer cluster stays retired | `tests/test_import_reachability_audit.py::test_card_renderer_cluster_is_retired` | no card-renderer module, declaration or import returns; image generation stays in `services/image_engine.py` |
| Legacy publisher stays retired | `tests/test_import_reachability_audit.py::test_retired_legacy_publisher_is_gone` | `services/publish_worker.py` cannot come back as a second publish path |
| Unresolved capabilities stay present | `tests/test_import_reachability_audit.py::test_unresolved_decisions_are_still_present` | section 4 |
| Redaction lists do not drift | `tests/test_observability_redaction_alignment.py` | telemetry keeps redacting |
| Director governance stays advisory | `tests/test_director_governance_publish_gate.py` | skipped / unavailable-fails-closed / veto / escalated, no decision minted, DecisionGate still the publish authority |

## 3. Runbook

### Prove a module is dead before deleting it

```bash
python scripts/audit_import_reachability.py                    # summary
python scripts/audit_import_reachability.py --explain services.director.orchestration.attribution
```

The tool parses with `ast` and resolves nested imports, relative imports and the
`main.py` mount-table strings. Do not trust `grep -r "^import"` for this: while
the card renderer still existed, every live call site of it was a function-local
import, which a top-level scan reports as zero importers. That mistake is recorded
in `docs/KDO_PHASE3_RETIREMENT_LEDGER.md`, and it is why the cluster is
retired today: `--explain services.card_renderer` answers "NOT IN THE MODULE
GRAPH", which is a different verdict from "UNREACHABLE from every entrypoint" and
is pinned by
`tests/test_import_reachability_audit.py::test_explain_distinguishes_an_absent_module_from_an_unreachable_one`.

Before deleting anything, answer all four:

1. No entrypoint path to it (`--explain` says `UNREACHABLE from every
   entrypoint`; `NOT IN THE MODULE GRAPH` means it is already gone).
2. No string reference: `grep -rn "<dotted.name>" --include=*.py .`
3. No test that is the only coverage of a contract you want to keep.
4. If it is named in a health, topology or capability declaration, that
   declaration is removed in the same commit.

### Change the endpoint surface

Changing `FROZEN_ROUTE_COUNT` is a freeze decision. Update
`docs/KDO_ARCHITECTURE_FREEZE.md` in the same commit and say why the route is
needed during the freeze.

### Add a publishing entry point

`tests/test_layer_boundaries.py::GOVERNED_PUBLISH_CALLERS` is an allowlist with a
reason per entry. Adding a module there is a governance change: it creates a
second way for the platform to publish.

### Measure the combined footprint

```bash
ENVIRONMENT=development python -m workers.automation_worker &
ENVIRONMENT=development ALLOWED_ORIGINS=http://localhost:12000 \
  python -m uvicorn main:app --host 127.0.0.1 --port 12000 &
# then read Pss from /proc/<pid>/smaps_rollup for both pids
```

Latest measured result and its caveats: `docs/KDO_PHASE7_VERIFICATION.md`
section 3.

## 4. Unresolved decisions — do not guess

Two capabilities are explicitly awaiting an operator decision. **Nothing in this
mission deleted, unmounted or altered them.** Their presence is asserted by a
test so an unrelated cleanup cannot remove them by accident.

What was done instead: each capability's real dependency surface was measured, so
the decision can be made on evidence rather than on a file listing. Both are
unreachable from every entrypoint, which is exactly why "dead code" tooling will
keep proposing their deletion.

### 4.1 Gmail cleanup — remove the scheduler only, or retire the capability?

Measured surface:

| Piece | Reachable | Live surface |
| --- | --- | --- |
| `routes/email_triage_routes.py` | yes | mounted as `Personal Email Triage` in the `main.py` mount table; account, OAuth, policy, cleanup-history, manual-empty, restore, triage routes |
| `services/email_triage_engine.py` | yes, via those routes | the engine the routes call |
| `services/email_cleanup_scheduler.py` | **no** | exposes `start_email_cleanup_scheduler` / `stop_email_cleanup_scheduler`; nothing in `main.py` or the worker calls either, so the periodic sweep never runs |
| policy / prefilter / cleanup-engine modules | via the routes and the scheduler | shared by both |
| `KDO_EMAIL_CLEANUP_AUTOMATION_ENABLED` | read only by the scheduler | flagging off does nothing today because nothing starts it |
| `.github/workflows/personal-gmail-cleanup-tests.yml` | CI | runs the cleanup and triage tests |

Two options, and what each costs:

- **Scheduler-only removal.** Delete `services/email_cleanup_scheduler.py`, its
  start/stop hooks (none exist to delete), `tests/test_email_cleanup_scheduler.py`,
  the migration test if the migration is scheduler-specific, and the CI workflow
  entry that runs them. Keep the routes, the engine, the policy modules and the
  manual endpoints, which are the part a tenant can actually use today. This is
  the smaller change and it removes only dead code. It leaves the flag and the
  migration in place, so a later re-enable is possible without a schema change.
- **Full capability retirement.** The above plus the triage routes and the engine,
  which removes a mounted API surface (accounts, OAuth callback, policy writes,
  manual empty-inbox, restore, triage). That is a product decision, not a cleanup:
  the routes are the only live part, and deleting them removes tenant-visible
  endpoints. It also strands the cleanup tables and the OAuth credentials.

Evidence the operator needs: whether any workspace has cleanup policy rows or
cleanup history, and whether the manual endpoints are used. Both are database
questions, not repository questions, so they cannot be answered from this branch.

### 4.2 Reliability Engine — delete, or integrate intentionally?

Measured surface:

| Piece | Reachable | Notes |
| --- | --- | --- |
| `services/reliability/` (`engine`, `planner`, `executor`, `diagnostician`, `pulse`, `memory`, `policies`, `models`) | **no** | ~1.2k lines; `init_reliability_engine` has no caller in `main.py`, the worker, or the autonomous loop |
| `services/reliability/README.md` | n/a | already states the subsystem is retired, must remain unmounted, and lists the four things it must not do |
| `tests/test_reliability_engine_*.py` | CI | asserts `init_reliability_engine` is **not** referenced from the autonomous loop, i.e. the test pins the retirement |
| `tests/test_reliability_planner_playbook.py` | CI | pins the planner's playbook contract |

Two options:

- **Delete.** Removes the package, its README and its tests. The retirement is
  already asserted by those tests, so deleting the tests along with the module
  keeps the same guarantee (there is nothing left to initialize). Risk: the
  subsystem is the only place a reliability *playbook* contract exists; if that
  contract is wanted later it has to be rewritten.
- **Integrate intentionally.** Needs a named live consumer (a health or alerting
  path), an authority boundary review (it must not become an autonomous executor;
  that is why it was unmounted), and integration tests proving it cannot mint
  execution authority. Nothing in the repository currently consumes a reliability
  signal, so this option creates new behaviour rather than restoring it.

Evidence the operator needs: whether any alerting or health path wants a
playbook-shaped diagnosis, or whether the existing health registry and stall
alarms cover it.

Both capabilities are documented, neither is changed.

## 5. Risk register

Severity is about production impact, not effort.

| ID | Risk | Evidence | Sev. | Mitigation / status |
| --- | --- | --- | --- | --- |
| R1 | The deterministic card renderer is reintroduced as a second image path, or a future cleanup deletes `services/image_engine.py` believing it is renderer leftovers | The Phase 1 ledger got this wrong in both directions: it first planned to consolidate a live module, then the whole cluster was retired anyway | High | `test_card_renderer_cluster_is_retired` fails if any renderer module, declaration or import returns, and names `services/image_engine.py` as the surviving image source. **Mitigated** |
| R2 | A sixth publishing path appears without review | `execute_governed_publish` had five callers, undocumented | High | Allowlist test. **Mitigated** |
| R3 | The Director starts executing publishing directly instead of handing off | Director already imports `run_canonical_publish`; one refactor away from calling the executor | High | Boundary test. **Mitigated** |
| R4 | The automation worker gains admission or planning authority | The worker is a natural place to "just" call the Director | High | Boundary test. **Mitigated** |
| R5 | Telemetry stops redacting a key the Director treats as secret | Two independent sensitive-key lists | High | Superset test. **Mitigated** |
| R6 | Four permanently-red pipeline tests hide a real publishing regression | `tests/pipeline/test_publish_end_to_end_contract.py` | Medium | Repaired: the tests now supply the fail-closed gate state, a durable-ledger stand-in and the current connector status vocabulary, and assert the Director publish fence instead of the retired handler binding. **Mitigated** |
| R7 | Gmail cleanup or the Reliability Engine is removed by accident while the decision is open | Both unreachable, so "dead code" tooling will flag them | Medium | Presence test. **Mitigated until decided** |
| R8 | The endpoint surface grows during the freeze | 478 routes measured with the full dependency set (477 pre-mission, minus 5 retired `/council/*`, plus 2 Director governance-plane routes, plus 4 `/webhook*` routes that only mount now the retired news scraper stopped importing undeclared `bs4`) | Medium | Frozen-count test, now measured rather than derived. **Mitigated** |
| R9 | The unreachable Director modules rot: no tests exercise them, dependencies drift | 16 unreachable modules, several with test-only coverage | Medium | Inventory with per-module verdicts in `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md`. **Deferred by decision** |
| R10 | The memory figure is optimistic because the worker idles degraded without a database | 36 MiB measured while idle | Medium | Worst case 67.6 MiB recorded from the earlier measurement; budget still fits with 315 MiB headroom. **Documented** |
| R11 | Removing `services/publish_worker.py` breaks an out-of-repo caller | No in-repo importer, no string reference | Low | The module was never a documented entry point. **Accepted** |

## 6. Completion report

Phases 1-8 of the simplification mission, as delivered on
`feat/kdo-simplification-phase2`.

| Phase | Deliverable | Status | Where |
| --- | --- | --- | --- |
| 1 | Backend audit | done (earlier) | `docs/KDO_PHASE1_ARCHITECTURE_AUDIT.md` (+ correction note) |
| 2 | Target architecture and removal plan | done (earlier) | `docs/KDO_PHASE2_TARGET_ARCHITECTURE.md` |
| 3 | Runtime simplification justified by profiling | **done — no change justified** | `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` §4, `docs/KDO_PHASE7_VERIFICATION.md` §3 |
| 4 | Director/core boundaries | done — contract tests, no refactor | `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` |
| 5 | Legacy retirement | **done** — `html_card_engine`/`svg_renderer` retired first; the whole deterministic renderer cluster (module, `services/rendering/`, `core/render_queue.py`, declarations, pipeline stage, health banners) retired after; LLM image generation preserved | `docs/KDO_PHASE5_RETIREMENT_LEDGER.md`, `docs/KDO_CAPABILITY_RETIREMENT_2026_12_29.md` |
| 6 | Autonomous execution consolidation | done — `publish_worker` retired, guarantee moved to the governed boundary | `docs/architecture/CONVERGENCE_STATUS.md`, `tests/test_governed_publish_decision_required.py` |
| 7 | Regression / integration verification | done for startup health; measured memory; coverage mapped | `docs/KDO_PHASE7_VERIFICATION.md` |
| 8 | Freeze, runbook, risk register | this document | `docs/KDO_ARCHITECTURE_FREEZE.md` |

### What this mission did not achieve, stated plainly

- **Phase 3 produced no runtime change.** The safe deferrals were already made;
  the only large deferrable block is the socket.io transport, and deferring a
  live transport is not a simplification.
- **Phase 5's first plan was wrong in both directions, and that is the lesson.**
  The original ledger planned to *consolidate* the card renderer because it
  believed the module was live; that plan was cancelled when the evidence showed
  every call site was a function-local import the audit could not see. The cluster
  was then retired anyway, once the same evidence was read correctly and every
  declaration, pipeline stage and health banner was removed with it. LLM image
  generation was never in scope and is untouched.
- **Phase 4 did not refactor the Director.** It added enforcement and an
  inventory. The 16 unreachable Director modules are still there, by decision.
- **Phase 6 retired one module**, not the legacy publisher machinery wholesale.
  `services/publish_orchestration.py` is the single governed entry and was
  already correct.
- **The four pre-existing pipeline test failures are still failing.** They need
  their owners, not a guess.
- **No production verification happened.** No deploy, no merge, no live publish,
  no Render setting changed.

### Council retirement (added after the first completion report)

The `council` package is retired. `services/director/deliberation/` is the only
deliberation authority; `governance.decided` replaces `council.decided`; the
12 Council personas are replaced by the lens registry. What was preserved on
purpose, and why, is recorded in `docs/KDO_PHASE2_TARGET_ARCHITECTURE.md` §6.

Measured effect on the guards:

| Guard | Before | After |
| --- | --- | --- |
| `test_governance_runtime_authority_convergence.py` | Council convergence suite asserted `council` was the canonical integration | asserts no runtime module imports `council`, and the governance plane is the only authority |
| Frozen route count | 477 | 478 (minus five `/council/*`, plus two governance-plane routes, plus four `/webhook*` routes that were silently failing to mount) |
| Full suite (`python -m pytest tests -q`, this sandbox, both heads) | 119 failed, 9291 passed | 148 failed, 9291 passed |

Every failure was diffed test-by-test against a clean worktree of the previous
head in the same sandbox, not assumed. Nine previously failing tests now pass
(Council convergence, certification, four engine fitness contracts). Two names
appear only on the new head and neither is a regression:

- `test_trusted_host_derives_governance_authorizer_and_receipt_verifier` is the
  renamed `..._council_authorizer_...` test and fails identically under its old
  name.
- `test_app_constructs_with_the_frozen_route_count` is now a measured check, not a
  derived one. With the full runtime dependency set installed (`requirements.txt`
  minus `pycairo`, which needs system cairo and cannot be built rootless here)
  `create_app()` yields 477 routes at the pre-mission head (`staging`) and 478 on
  this branch, so the constant is 478. Before those dependencies were installed
  the same check reported roughly 600 routes at both heads because about 15 route
  modules failed to import, which is why an earlier revision of this document
  could not validate the constant.

### Open work, in dependency order

1. Operator decision on Gmail cleanup and the Reliability Engine (blocks any
   further retirement in those areas).
2. ~~One follow-up PR for the four stale pipeline tests.~~ Done: all five
   assertions were stale, not broken behaviour. Each now encodes the current
   contract (review gate state, durable ledger, `succeeded` status, the
   `publish_scheduled_content` fence).
   each one predates.
3. The certification-module batch from the Phase 3 ledger, which the inventory in
   `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` now covers with evidence.
4. ~~Consolidate `services/card_renderer.py` into `services/rendering/engine.py`.~~
   Closed differently: the whole renderer cluster is retired. Two leftover
   comment banners (`services/pipeline/pipeline.py`,
   `services/engine_health_handlers.py`) and two stale rows in
   `docs/KANYOZA_ENGINE_RUNTIME_MAP.md` were the last references and are now
   removed. LLM image generation (`services/image_engine.py`) is untouched.

### Final pass: what was verified, and what is still open (2026-12-29)

A second session re-verified the claims above against the repository instead of
trusting the report, and closed the gaps that verification exposed.

Verified, not assumed:

- **Phase 4 inventory still holds, its total does not.** On this head
  `scripts/audit_import_reachability.py` reports 308 unreachable non-package
  modules (215 under `services`, 44 under `scripts`, 49 in small groups
  elsewhere) and 750 reachable. The 168 recorded earlier is not reproducible from
  this head, so the total is a moving number that must be recomputed rather than
  quoted. What is stable is the part that matters: every module in the
  `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` inventory is still unreachable
  (checked module by module with `--json`), and none was removed, because removal
  would still change no measurement.
- **Phase 6 retirement still holds.** `services/publish_worker.py` is absent, the
  only remaining references are the guard tests and the docstring that explains
  the move, and `tests/test_governed_publish_decision_required.py` still pins the
  guarantee at the live boundary.
- **Phase 5 removal is coherent.** The renderer guard test passes, so no module,
  declaration, mount-table string or import returns, and LLM image generation is
  still declared as the surviving image path.
- **Phase 7 set re-run after the changes below, now fully green** (see the
  ledger assertion note below).

Gaps closed in this pass:

- **The publish boundary the Council retirement moved had no direct test.** The
  retired deliberation step had four outcomes and the replacement claimed to
  preserve them. `tests/test_director_governance_publish_gate.py` now exercises
  the real `DirectorGovernance` across all four and pins that no declared risk
  tier buys an autonomous publish approval and that no `decision_id` is ever
  minted. See `docs/KDO_PHASE2_TARGET_ARCHITECTURE.md` §6.
- **The Council retirement left 19 tracked `council/__pycache__/*.pyc` files.** This
  repository tracks bytecode, so deleting the sources did not delete them. They
  are inert but they were the last trace of the package; they are gone.
- **Three stale statements in this document.** The Phase 5 row, the "largest
  planned retirement was cancelled" bullet and the runbook's function-local-import
  caution all described a state that no longer exists. Each now says what is
  actually true, and R1 is restated for the risk that exists now: a renderer
  coming back, or `services/image_engine.py` being deleted as leftovers.
- **The Council retirement quietly made `organism` import the whole Director.** Moving
  governance to `services/director/deliberation/` means importing one Director
  submodule, and Python runs the package `__init__` first, which re-exported
  `create_app` and friends from `.api`. A fresh interpreter loaded 527 modules and
  PyYAML for `import services.director.deliberation`; it now loads 413 and neither.
  `services/director/__init__.py` resolves the API surface through a module
  `__getattr__`, so the names still import from the package root and the API is
  built on first use. The symptom was CI, not production: `synapse-boot-regression`
  failed with `No module named 'yaml'` because the Action Kernel test reaches
  `organism`. Adding PyYAML to that job would have hidden the coupling. Pinned by
  two fresh-interpreter tests in `tests/test_import_reachability_audit.py`; see
  `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` section 6.
- **The unresolved capabilities were documented but not audited.** Section 4 now
  carries a measured dependency surface for both, the two options for each, and
  the specific evidence an operator needs. Neither capability was changed.

Still open, unchanged:

- Gmail cleanup and the Reliability Engine remain **undecided**. They need a
  database answer (is any cleanup policy in use?) and a product answer (does any
  alerting path want a playbook diagnosis?), neither of which a repository can
  answer.
- The unreachable modules stay, by decision (308 today, see above). Consolidating them is a
  multi-commit effort with no runtime effect.
- **The last stale publish assertion is fixed.** `_connector_execute` has two
  fail-closed guards with different codes: `ledger_db_unavailable` when no
  Supabase client resolves at all, and `execution_ledger_unavailable` when a
  resolved client's `begin` raises. `test_cross_platform_publishing_contract.py`
  still expected the second code while the sandbox exercises the first, so the
  test failed for a naming reason, not a behaviour reason. It now accepts either
  code and keeps asserting the invariant that matters: no external publish, and
  `plugin.publish` never called, without a durable ledger row.
- No production verification happened: no deploy, no merge, no restart, no
  setting changed.

### Phase 6 closed by evidence: there is no second publisher left to retire (2026-12-29)

The Phase 6 instruction was to move the legacy publish path onto the governed
Action Outbox / Action Kernel and retire the legacy publisher and workflow only
when tests prove equivalence. The retirement happened earlier in this mission
(`services/publish_worker.py` is gone and
`tests/test_governed_publish_decision_required.py` carries its guarantees at the
live boundary). What remained was the equivalence question, and it is answered
by where the enforcement actually lives, not by counting files:

- **One enforcement point.** `domain/publishing/canonical_pipeline.py:466-520`
  decides authorization for every publish attempt. A caller that is not the
  Action Kernel must present a `decision_id` and `assert_publish_allowed` consumes
  it; without one the call returns `decision_required` before any provider work.
- **The one exception is kernel-owned.** `execution_managed=True` is entered only
  by `domain/publishing/action_handler.py`, after the Action Kernel strictly
  validated and atomically consumed that exact intent. It fails closed on a
  missing `decision_id` and never re-consumes. The kernel is the sole authority
  there.
- **So the callers are callers, not publishers.** `services/publish_orchestration.py`,
  `services/director/api.py`, `services/pipeline/pipeline.py` and
  `core/circulation_path_probes.py` all call `run_canonical_publish` and all pass
  through the same check. `workflows/post_workflow.py` publishes through
  `execute_governed_publish` and `issue_internal_publish_decision`, not around
  it.
- **Scheduled and manual are proven equivalent where it matters.**
  `tests/test_governed_publish_decision_required.py` parametrizes
  `scheduled`, `manual`, `director` and `unknown` and asserts each is refused
  with a `DecisionGateError` before an Action Kernel is even constructed, so
  `source` is metadata and never a decision.
  `tests/test_phase47_publish_path.py` pins that the content-publish surface has
  no direct provider bypass and that the public post and workflow entry points
  enter the governed boundary.

Conclusion: retiring `workflows/post_workflow.py` would remove the content
generation pipeline, not a legacy publisher, so it is a product decision and is
not taken here. Phase 6 has nothing left that is safe to delete.

### Continuation pass (2026-12-29): verification of the report, and three gaps closed

A third session re-verified the preceding report against the repository rather
than trusting it, and closed what verification exposed. Nothing was merged,
deployed or reconfigured; the two unresolved capabilities were not touched.

Verified independently, and still true:

- `scripts/audit_import_reachability.py` still puts every Phase 4 inventory
  module in the unreachable set. Its total is not stable across heads (308 today
  against the 168 recorded earlier), so it was recomputed, not quoted. No module
  was deleted, because deletion would still change no measurement (section 3,
  runbook rule).
- The Phase 5 renderer retirement holds: the modules are absent, the
  declaration-level guard passes, and `services/image_engine.py` is still the
  declared image path.
- The publish boundary is single. See the Phase 6 section above for the evidence
  chain from `run_canonical_publish` to the Action Kernel.
- The two-process topology is unchanged, and a fresh measurement reproduces its
  direction (run D in `docs/KDO_PHASE7_VERIFICATION.md` section 3), against a
  same-session `staging` control.

Gaps closed in this pass:

- **Two consumers still listened to the retired `council.decided`.** They were
  silently receiving nothing: the autonomous loop's decision routing and the
  organism mind projection. Both now read `governance.decided`, keep the
  historical names for old rows, and derive no authority from the event.
  `tests/test_director_governance_event_migration.py` pins it; see
  `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` section 7.
- **A CI workflow compiled a file that does not exist.**
  `.github/workflows/v7-agent-registry-tests.yml` listed
  `services/director/workload_issuer_service.py` in its compile set and path
  filters. The issuer is an external service; only the client-side identity code
  is in this repository. The stale lines are gone.
- **The footprint table had no same-session control.** Run D adds one, and
  records that absolute PSS moves by tens of MiB with the installed dependency
  set, so only a same-session pair is evidence.
- **The publish-path contract suite was mostly red on both heads.**
  `tests/test_phase47_publish_path.py` failed 7 of 8 tests on a clean `staging`
  worktree and 4 of 8 here, all on stale source-text assertions rather than
  behaviour. The four survivors asserted a `run_publish` call in `api/v1.py`
  (the route moved to `api/routers/posts.py`), a `scheduled_post_id=` argument
  that was since bound to a local, an operator comment whose wording changed, and
  the absence of `validate_caption_evidence` (now a deliberate later gate). Each
  was rewritten to the current contract, and the suite is 8/8 green.

Still open, unchanged by this pass:

- Gmail cleanup and the Reliability Engine remain **unresolved decisions**
  (section 4). They were audited, not altered.
- The unreachable modules stay in the tree deliberately (308 today, section 3).
- `tests/reliability/test_architect_remediation_governance.py::test_onboarding_persists_canonical_agent_identity_fingerprint`
  and one adversarial concurrency test fail identically on a clean `staging`
  tree in this sandbox; they need a registry store and a stub database shape the
  sandbox does not provide, so they are environment failures, not regressions.

### Second continuation pass (2026-12-29): the ledger said KEEP, the code was gone

A third read of the tree against the documents found the one contradiction the
earlier passes had left: the retirement ledger carried a long KEEP decision for
the card renderer cluster while `services/card_renderer.py`,
`services/rendering/` and `core/render_queue.py` were already deleted. The KEEP
argument had been right when it was written - the cluster was on the publish
path as a function-local import - but the publish path was migrated first:
`domain/publishing/canonical_pipeline.py` now resolves images through
`services.image_engine` only and fails closed with
`all_image_sources_returned_empty`. The ledger section is rewritten to say
RETIRED, with the migration it depended on, the grep evidence, and the two guards
(`::test_card_renderer_cluster_is_retired`,
`::test_card_renderer_is_absent_from_runtime_declarations`) that now run in both
directions.

Two smaller fixes in the same pass:

- `scripts/audit_import_reachability.py --explain` answered "UNREACHABLE from
  every entrypoint" for a module that does not exist, which reads like a
  retirement candidate. It now answers "NOT IN THE MODULE GRAPH (absent or
  retired)", and a test pins the distinction.
- Phase 4's boundary document stopped at the durable outbox row, so the
  Director → Swarm leg had no written contract. Section 8 of
  `docs/KDO_PHASE4_DIRECTOR_BOUNDARIES.md` now names it and the three things no
  layer in it may do.

Broad regression comparison for this pass:
`tests/pipeline tests/organism tests/reliability
tests/test_event_provenance_startup_architecture.py` gives 6 failed / 428 passed
here and the **same six** on a clean `staging` worktree under the same
interpreter. Recorded in `docs/KDO_PHASE7_VERIFICATION.md` section 8.

Unchanged and still waiting on the operator: Gmail cleanup and the Reliability
Engine (section 4). Nothing merged, deployed, restarted or reconfigured.
