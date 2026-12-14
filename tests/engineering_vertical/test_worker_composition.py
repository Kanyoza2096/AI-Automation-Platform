from pathlib import Path
from contextlib import contextmanager

import pytest

from services.kdo_engineering_phase16_4 import PostgresEngineeringBuildQueue
from services.kdo_engineering_worker_bootstrap import (
    EngineeringWorkerBootstrapError,
    ProductionWorkerConfig,
)
from services.kdo_engineering_worker_composition import (
    EngineeringWorkerCompositionError,
    build_worker_dependencies,
    build_gateway_worker_dependencies,
)


class ScopedAuthorizer:
    @contextmanager
    def bind_execution_context(self, context, lease_check):
        yield

    def authorize(self, action, task):
        return False


def config(**overrides):
    values = dict(
        enabled=True,
        database_url="postgresql://worker:secret@localhost:5432/kdo_test",
        worker_id="kdo-engineering-worker-a",
        tenant_id="workspace-a",
        workspace_id="workspace-a",
        actor_id="kdo-engineering-worker-agent-a",
    )
    values.update(overrides)
    return ProductionWorkerConfig(**values)


def test_composition_wires_postgres_workflow_and_containerized_quality_executor(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()
    seen = {}

    def connection_factory():
        raise AssertionError("composition must not connect before worker bootstrap")

    def build_executor(*args, **kwargs):
        return {"status": "built"}

    def registry_factory(*args):
        return object()

    def repair_capabilities_factory(*args):
        return {"python"}

    def authorize_workflow(*args):
        return True

    scoped_authorizer = ScopedAuthorizer()

    deps = build_worker_dependencies(
        config=config(),
        connection_factory=connection_factory,
        source_repository_path=source,
        managed_workspace_root=managed,
        pinned_worker_image="registry.example/kdo-worker@sha256:" + "a" * 64,
        workflow_authorize=authorize_workflow,
        build_executor=build_executor,
        registry_factory=registry_factory,
        repair_capabilities_factory=repair_capabilities_factory,
        pipeline_authorize=scoped_authorizer.authorize,
        admission_receipt_verifier=lambda scope, receipt: True,
    )

    assert isinstance(deps["queue"], PostgresEngineeringBuildQueue)
    assert deps["workflow"].tasks.__class__.__name__ == "PostgresEngineeringTaskRepository"
    assert deps["workflow"].workspaces.__class__.__name__ == "PostgresEngineeringWorkspaceRepository"
    assert callable(deps["executor"])
    assert deps["executor"].worker_authorizer is scoped_authorizer
    assert deps["worker_authorizer"] is scoped_authorizer
    assert callable(deps["cleanup"])


def test_composition_rejects_unscoped_pipeline_authorizer(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    with pytest.raises(EngineeringWorkerCompositionError, match="scoped_council_action_kernel_authorizer_required"):
        build_worker_dependencies(
            config=config(),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="registry.example/kdo-worker@sha256:" + "a" * 64,
            workflow_authorize=lambda *args: True,
            build_executor=lambda *args, **kwargs: {},
            registry_factory=lambda *args: object(),
            repair_capabilities_factory=lambda *args: {"python"},
            pipeline_authorize=lambda *args: True,
            admission_receipt_verifier=lambda scope, receipt: True,
        )


def test_composition_rejects_missing_host_owned_authority_callbacks(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    with pytest.raises(EngineeringWorkerCompositionError, match="host_owned_dependencies_required"):
        build_worker_dependencies(
            config=config(),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="registry.example/kdo-worker@sha256:" + "a" * 64,
            workflow_authorize=lambda *args: True,
            build_executor=lambda *args, **kwargs: {},
            registry_factory=lambda *args: object(),
            repair_capabilities_factory=lambda *args: {"python"},
            pipeline_authorize=None,
            admission_receipt_verifier=lambda scope, receipt: True,
        )


def test_composition_rejects_non_digest_pinned_image(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    with pytest.raises(EngineeringWorkerCompositionError, match="digest_pinned"):
        build_worker_dependencies(
            config=config(),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="python:3.12-slim",
            workflow_authorize=lambda *args: True,
            build_executor=lambda *args, **kwargs: {},
            registry_factory=lambda *args: object(),
            repair_capabilities_factory=lambda *args: {"python"},
            pipeline_authorize=lambda *args: True,
            admission_receipt_verifier=lambda scope, receipt: True,
        )


def test_composition_rejects_worker_not_explicitly_enabled(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    with pytest.raises(Exception, match="not_explicitly_enabled"):
        build_worker_dependencies(
            config=config(enabled=False),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="registry.example/kdo-worker@sha256:" + "a" * 64,
            workflow_authorize=lambda *args: True,
            build_executor=lambda *args, **kwargs: {},
            registry_factory=lambda *args: object(),
            repair_capabilities_factory=lambda *args: {"python"},
            pipeline_authorize=lambda *args: True,
            admission_receipt_verifier=lambda scope, receipt: True,
        )


def test_gateway_composition_requires_and_wires_task_aware_repair_capabilities(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    class Gateway:
        def complete_structured(self, *_args, **_kwargs):
            raise AssertionError("gateway must not be called during composition")

    class ScopedAuthorizer:
        @contextmanager
        def bind_execution_context(self, context, lease_check):
            yield

        def authorize(self, action, task):
            return False

    scoped_authorizer = ScopedAuthorizer()
    deps = build_gateway_worker_dependencies(
        config=config(),
        connection_factory=lambda: None,
        source_repository_path=source,
        managed_workspace_root=managed,
        pinned_worker_image="registry.example/kdo-worker@sha256:" + "b" * 64,
        gateway=Gateway(),
        workflow_authorize=lambda *_: True,
        pipeline_authorize=scoped_authorizer.authorize,
        admission_receipt_verifier=lambda scope, receipt: True,
        repair_capabilities_factory=lambda task, steps: {"backend", "api"},
    )
    assert isinstance(deps["queue"], PostgresEngineeringBuildQueue)
    assert callable(deps["executor"])
    assert deps["executor"].worker_authorizer is scoped_authorizer


def test_gateway_composition_rejects_missing_task_aware_repair_capabilities(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    class Gateway:
        def complete_structured(self, *_args, **_kwargs):
            raise AssertionError("gateway must not be called during composition")

    with pytest.raises(EngineeringWorkerCompositionError, match="task_aware_repair_capability_factory_required"):
        build_gateway_worker_dependencies(
            config=config(),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="registry.example/kdo-worker@sha256:" + "b" * 64,
            gateway=Gateway(),
            workflow_authorize=lambda *_: True,
            pipeline_authorize=lambda *_: True,
            admission_receipt_verifier=lambda scope, receipt: True,
            repair_capabilities_factory=None,
        )


def test_gateway_composition_rejects_unscoped_pipeline_authorizer(tmp_path):
    source = tmp_path / "source"
    managed = tmp_path / "managed"
    source.mkdir()
    managed.mkdir()

    class Gateway:
        def complete_structured(self, *_args, **_kwargs):
            raise AssertionError("gateway must not be called during composition")

    with pytest.raises(EngineeringWorkerCompositionError, match="scoped_council_action_kernel_authorizer_required"):
        build_gateway_worker_dependencies(
            config=config(),
            connection_factory=lambda: None,
            source_repository_path=source,
            managed_workspace_root=managed,
            pinned_worker_image="registry.example/kdo-worker@sha256:" + "b" * 64,
            gateway=Gateway(),
            workflow_authorize=lambda *_: True,
            pipeline_authorize=lambda *_: True,
            admission_receipt_verifier=lambda scope, receipt: True,
            repair_capabilities_factory=lambda task, steps: {"backend"},
        )


def test_gateway_remote_mode_composes_without_local_docker_runner(tmp_path, monkeypatch):
    source = tmp_path / "source"; source.mkdir()
    managed = tmp_path / "managed"; managed.mkdir()

    class Gateway:
        def complete_structured(self, *_args, **_kwargs):
            raise AssertionError("gateway must not be called during composition")

    class DaytonaProvider:
        def apply_patch(self, workspace_path, patch_text, *, cancellation_event=None):
            return {"status": "passed", "container_cleanup": "confirmed"}

        def run_tests(self, request):
            return {}

    monkeypatch.setattr(
        "services.kdo_engineering_worker_composition.DockerWorkspaceRunner",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("Daytona mode must not construct DockerWorkspaceRunner")),
    )
    remote_config = config(test_execution_mode="remote", remote_tests_enabled=True)
    scoped_authorizer = ScopedAuthorizer()
    deps = build_gateway_worker_dependencies(
        config=remote_config,
        connection_factory=lambda: None,
        source_repository_path=source,
        managed_workspace_root=managed,
        pinned_worker_image="registry.example/daytona-worker@sha256:" + "d" * 64,
        gateway=Gateway(),
        workflow_authorize=lambda *_: True,
        pipeline_authorize=scoped_authorizer.authorize,
        admission_receipt_verifier=lambda scope, receipt: True,
        repair_capabilities_factory=lambda task, steps: {"backend"},
        remote_test_provider=DaytonaProvider(),
    )
    assert callable(deps["executor"])
    assert deps["executor"].worker_authorizer is scoped_authorizer


def test_remote_mode_requires_explicit_opt_in_and_trusted_provider(tmp_path):
    source = tmp_path / "source"; source.mkdir()
    managed = tmp_path / "managed"; managed.mkdir()
    args = dict(
        connection_factory=lambda: None, source_repository_path=source,
        managed_workspace_root=managed,
        pinned_worker_image="registry.example/kdo-worker@sha256:" + "c"*64,
        workflow_authorize=lambda *args: True,
        build_executor=lambda *args, **kwargs: {},
        registry_factory=lambda *args: object(),
        repair_capabilities_factory=lambda *args: {"python"},
        pipeline_authorize=ScopedAuthorizer().authorize,
        admission_receipt_verifier=lambda scope, receipt: True,
    )
    with pytest.raises(EngineeringWorkerBootstrapError, match="remote_test_execution_requires_explicit_opt_in"):
        build_worker_dependencies(config=config(test_execution_mode="remote"), **args)
    remote_config = config(test_execution_mode="remote", remote_tests_enabled=True)
    with pytest.raises(EngineeringWorkerCompositionError, match="trusted_remote_workspace_provider_required"):
        build_worker_dependencies(config=remote_config, **args)
    provider = type("Provider", (), {"run_tests": lambda self, request: {}, "apply_patch": lambda self, workspace, patch, **kwargs: {}})()
    deps = build_worker_dependencies(config=remote_config, remote_test_provider=provider, **args)
    assert callable(deps["executor"])
    assert deps["executor"].worker_authorizer is not None



def test_composition_injects_repository_source_and_durable_artifact_lifecycle(tmp_path):
    source = tmp_path / "source-cache"
    managed = tmp_path / "managed-workspaces"
    source.mkdir()
    managed.mkdir()
    repository_source = object()
    artifact_lifecycle = object()
    scoped_authorizer = ScopedAuthorizer()

    dependencies = build_worker_dependencies(
        config=config(),
        connection_factory=lambda: None,
        source_repository_path=source,
        managed_workspace_root=managed,
        pinned_worker_image="registry.example/kdo-worker@sha256:" + "a" * 64,
        workflow_authorize=lambda *_args: True,
        build_executor=lambda *_args, **_kwargs: {"status": "built"},
        registry_factory=lambda *_args: object(),
        repair_capabilities_factory=lambda *_args: {"python"},
        pipeline_authorize=scoped_authorizer.authorize,
        admission_receipt_verifier=lambda _scope, _receipt: True,
        repository_source=repository_source,
        artifact_lifecycle=artifact_lifecycle,
    )

    assert dependencies["workflow"].repository_source is repository_source
    assert dependencies["workflow"].artifact_lifecycle is artifact_lifecycle
