from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services import kdo_engineering_console_admission as admission


class FakeDatabase:
    def table(self, _name):
        return object()


class FakeActionKernel:
    def __init__(self, *, in_memory=False, db=True):
        self.allow_in_memory = in_memory
        self.db = FakeDatabase() if db else None
        self.actions = set()

    async def execute(self, **_kwargs):
        raise AssertionError("tests must not invoke Action Kernel execution")

    def register(self, _contract):
        raise AssertionError("registration is replaced by a controlled test double")

    def registered_action_types(self):
        return tuple(sorted(self.actions))


class FakeQueue:
    def record_admission_receipt(self, **_kwargs):
        raise AssertionError("tests must not persist admission receipts")


class FakeEventStore:
    def append(self, **_kwargs):
        raise AssertionError("tests must not append live workflow events")


def wire_fakes(monkeypatch, captured):
    monkeypatch.setattr(admission, "PostgresEngineeringBuildQueue", lambda _factory: FakeQueue())

    def register(kernel, queue):
        kernel.actions.add("kdo_engineering_build_enqueue")
        kernel.queue = queue

    monkeypatch.setattr(admission, "register_postgres_build_enqueue_contract", register)
    monkeypatch.setattr(admission, "PostgresEngineeringEventStore", lambda _factory: FakeEventStore())
    monkeypatch.setattr(
        admission,
        "build_durable_action_receipt_verifier",
        lambda _db: (lambda _scope, _receipt: True),
    )

    def workflow_factory(**kwargs):
        captured["workflow_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(admission, "create_postgres_engineering_workflow", workflow_factory)

    async def admit_approved_build(**kwargs):
        captured["admission_kwargs"] = kwargs
        return {
            "status": "succeeded",
            "ok": True,
            "receipt_verified": True,
            "decision_id": "governance-decision-test",
            "receipt": {
                "intent_id": "intent-test",
                "execution_id": "execution-test",
                "status": "succeeded",
            },
            "kernel_result": {"provider_object_id": "kdojob-test"},
        }

    monkeypatch.setattr(admission, "admit_approved_build", admit_approved_build)


def test_console_admission_binds_actor_and_workspace_and_only_returns_queued_job(
    monkeypatch,
):
    captured = {}
    wire_fakes(monkeypatch, captured)
    connection_factory = lambda: object()
    kernel = FakeActionKernel()
    service = admission.PostgresEngineeringBuildAdmission(
        connection_factory=connection_factory,
        action_kernel=kernel,
    )

    result = asyncio.run(
        service.admit(
            task_id="task-123",
            workspace_id="workspace-abc",
            actor_id="operator-42",
        )
    )

    authorize = captured["workflow_kwargs"]["authorize"]
    assert authorize("operator-42", "enqueue_build", "workspace-abc", "workspace-abc") is True
    assert authorize("other-actor", "enqueue_build", "workspace-abc", "workspace-abc") is False
    assert authorize("operator-42", "execute_build_worker", "workspace-abc", "workspace-abc") is False
    assert authorize("operator-42", "enqueue_build", "other-tenant", "workspace-abc") is False
    assert captured["admission_kwargs"]["tenant_id"] == "workspace-abc"
    assert captured["admission_kwargs"]["workspace_id"] == "workspace-abc"
    assert captured["admission_kwargs"]["actor_id"] == "operator-42"
    assert captured["admission_kwargs"]["agent_id"] == "kdo-engineering-console"
    assert captured["admission_kwargs"]["action_kernel"] is kernel
    assert result == {
        "status": "admitted",
        "task_id": "task-123",
        "workspace_id": "workspace-abc",
        "job_id": "kdojob-test",
        "decision_id": "governance-decision-test",
        "receipt": {
            "intent_id": "intent-test",
            "execution_id": "execution-test",
            "status": "succeeded",
        },
        "admission_receipt_verified": True,
        "execution_started": False,
    }


@pytest.mark.parametrize(
    "kernel,expected_error",
    [
        (FakeActionKernel(in_memory=True), "in_memory_action_kernel_forbidden"),
        (FakeActionKernel(db=False), "canonical_action_kernel_database_required"),
    ],
)
def test_console_admission_rejects_non_durable_action_kernel(
    monkeypatch, kernel, expected_error
):
    captured = {}
    wire_fakes(monkeypatch, captured)
    with pytest.raises(
        admission.EngineeringBuildAdmissionConfigurationError,
        match=expected_error,
    ):
        admission.PostgresEngineeringBuildAdmission(
            connection_factory=lambda: object(),
            action_kernel=kernel,
        )


def test_console_admission_rejects_placeholder_actor_before_workflow_or_governance(
    monkeypatch,
):
    captured = {}
    wire_fakes(monkeypatch, captured)
    service = admission.PostgresEngineeringBuildAdmission(
        connection_factory=lambda: object(),
        action_kernel=FakeActionKernel(),
    )

    with pytest.raises(
        admission.EngineeringBuildAdmissionConfigurationError,
        match="trusted_task_workspace_and_actor_identity_required",
    ):
        asyncio.run(
            service.admit(
                task_id="task-123",
                workspace_id="workspace-abc",
                actor_id="authenticated_user",
            )
        )

    assert "admission_kwargs" not in captured
    assert "workflow_kwargs" not in captured


def test_console_admission_rejects_missing_scope_without_side_effects(monkeypatch):
    captured = {}
    wire_fakes(monkeypatch, captured)
    service = admission.PostgresEngineeringBuildAdmission(
        connection_factory=lambda: object(),
        action_kernel=FakeActionKernel(),
    )

    with pytest.raises(
        admission.EngineeringBuildAdmissionConfigurationError,
        match="trusted_task_workspace_and_actor_identity_required",
    ):
        asyncio.run(
            service.admit(task_id="task-123", workspace_id=" ", actor_id="operator-42")
        )

    assert "admission_kwargs" not in captured

def test_provider_capabilities_report_admission_default_off_and_config_failure_without_leaking_details():
    from services.kdo_engineering_console_provider import PostgresEngineeringConsoleProvider

    disabled = PostgresEngineeringConsoleProvider(lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    disabled_state = disabled.capabilities(workspace_id="workspace-abc")
    assert disabled_state["governed_build_admission"] is False
    assert disabled_state["build_admission_configuration_error"] is False
    assert any("no build job can be queued" in item for item in disabled_state["limitations"])

    broken = PostgresEngineeringConsoleProvider(
        lambda: (_ for _ in ()).throw(RuntimeError("db down")),
        build_admission=None,
        build_admission_error="RuntimeError",
    )
    broken_state = broken.capabilities(workspace_id="workspace-abc")
    assert broken_state["governed_build_admission"] is False
    assert broken_state["build_admission_configuration_error"] is True
    assert any("admission remains fail-closed" in item for item in broken_state["limitations"])
    assert not any("RuntimeError" in item for item in broken_state["limitations"])
