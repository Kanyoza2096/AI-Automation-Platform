# Phase 7 — Verification record

Everything in this document was executed in this sandbox on 2026-12-29 against
`feat/kdo-simplification-phase2`. Figures marked *measured* come from a command
that is quoted; nothing here is estimated.

Reproduce:

```bash
ENVIRONMENT=development ALLOWED_ORIGINS=http://localhost:12000 \
  python -m pytest -q tests/test_startup_health.py \
    tests/test_governed_publish_decision_required.py \
    tests/test_import_reachability_audit.py \
    tests/test_layer_boundaries.py \
    tests/test_observability_redaction_alignment.py \
    tests/test_automation_process_contract.py \
    tests/test_scheduled_post_autonomy_integration.py tests/pipeline/
```

Result of that command: **47 passed, 1 skipped, 4 failed** — the four failures are
the pre-existing baseline in section 4, not regressions (section 4 proves it).

## 1. Coverage map for the areas Phase 7 names

| Area | Existing coverage | Verdict |
| --- | --- | --- |
| Scheduled publishing | `tests/test_scheduled_post_autonomy_integration.py` — scheduler → inbox → handoff → outbox, lease, tamper quarantine, tampered identity, idempotent intake | covered, no new test |
| Manual / operator publishing | `tests/test_governed_publish_decision_required.py` (new) — the governed boundary refuses without a decision whatever the `source`; `tests/pipeline/test_publish_end_to_end_contract.py` — bounded decision for a scheduled trigger | covered for the authority property |
| Tenant isolation | `tests/test_v82_tenant_workspace_isolation.py`, `tests/test_director_tenant_scope_api.py`, `tests/test_director_mcp_tenant_binding.py`, `tests/test_c68_multi_tenant_adversarial_certification.py` | covered, no new test |
| Worker restart / cancel / recovery | `tests/test_automation_process_contract.py` — missing database degrades instead of exiting, a dead loop is restarted, supervisor returns promptly when stopping, drainer always runs, drain cancels loops that outlive the budget | covered, no new test |
| Startup health | `tests/test_startup_health.py` (new) | gap closed |
| Combined-process memory / boot | measured here, section 3 | measured |

The new tests exist only where the table shows a gap. Duplicating the covered
areas would add maintenance cost without adding evidence.

## 2. New tests in this phase

`tests/test_startup_health.py` builds the real application with `create_app()`
and calls the health routes **without** running the lifespan, which is exactly
the "process up, boot not finished" state:

- `/health/live` returns 200 with `status: alive` while nothing is booted;
- `/health/ready` returns 503 with `status: not_ready` and a reason;
- the two probes disagree by design, so a dependency outage cannot be mistaken
  for a dead process (which would restart it in a crash loop);
- the endpoint surface is pinned at the frozen route count. That count is a
  freeze decision: changing it means updating
  `docs/KDO_ARCHITECTURE_FREEZE.md` and the constant together.

## 3. Combined-process measurements (measured)

Method: boot both processes in this sandbox, then read
`/proc/<pid>/smaps_rollup` (`Pss`) and `/proc/<pid>/status` (`VmHWM`).

```bash
ENVIRONMENT=development python -m workers.automation_worker &
ENVIRONMENT=development ALLOWED_ORIGINS=http://localhost:12000 \
  python -m uvicorn main:app --host 127.0.0.1 --port 12000 &
```

| Process | PSS | Peak RSS (`VmHWM`) |
| --- | --- | --- |
| Web (`uvicorn main:app`) | 161 MiB | 171 MiB |
| Automation worker (`workers.automation_worker`) | 36 MiB | 45 MiB |
| **Combined** | **197 MiB** | — |

Against the 512 MiB single-service budget that leaves **315 MiB** of headroom.

Honest caveats:

- The automation worker here idled degraded because `SUPABASE_URL` and
  `SUPABASE_SERVICE_ROLE_KEY` are unset, so 36 MiB is a **floor**, not a worst
  case. The worst case measured previously in this repository is 67.6 MiB
  (`docs/AUTOMATION_PROCESS_TOPOLOGY.md`).
- These are sandbox numbers. They rank contributors and prove the two-process
  topology fits the budget; they are not a Render measurement.
- Boot to `/health/live` = 200 took 7 seconds wall clock in this sandbox, with
  `import main` alone about 2 seconds.
- Startup logged `failed_job_sweep_service_role_client_unavailable` and still
  completed: a missing database degrades a subsystem, it does not prevent the
  process from serving liveness. That is the behaviour
  `tests/test_automation_process_contract.py::test_missing_database_degrades_instead_of_exiting`
  and the new startup test pin.
- `/health/ready` returned 503 with `reason: "Boot in progress"` when called
  without the lifespan, which is the honest answer, not a fault.

## 4. Known pre-existing baseline failures (not regressions)

`tests/pipeline/test_publish_end_to_end_contract.py` has four failing tests.
They fail identically at `HEAD~3` (the commit before this session's work), which
was verified by checking that commit out in a separate worktree and running the
same file there: **4 failed, 5 passed**, the same four.

| Test | Failure | Cause |
| --- | --- | --- |
| `test_publish_step_creates_bounded_decision_for_scheduled_trigger` | `StepFailure: Publishing blocked because content review did not approve` | The publish step gained a content-review gate after this test was written; the test does not supply an approved review |
| `test_director_automated_content_crosses_action_kernel_before_publish` | `KeyError: 'publish_scheduled_content'` | v71.6.4 deliberately unbound that handler from the Director ("NOT bound to the Director", `services/director_bindings.py`), so the key is gone by design |
| `test_director_automated_content_fails_closed_without_workspace` | same `KeyError` | same |
| `test_connector_receives_brand_for_tenant_specific_facebook_credentials` | `assert 'uncertain' == 'ok'` | `_connector_execute` now reports `uncertain` for this path instead of `ok` |

Why they were not "fixed" in this phase:

1. Rewriting them means deciding what the current behaviour *should* be. Two are
   stale relative to deliberate governance changes (a content-review gate, a
   Director fence), and the third is a change in outcome classification that
   touches the "never relabel uncertainty as success" invariant. Guessing at any
   of those inside a simplification branch would weaken a governance test to
   make CI green, which is the opposite of the mission.
2. They are not in the CI job set, so they do not block the branch.
3. The correct fix is owned by the change that introduced each behaviour. The
   recommendation is one follow-up PR that converts the two `KeyError` tests into
   explicit assertions that the Director cannot reach that handler, and traces
   the `uncertain` classification before changing that assertion.

Also pre-existing and unrelated: `tests/test_staging_e2e_publish.py::test_trend_bridge_fails_closed_without_workspace`
fails because `services.trend_publish_bridge` no longer exists.

## 5. What is still not verified

- No scheduled or manual publish was executed against a live provider. Every
  publishing assertion here is a contract or a mocked boundary, which is what a
  sandbox without provider credentials can honestly prove.
- No Render deployment, restart or production setting was touched.
- Migration-driven behaviour (colony claims, skill tables) was not exercised,
  because that needs the PostgreSQL test fixtures, not this sandbox's default
  run.
