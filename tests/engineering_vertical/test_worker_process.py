from types import SimpleNamespace

import pytest

from services.kdo_engineering_worker_process import (
    run_worker,
    validate_docker_runtime,
)


def test_worker_process_is_inert_by_default():
    assert run_worker({}) == 0


def test_enabled_worker_requires_trusted_host_factory():
    env = {
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_DATABASE_URL": "postgresql://worker:secret@localhost:5432/kdo",
        "KDO_ENGINEERING_WORKER_ID": "worker-a",
        "KDO_ENGINEERING_TENANT_ID": "tenant-a",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_WORKER_ACTOR_ID": "engineering-worker",
    }
    with pytest.raises(RuntimeError, match="trusted_worker_host_factory_required"):
        run_worker(env)


def test_enabled_worker_rejects_malformed_factory_path():
    env = {
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_DATABASE_URL": "postgresql://worker:secret@localhost:5432/kdo",
        "KDO_ENGINEERING_WORKER_ID": "worker-a",
        "KDO_ENGINEERING_TENANT_ID": "tenant-a",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_WORKER_ACTOR_ID": "engineering-worker",
        "KDO_ENGINEERING_WORKER_HOST_FACTORY": "not-a-module-path",
    }
    with pytest.raises(RuntimeError, match="trusted_worker_host_factory_path_invalid"):
        # The factory path is validated before the Docker runtime is probed.
        run_worker(env)


def test_docker_runtime_fails_closed_when_cli_is_missing():
    with pytest.raises(RuntimeError, match="docker_cli_unavailable"):
        validate_docker_runtime(which=lambda _binary: None)


def test_docker_runtime_fails_closed_when_daemon_is_unreachable():
    with pytest.raises(RuntimeError, match="docker_daemon_unavailable"):
        validate_docker_runtime(
            which=lambda binary: f"/usr/bin/{binary}",
            runner=lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout="", stderr=""),
        )


def test_docker_runtime_accepts_reachable_daemon():
    validate_docker_runtime(
        which=lambda binary: f"/usr/bin/{binary}",
        runner=lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="27.0.1\n", stderr=""),
    )


def test_docker_preflight_uses_allowlisted_runtime_environment():
    captured = {}
    validate_docker_runtime(
        which=lambda binary: f"/usr/bin/{binary}",
        runner=lambda *_args, **kwargs: captured.update(kwargs) or SimpleNamespace(
            returncode=0, stdout="27.0.1\\n", stderr=""
        ),
        environ={
            "PATH": "/usr/bin",
            "DOCKER_HOST": "tcp://docker.internal:2376",
            "DOCKER_TLS_VERIFY": "1",
            "DATABASE_URL": "postgresql://user:secret@example/db",
        },
    )
    assert captured["env"]["DOCKER_HOST"] == "tcp://docker.internal:2376"
    assert captured["env"]["DOCKER_TLS_VERIFY"] == "1"
    assert "DATABASE_URL" not in captured["env"]


def test_remote_runtime_mode_uses_daytona_for_patch_and_tests_without_docker_preflight(monkeypatch):
    import sys
    import types
    import services.kdo_engineering_worker_process as process

    env = {
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_DATABASE_URL": "postgresql://worker:secret@localhost:5432/kdo",
        "KDO_ENGINEERING_WORKER_ID": "worker-a",
        "KDO_ENGINEERING_TENANT_ID": "tenant-a",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_WORKER_ACTOR_ID": "engineering-worker",
        "KDO_ENGINEERING_WORKER_HOST_FACTORY": "trusted.module:factory",
        "KDO_ENGINEERING_TEST_EXECUTION_MODE": "remote",
        "KDO_ENGINEERING_REMOTE_TESTS_ENABLED": "true",
    }
    heartbeat_records = []

    class FakeHeartbeatStore:
        def record(self, **record):
            heartbeat_records.append(record)

    remote_provider = SimpleNamespace(
        probe_connection=lambda: {"provider": "daytona", "status": "ready"}
    )
    monkeypatch.setattr(
        process,
        "PostgresEngineeringWorkerHeartbeatStore",
        lambda connection_factory: FakeHeartbeatStore(),
    )
    monkeypatch.setattr(
        process, "_load_factory",
        lambda spec: lambda **kwargs: {"remote_test_provider": remote_provider},
    )
    monkeypatch.setattr(
        process, "validate_docker_runtime",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Docker must not be required in Daytona mode")),
    )
    monkeypatch.setattr(process, "build_trusted_gateway_worker_host", lambda **kwargs: {
        "run": lambda **run_kwargs: {"status": "stopped"}
    })
    monkeypatch.setattr(process.signal, "signal", lambda *args: None)
    fake_psycopg = types.SimpleNamespace(connect=lambda *args, **kwargs: object())
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    assert process.run_worker(env) == 0
    assert [item["worker_status"] for item in heartbeat_records] == [
        "starting", "running", "stopped",
    ]
    assert all(item["runtime_status"] == "ready" for item in heartbeat_records)


def test_remote_runtime_mode_without_opt_in_fails_before_database_import(monkeypatch):
    import services.kdo_engineering_worker_process as process
    env = {
        "KDO_ENGINEERING_WORKER_ENABLED": "true",
        "KDO_ENGINEERING_DATABASE_URL": "postgresql://worker:secret@localhost:5432/kdo",
        "KDO_ENGINEERING_WORKER_ID": "worker-a",
        "KDO_ENGINEERING_TENANT_ID": "tenant-a",
        "KDO_ENGINEERING_WORKSPACE_ID": "workspace-a",
        "KDO_ENGINEERING_WORKER_ACTOR_ID": "engineering-worker",
        "KDO_ENGINEERING_WORKER_HOST_FACTORY": "trusted.module:factory",
        "KDO_ENGINEERING_TEST_EXECUTION_MODE": "remote",
    }
    monkeypatch.setattr(process, "_load_factory", lambda spec: lambda **kwargs: {})
    with pytest.raises(RuntimeError, match="worker_test_execution_mode_not_authorized"):
        process.run_worker(env)


def test_render_process_main_stays_inert_until_shutdown_when_disabled(monkeypatch, caplog):
    import logging
    import services.kdo_engineering_worker_process as process

    class FakeEvent:
        waited = False

        def wait(self):
            self.waited = True

    event = FakeEvent()
    monkeypatch.setattr(process.threading, "Event", lambda: event)
    monkeypatch.setattr(process.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        process.ProductionWorkerConfig,
        "from_env",
        classmethod(lambda cls: SimpleNamespace(enabled=False)),
    )

    with caplog.at_level(logging.INFO):
        assert process.main() is None

    assert event.waited is True
    assert "Engineering worker is disabled; waiting without polling." in caplog.text
