import pytest

from services.kdo_engineering_production_host import (
    PRODUCTION_SUPABASE_PROJECT_REF,
    _assert_production_worker_opt_in,
)
from types import SimpleNamespace

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_staging_host import (
    StagingWorkerHostConfigurationError,
    _project_ref_from_settings,
)


def test_production_host_requires_independent_opt_in():
    with pytest.raises(StagingWorkerHostConfigurationError, match="production_worker_opt_in_required"):
        _assert_production_worker_opt_in({
            "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
        })


def test_production_host_only_accepts_the_canonical_kdo_project():
    with pytest.raises(StagingWorkerHostConfigurationError, match="production_worker_project_ref_not_allowlisted"):
        _assert_production_worker_opt_in({
            "KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER": "true",
            "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": "kkzshurcmcptleyqjgzo",
        })


def test_production_host_accepts_explicit_kdo_production_opt_in():
    _assert_production_worker_opt_in({
        "KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER": "true",
        "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
    })



def _production_config(database_url=None):
    return ProductionWorkerConfig(
        enabled=True,
        database_url=database_url or (
            "postgresql://postgres.kfgutijhrywnxpsjjacd@"
            "aws-0-eu-west-1.pooler.supabase.com:5432/postgres"
        ),
        worker_id="worker-1",
        tenant_id="synthetic-tenant",
        workspace_id="synthetic-workspace",
        actor_id="worker-token-record",
    )


def test_production_project_guard_requires_exact_url_and_pooler_identity():
    settings = SimpleNamespace(
        environment="production",
        supabase_url=f"https://{PRODUCTION_SUPABASE_PROJECT_REF}.supabase.co",
    )
    env = {
        "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF,
    }
    assert _project_ref_from_settings(
        settings, _production_config(), env, expected_environment="production",
    ) == PRODUCTION_SUPABASE_PROJECT_REF

    with pytest.raises(StagingWorkerHostConfigurationError, match="postgres_dsn_does_not_match_expected_project"):
        _project_ref_from_settings(
            settings,
            _production_config("postgresql://postgres.wrong-project@aws-0-eu-west-1.pooler.supabase.com:5432/postgres"),
            env,
            expected_environment="production",
        )


def test_production_project_guard_rejects_staging_application_environment():
    settings = SimpleNamespace(
        environment="staging",
        supabase_url=f"https://{PRODUCTION_SUPABASE_PROJECT_REF}.supabase.co",
    )
    with pytest.raises(StagingWorkerHostConfigurationError, match="worker_environment_must_be_production"):
        _project_ref_from_settings(
            settings, _production_config(),
            {"KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": PRODUCTION_SUPABASE_PROJECT_REF},
            expected_environment="production",
        )



def test_production_worker_factory_composes_trusted_dependencies_without_starting_worker(monkeypatch):
    from services import kdo_engineering_production_host as host
    from services.kdo_engineering_phase16_4 import PostgresEngineeringBuildQueue

    config = _production_config()
    connection_factory = lambda: object()
    host_args = {
        "source_repository_path": "/tmp/kdo-source",
        "managed_workspace_root": "/tmp/kdo-managed",
        "pinned_worker_image": "registry.example/worker@sha256:" + ("a" * 64),
        "gateway": object(),
        "action_kernel": object(),
        "authenticated_workflow_authorizer": lambda *_: True,
        "repair_capabilities_factory": lambda *_: ("backend",),
        "event_store": object(),
        "remote_test_provider": None,
        "docker_binary": "docker",
        "test_profile": "pytest",
        "test_timeout_seconds": 120,
        "max_repair_attempts": 1,
        "memory_limit": "1g",
        "cpu_limit": "1.0",
        "pids_limit": 128,
    }
    queue = PostgresEngineeringBuildQueue.__new__(PostgresEngineeringBuildQueue)
    dependencies = {
        "queue": queue,
        "workflow": object(),
        "executor": lambda **_: {"status": "awaiting_review"},
        "admission_receipt_verifier": lambda *_: True,
        "cleanup": lambda: None,
    }
    captured = {}
    monkeypatch.setattr(host, "build_host_arguments", lambda **kwargs: host_args)

    def compose(**kwargs):
        captured.update(kwargs)
        return dependencies

    monkeypatch.setattr(
        "services.kdo_engineering_trusted_worker_host.build_trusted_gateway_worker_host",
        compose,
    )
    result = host.build_worker_dependencies(
        config=config,
        connection_factory=connection_factory,
    )

    assert captured["config"] is config
    assert captured["connection_factory"] is connection_factory
    for key, value in host_args.items():
        assert captured[key] is value
    assert result["queue"] is queue
    assert result["workflow"] is dependencies["workflow"]
    assert result["executor"] is dependencies["executor"]
    assert result["admission_receipt_verifier"] is dependencies["admission_receipt_verifier"]
    assert "run" not in result  # Composition cannot start a poller.


def test_production_worker_factory_fails_closed_if_trusted_dependencies_are_incomplete(monkeypatch):
    from services import kdo_engineering_production_host as host
    from services.kdo_engineering_phase16_4 import PostgresEngineeringBuildQueue

    queue = PostgresEngineeringBuildQueue.__new__(PostgresEngineeringBuildQueue)
    monkeypatch.setattr(host, "build_host_arguments", lambda **_: {})
    monkeypatch.setattr(
        "services.kdo_engineering_trusted_worker_host.build_trusted_gateway_worker_host",
        lambda **_: {
            "queue": queue,
            "workflow": object(),
            "executor": None,
            "admission_receipt_verifier": lambda *_: True,
        },
    )
    with pytest.raises(StagingWorkerHostConfigurationError, match="production_worker_executor_required"):
        host.build_worker_dependencies(
            config=_production_config(),
            connection_factory=lambda: object(),
        )
