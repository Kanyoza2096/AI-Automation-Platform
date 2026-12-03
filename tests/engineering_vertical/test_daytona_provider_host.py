import pytest

from services.kdo_engineering_staging_host import (
    StagingWorkerHostConfigurationError,
    _build_daytona_remote_test_provider,
)
from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig


def _config(**overrides):
    values = {
        "enabled": False,
        "database_url": "",
        "worker_id": "",
        "tenant_id": "",
        "workspace_id": "",
        "actor_id": "",
    }
    values.update(overrides)
    return ProductionWorkerConfig(**values)


def _daytona_environment():
    return {
        "KDO_ENGINEERING_DAYTONA_API_KEY": "synthetic-placeholder-never-used",
        "KDO_ENGINEERING_DAYTONA_WORKER_IMAGE": (
            "registry.example/kdo-worker@sha256:" + "a" * 64
        ),
        "KDO_ENGINEERING_DAYTONA_SDK_VERSION": "0.190.0",
    }


def test_docker_worker_mode_does_not_construct_or_require_daytona():
    provider = _build_daytona_remote_test_provider(
        config=_config(test_execution_mode="docker", remote_tests_enabled=False),
        environ={},
    )
    assert provider is None


def test_remote_worker_mode_requires_explicit_remote_test_opt_in():
    with pytest.raises(
        StagingWorkerHostConfigurationError,
        match="remote_test_execution_requires_explicit_opt_in",
    ):
        _build_daytona_remote_test_provider(
            config=_config(test_execution_mode="remote", remote_tests_enabled=False),
            environ={},
        )


def test_remote_worker_mode_requires_host_only_daytona_settings():
    with pytest.raises(
        StagingWorkerHostConfigurationError,
        match="required_worker_setting_missing:KDO_ENGINEERING_DAYTONA_API_KEY",
    ):
        _build_daytona_remote_test_provider(
            config=_config(test_execution_mode="remote", remote_tests_enabled=True),
            environ={},
        )


def test_remote_worker_mode_constructs_lazy_provider_without_network_call(monkeypatch):
    monkeypatch.setattr(
        "services.kdo_engineering_daytona_test_provider.DaytonaRemoteTestProvider.validate_runtime_dependency",
        lambda _self: None,
    )
    provider = _build_daytona_remote_test_provider(
        config=_config(test_execution_mode="remote", remote_tests_enabled=True),
        environ=_daytona_environment(),
    )

    assert provider.__class__.__name__ == "DaytonaRemoteTestProvider"
    assert provider._daytona_client is None
    assert provider._image_name.endswith("@sha256:" + "a" * 64)


def test_remote_worker_mode_rejects_non_digest_pinned_runtime_image():
    env = _daytona_environment()
    env["KDO_ENGINEERING_DAYTONA_WORKER_IMAGE"] = "python:3.12"

    with pytest.raises(
        StagingWorkerHostConfigurationError,
        match="daytona_remote_test_provider_configuration_invalid",
    ):
        _build_daytona_remote_test_provider(
            config=_config(test_execution_mode="remote", remote_tests_enabled=True),
            environ=env,
        )


def test_remote_worker_mode_fails_composition_when_sdk_distribution_is_missing(monkeypatch):
    from importlib.metadata import PackageNotFoundError

    def missing_distribution(_name):
        raise PackageNotFoundError("daytona")

    monkeypatch.setattr(
        "services.kdo_engineering_daytona_test_provider.importlib.metadata.version",
        missing_distribution,
    )
    with pytest.raises(
        StagingWorkerHostConfigurationError,
        match="daytona_remote_test_provider_configuration_invalid",
    ):
        _build_daytona_remote_test_provider(
            config=_config(test_execution_mode="remote", remote_tests_enabled=True),
            environ=_daytona_environment(),
        )
