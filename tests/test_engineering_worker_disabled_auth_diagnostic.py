from services.kdo_engineering_worker_process import (
    run_disabled_startup_auth_diagnostic,
)


def test_disabled_startup_diagnostic_is_not_run_without_explicit_opt_in():
    calls = []
    result = run_disabled_startup_auth_diagnostic(
        {},
        diagnostic_runner=lambda: calls.append("called") or 0,
    )
    assert result is None
    assert calls == []


def test_disabled_startup_diagnostic_runs_once_when_explicitly_enabled():
    calls = []
    result = run_disabled_startup_auth_diagnostic(
        {"KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "true"},
        diagnostic_runner=lambda: calls.append("called") or 1,
    )
    assert result == 1
    assert calls == ["called"]


def test_disabled_startup_diagnostic_does_not_enable_worker():
    calls = []
    env = {
        "KDO_ENGINEERING_WORKER_ENABLED": "false",
        "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC": "true",
    }
    result = run_disabled_startup_auth_diagnostic(
        env,
        diagnostic_runner=lambda: calls.append("auth_only") or 0,
    )
    assert result == 0
    assert env["KDO_ENGINEERING_WORKER_ENABLED"] == "false"
    assert calls == ["auth_only"]
