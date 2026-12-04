# KDO Director Regression Triage — 2026-12-04

Scope: the seven Director failures and the `TestClient` telemetry `TypeError` seen on
staging CI. Baseline under test is `origin/staging` at `716c49a`
(`716c49ab68de0e67cff6aa4ce4a00a5bbd9df37b`). Candidate fix is
[PR #530](https://github.com/Kanyoza2096/AI-Automation-Platform/pull/530),
head `89d99f7` (`89d99f79b0fc957316334782725f4e9ed605ce0b`).

## Verdict

All seven failures are stale test fixtures asserting an older contract. They are not
production regressions. PR #530 fixes all seven and pins the test HTTP stack. Nothing
else in the Director suite is failing. No production behaviour, migration, flag, secret
or deployment change is required.

## Root cause per failure

| # | Test | Root cause | Class | #530 change |
|---|------|-----------|-------|-------------|
| 1 | `test_director_cognition_control_plane.py::test_decision_memory_replaces_pending_decision_with_outcome` | `DecisionMemory.record_trace` records only candidates with `scope_type == "platform"` and no `workspace_id` (`services/director/cognition/memory.py`). The fixture candidate has no `scope_type`, so it defaults to `legacy_unclassified` and is skipped, yielding `()`. | Stale assertion | Adds `scope_type="platform"` to the candidate. |
| 2 | `test_director_cognition_control_plane.py::test_director_adaptive_mode_becomes_authoritative_when_calibration_is_ready` | `AuthorityGovernor` now requires calibration readiness **and** a fresh, confident, low-risk forecast, **and** the promotion-hysteresis cycle count (`services/director/cognition/authority.py`). The fixture supplied only calibration samples, so authority stayed advisory. | Stale assertion | Sets `KDO_DIRECTOR_ADAPTIVE_PROMOTION_CYCLES=1`, monkeypatches `observe_forecast` with a ready `ForecastReport`, and renames the test to match the contract. |
| 3 | `test_director_strategic_plan_store.py::test_strategic_plan_write_uses_json_object_and_verifies_readback` | `AsyncSupabaseStore.get_strategic_plan` always injects `revision_version` from the row's `revision_number` (`services/director/stores.py`). `sample_plan()` lacked the key, so the read result had one extra field. | Stale assertion | Adds `"revision_version": 0` to `sample_plan()`. |
| 4 | `test_director_strategic_plan_store.py::test_strategic_plan_reader_keeps_legacy_json_string_compatibility` | Same `revision_version` injection on the legacy JSON-string read path. | Stale assertion | Same `sample_plan()` fix covers it. |
| 5 | `test_director_strategic_plan_store.py::test_strategic_plan_write_rejects_legacy_json_string_scalar_readback` | Same `revision_version` injection after the failed JSONB verification readback. | Stale assertion | Same `sample_plan()` fix covers it. |
| 6 | `test_director_success_criteria.py::test_platform_verification_api_enforces_platform_scope_and_task_ownership` | `Director._task_observation_scope_matches` requires a workspace task's observation to carry `scope_type="workspace"` and the matching `workspace_id`. The fixture observation had neither, so verification returned `unknown` instead of `verified`. | Stale assertion | Adds a `workspace_id` parameter to `make_observation` and sets `workspace_id="workspace-test"` for the tenant task. |
| 7 | `test_director_website_event_adapter.py::test_legacy_website_event_decision_is_excluded_from_global_restore` | `Director._is_process_global_decision_record` requires `record_scope == "platform"`; a missing marker defaults to `legacy_unclassified` and is excluded (`services/director/core.py`). The fixture expected the marker-less record to be process-global. | Stale assertion | Adds `"record_scope": "platform"` to the record that should be restored. |

## Dependency-stack failure (`get_logger()` TypeError)

This is a separate, environment-dependent failure, not a Director contract change.

- `requirements.txt` previously allowed `fastapi>=0.110,<1` and `httpx>=0.26` with no upper
  bound. A fresh CI install can therefore resolve FastAPI 0.165.1 and Starlette 1.10.0.
- FastAPI 0.165.1 introduced `fastapi.telemetry`; `fastapi/telemetry/_asgi.py` calls
  `_logs.get_logger("fastapi", __version__, config["logger_provider"], schema_url=...)`.
- `opentelemetry-api==1.46.0` changed the module-level `get_logger` to
  `get_logger(name, *, version, schema_url, attributes, logger_provider)`, i.e. one
  positional argument only. Reproduced exactly:
  `TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only argument) were given`.
  `opentelemetry-api==1.46.1` restored the positional parameters, which is why the
  failure is intermittent rather than deterministic.
- PR #530 pins `fastapi>=0.110,<0.116` and `httpx>=0.26,<0.28`. FastAPI 0.115.x has no
  `fastapi.telemetry` module, so the failing call path is never imported regardless of
  the resolved OpenTelemetry version. The `httpx` bound keeps Starlette's `TestClient`
  on a compatible API.

## What PR #530 covers

Commit `ebbdeb9` aligns the seven stale assertions. Commit `836020f` pins the HTTP
stack. Commit `89d99f7` records the reconciliation in the engineering docs.

Verified on PR head `89d99f7`:

- Four affected files: **59 passed**.
- Full Director suite
  (`pytest tests/test_director_*.py tests/director -q -k "not postgres"`):
  **781 passed, 3 skipped, 15 deselected**.

Verified on `origin/staging` `716c49a` with the same interpreter:

- Four affected files: **7 failed, 53 passed**.
- Full Director suite: **7 failed, 776 passed, 3 skipped, 15 deselected** (the same seven).

Merge check: PR #530 is based on `8c24eff` and is three commits behind staging
`716c49a`. Merging current staging into the PR head completes cleanly, and the merged
tree runs **783 passed, 3 skipped, 15 deselected** for the full Director suite (the two
extra tests come from newer staging commits). No conflicts.

## What remains

Nothing in the triaged Director scope. Follow-ups, none blocking:

- Merge PR #530 (not done here; this branch only records the triage).
- Track removal of the `fastapi<0.116` upper bound separately once the FastAPI telemetry
  and OpenTelemetry `get_logger` signatures are known-compatible across the supported
  range.
- Broader non-Director failures, if any, are outside this triage and were not assessed.

## Environment / commands used

Local venv: Python 3.13.15, pytest 9.2.0, pytest-asyncio 1.5.0, FastAPI 0.115.6,
httpx 0.27.2, OpenTelemetry API 1.46.1. `pycairo` was skipped in the local venv because
the Director suite does not import it and the host lacks Cairo headers; this does not
affect the results above.

```bash
# Staging baseline
pytest tests/test_director_cognition_control_plane.py \
       tests/test_director_strategic_plan_store.py \
       tests/test_director_success_criteria.py \
       tests/test_director_website_event_adapter.py -q
# -> 7 failed, 53 passed

pytest tests/test_director_*.py tests/director -q -k "not postgres"
# -> 7 failed, 776 passed, 3 skipped, 15 deselected

# PR #530 head 89d99f7
pytest tests/test_director_cognition_control_plane.py \
       tests/test_director_strategic_plan_store.py \
       tests/test_director_success_criteria.py \
       tests/test_director_website_event_adapter.py -q
# -> 59 passed

pytest tests/test_director_*.py tests/director -q -k "not postgres"
# -> 781 passed, 3 skipped, 15 deselected

# Staging merged into PR #530
pytest tests/test_director_*.py tests/director -q -k "not postgres"
# -> 783 passed, 3 skipped, 15 deselected
```

Reproduction of the dependency failure used an isolated target directory with
`fastapi==0.165.1`, `opentelemetry-api==1.46.0` and `httpx==0.29.0`; a minimal
`TestClient` request raised the `get_logger()` `TypeError` shown above.
