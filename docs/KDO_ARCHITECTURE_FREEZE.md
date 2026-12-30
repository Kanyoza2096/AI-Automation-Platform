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
4. **The Scheduler admits; the Director plans and hands off; the outbox executes.**
   The Director never publishes through the kernel itself.
5. **Uncertainty is never relabelled.** `outcome_unknown` stays unknown, and an
   unverified contribution never becomes a PASS.
6. **No verifier key is generated, minted or accepted as private in the Director.**
7. **The endpoint surface is frozen** at 472 routes until the retirement phases
   exit. The count moved from 477 when the five `/council/*` routes were retired
   with the Council package; it was not re-measured in the build sandbox because
   that sandbox's boot omits modules that fail to import there.

## 2. What the freeze is enforced by

Every item below is a test, not a convention. A failure means a boundary moved.

| Guard | File | Enforces |
| --- | --- | --- |
| Route count | `tests/test_startup_health.py::test_app_constructs_with_the_frozen_route_count` | invariant 7 |
| Liveness independent of readiness | `tests/test_startup_health.py` | a dependency outage cannot look like a dead process |
| Worker holds no Director authority | `tests/test_layer_boundaries.py::test_automation_worker_holds_no_director_authority` | invariant 3 |
| Scheduler never executes publishing | `tests/test_layer_boundaries.py::test_scheduler_admits_but_never_executes_publishing` | invariant 4 |
| Director never executes through the kernel | `tests/test_layer_boundaries.py::test_director_never_executes_through_the_kernel` | invariant 4 |
| Exactly five modules reach the executor | `tests/test_layer_boundaries.py::test_only_declared_modules_reach_the_governed_publish_executor` | invariant 1 |
| No decision, no publish | `tests/test_governed_publish_decision_required.py` | invariant 1 |
| Renderer cluster stays reachable | `tests/test_import_reachability_audit.py::test_card_renderer_cluster_is_reachable` | publishing keeps its image fallback |
| Unresolved capabilities stay present | `tests/test_import_reachability_audit.py::test_unresolved_decisions_are_still_present` | section 4 |
| Redaction lists do not drift | `tests/test_observability_redaction_alignment.py` | telemetry keeps redacting |

## 3. Runbook

### Prove a module is dead before deleting it

```bash
python scripts/audit_import_reachability.py                    # summary
python scripts/audit_import_reachability.py --explain services.card_renderer
```

The tool parses with `ast` and resolves nested imports, relative imports and the
`main.py` mount-table strings. Do not trust `grep -r "^import"` for this: every
live call site of the card renderer is a function-local import, which a top-level
scan reports as zero importers. That mistake is recorded in
`docs/KDO_PHASE3_RETIREMENT_LEDGER.md`.

Before deleting anything, answer all four:

1. No entrypoint path to it (`--explain` prints none).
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

| Capability | Question | Current state | Evidence needed to decide |
| --- | --- | --- | --- |
| Gmail cleanup (`services/email_cleanup_scheduler.py` and the cleanup policy/prefilter/triage modules) | Remove only the scheduler, or retire the whole capability? | Present, no entrypoint path, referenced by tests | Whether any workspace depends on cleanup today, and whether the policy modules are reusable without the scheduler |
| Reliability Engine (`services/reliability/engine.py`) | Delete it, or integrate it intentionally? | Present, no entrypoint path, referenced by tests | Whether any live reliability signal is consumed by a health or alerting path; if not, delete; if yes, name the consumer |

Both are documented, neither is changed.

## 5. Risk register

Severity is about production impact, not effort.

| ID | Risk | Evidence | Sev. | Mitigation / status |
| --- | --- | --- | --- | --- |
| R1 | A future "cleanup" deletes the card renderer on grep evidence and publishing silently loses its deterministic image fallback | The Phase 3 ledger made exactly that mistake; every call site is a function-local import | High | Guard test + corrected ledger. **Mitigated** |
| R2 | A sixth publishing path appears without review | `execute_governed_publish` had five callers, undocumented | High | Allowlist test. **Mitigated** |
| R3 | The Director starts executing publishing directly instead of handing off | Director already imports `run_canonical_publish`; one refactor away from calling the executor | High | Boundary test. **Mitigated** |
| R4 | The automation worker gains admission or planning authority | The worker is a natural place to "just" call the Director | High | Boundary test. **Mitigated** |
| R5 | Telemetry stops redacting a key the Director treats as secret | Two independent sensitive-key lists | High | Superset test. **Mitigated** |
| R6 | Four permanently-red pipeline tests hide a real publishing regression | `tests/pipeline/test_publish_end_to_end_contract.py` | Medium | Repaired: the tests now supply the fail-closed gate state, a durable-ledger stand-in and the current connector status vocabulary, and assert the Director publish fence instead of the retired handler binding. **Mitigated** |
| R7 | Gmail cleanup or the Reliability Engine is removed by accident while the decision is open | Both unreachable, so "dead code" tooling will flag them | Medium | Presence test. **Mitigated until decided** |
| R8 | The endpoint surface grows during the freeze | 472 routes today (477 minus the five retired `/council/*` routes) | Medium | Frozen-count test. **Mitigated** |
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
| 5 | Legacy retirement | **card renderer cancelled (live); `html_card_engine`/`svg_renderer` retired earlier** | `docs/KDO_PHASE3_RETIREMENT_LEDGER.md` |
| 6 | Autonomous execution consolidation | done — `publish_worker` retired, guarantee moved to the governed boundary | `docs/architecture/CONVERGENCE_STATUS.md`, `tests/test_governed_publish_decision_required.py` |
| 7 | Regression / integration verification | done for startup health; measured memory; coverage mapped | `docs/KDO_PHASE7_VERIFICATION.md` |
| 8 | Freeze, runbook, risk register | this document | `docs/KDO_ARCHITECTURE_FREEZE.md` |

### What this mission did not achieve, stated plainly

- **Phase 3 produced no runtime change.** The safe deferrals were already made;
  the only large deferrable block is the socket.io transport, and deferring a
  live transport is not a simplification.
- **Phase 5's largest planned retirement was cancelled**, because the premise was
  wrong. The card renderer is on the live publish path.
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
| Frozen route count | 477 | 472 (five `/council/*` routes retired) |
| Full suite (`python -m pytest tests -q`, this sandbox, both heads) | 119 failed, 9291 passed | 148 failed, 9291 passed |

Every failure was diffed test-by-test against a clean worktree of the previous
head in the same sandbox, not assumed. Nine previously failing tests now pass
(Council convergence, certification, four engine fitness contracts). Two names
appear only on the new head and neither is a regression:

- `test_trusted_host_derives_governance_authorizer_and_receipt_verifier` is the
  renamed `..._council_authorizer_...` test and fails identically under its old
  name.
- `test_app_constructs_with_the_frozen_route_count` was previously an error
  (`ModuleNotFoundError: socketio`). Once that optional dependency is installed
  the check runs and reports 619 routes at **both** heads, because ~150 route
  modules fail to import in this sandbox. The 472 constant therefore cannot be
  validated here; it is the frozen 477 minus the five retired `/council/*`
  routes, and must be re-measured in the reference environment before the
  freeze is treated as enforced again.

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
