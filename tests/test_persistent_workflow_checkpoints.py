"""Focused tests for persistent workflow checkpoints.

These tests exercise the real checkpoint store/coordinator and the real
``Workflow.execute_async`` loop. They do not mock the code under test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from models.automation_job import AutomationJob, JobStatus
from models.media_artifact import MediaArtifact
from models.workflow_checkpoint import (
    CheckpointStatus,
    ExternalActionState,
    StepExecutionState,
    WorkflowCheckpoint,
)
from services.job_service import JobService
from services.workflow_checkpoint_store import (
    CheckpointConflict,
    CheckpointStoreError,
    WorkflowCheckpointStore,
)
from workflows.base import Step, StepFailure, Workflow, WorkflowResult
from workflows.checkpointing import (
    WorkflowCheckpointCoordinator,
    WorkflowCheckpointHold,
)

JOB_ID = "pub_checkpoint_test"
WORKSPACE_ID = "workspace-a"
BRAND_ID = "brand-a"


class CheckpointTestWorkflow(Workflow):
    name = "checkpoint_test_workflow"


class CountingStep(Step):
    def __init__(self, name: str, calls: dict[str, int], *, fail_attempt: int | None = None):
        self.name = name
        self.calls = calls
        self.fail_attempt = fail_attempt
        self.checkpoint_context_keys = (f"{name}_done",)

    async def async_run(self, context: dict):
        self.calls[self.name] = self.calls.get(self.name, 0) + 1
        context[f"{self.name}_done"] = self.calls[self.name]
        if self.fail_attempt is not None and self.calls[self.name] == self.fail_attempt:
            raise StepFailure("simulated failure", code="test_failure")
        return {"step": self.name, "call": self.calls[self.name]}


class ExternalStep(Step):
    external_action = True

    def __init__(
        self,
        name: str,
        calls: dict[str, int],
        *,
        fail_attempt: int | None = None,
        fail_code: str = "publish_unconfirmed",
    ):
        self.name = name
        self.calls = calls
        self.fail_attempt = fail_attempt
        self.fail_code = fail_code
        self.checkpoint_context_keys = ("publish_result",)

    def checkpoint_idempotency_key(self, context: dict) -> str | None:
        return context.get("publish_idempotency_key")

    async def async_run(self, context: dict):
        self.calls[self.name] = self.calls.get(self.name, 0) + 1
        if self.fail_attempt is not None and self.calls[self.name] == self.fail_attempt:
            raise StepFailure("external outcome unknown", code=self.fail_code)
        result = {"ok": True, "post_id": f"post-{self.calls[self.name]}"}
        context["publish_result"] = result
        return result


class StaticProbe:
    def __init__(self, state: str):
        self.state = state
        self.calls = 0

    async def state_for(self, **_kwargs):
        self.calls += 1
        return self.state


class FailingStore(WorkflowCheckpointStore):
    """Fail one CAS write to simulate a crash between step and checkpoint."""

    def __init__(self, *, fail_on_nth_cas: int):
        super().__init__(allow_in_memory=True)
        self.fail_on_nth_cas = fail_on_nth_cas
        self.cas_calls = 0

    async def cas_update(self, checkpoint, *, expected_version, fields):
        self.cas_calls += 1
        if self.cas_calls == self.fail_on_nth_cas:
            raise CheckpointStoreError("simulated crash before checkpoint write")
        return await super().cas_update(
            checkpoint, expected_version=expected_version, fields=fields
        )


def _coordinator(
    store: WorkflowCheckpointStore,
    workflow: Workflow,
    *,
    prior_attempt_count: int = 0,
    resume: bool = False,
    probe=None,
    job_id: str = JOB_ID,
    workspace_id: str = WORKSPACE_ID,
    brand_id: str = BRAND_ID,
) -> WorkflowCheckpointCoordinator:
    return WorkflowCheckpointCoordinator(
        store=store,
        workflow_name=workflow.name,
        steps=workflow._steps,
        automation_job_id=job_id,
        workspace_id=workspace_id,
        brand_id=brand_id,
        execution_id="exec-1",
        idempotency_key="idem-1",
        prior_attempt_count=prior_attempt_count,
        resume=resume,
        side_effect_probe=probe,
    )


async def _load(store, job_id=JOB_ID):
    return await store.load(
        workspace_id=WORKSPACE_ID,
        automation_job_id=job_id,
        brand_id=BRAND_ID,
        workflow_name=CheckpointTestWorkflow.name,
    )


@pytest.mark.asyncio
async def test_failure_at_step_4_resumes_at_step_4_without_replaying_1_to_3():
    calls: dict[str, int] = {}
    steps = [
        CountingStep(f"step{i}", calls, fail_attempt=1 if i == 4 else None)
        for i in range(1, 6)
    ]
    workflow = CheckpointTestWorkflow(steps)
    store = WorkflowCheckpointStore(allow_in_memory=True)

    first = await workflow.execute_async(
        {}, checkpoint=_coordinator(store, workflow)
    )

    assert first.success is False
    assert calls == {"step1": 1, "step2": 1, "step3": 1, "step4": 1}

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.IN_PROGRESS
    assert checkpoint.last_completed_step == "step3"
    assert checkpoint.last_completed_index == 2
    assert checkpoint.next_step == "step4"
    assert checkpoint.next_step_index == 3
    assert checkpoint.current_step_state == StepExecutionState.FAILED
    assert checkpoint.completed_steps == ["step1", "step2", "step3"]

    second = await workflow.execute_async(
        {},
        checkpoint=_coordinator(store, workflow, prior_attempt_count=1, resume=True),
    )

    assert second.success is True
    assert [step.step_name for step in second.steps] == [
        "step1", "step2", "step3", "step4", "step5"
    ]
    assert [step.step_name for step in second.steps if step.status.value == "success"] == [
        "step1", "step2", "step3", "step4", "step5"
    ]
    assert calls == {
        "step1": 1,
        "step2": 1,
        "step3": 1,
        "step4": 2,
        "step5": 1,
    }

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.COMPLETED
    assert checkpoint.next_step_index == 5
    assert checkpoint.next_step is None


@pytest.mark.asyncio
async def test_crash_between_step_and_checkpoint_write_holds_without_replay():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow(
        [CountingStep("step1", calls), CountingStep("step2", calls)]
    )
    # CAS #1 is before_step; CAS #2 is after_step_success. Fail after execution.
    store = FailingStore(fail_on_nth_cas=2)

    with pytest.raises(WorkflowCheckpointHold) as first:
        await workflow.execute_async({}, checkpoint=_coordinator(store, workflow))

    assert first.value.code == "checkpoint_write_failed_after_step"
    assert calls == {"step1": 1}

    with pytest.raises(WorkflowCheckpointHold) as second:
        await workflow.execute_async(
            {},
            checkpoint=_coordinator(store, workflow, prior_attempt_count=1, resume=True),
        )

    assert second.value.code == "checkpoint_ambiguous_in_flight"
    assert calls == {"step1": 1}


@pytest.mark.asyncio
async def test_concurrent_resume_only_one_worker_advances():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow(
        [CountingStep("step1", calls), CountingStep("step2", calls)]
    )
    store = WorkflowCheckpointStore(allow_in_memory=True)

    results = await asyncio.gather(
        workflow.execute_async({}, checkpoint=_coordinator(store, workflow)),
        workflow.execute_async({}, checkpoint=_coordinator(store, workflow)),
        return_exceptions=True,
    )

    holds = [item for item in results if isinstance(item, WorkflowCheckpointHold)]
    successes = [item for item in results if isinstance(item, WorkflowResult)]
    assert len(holds) == 1
    assert len(successes) == 1
    assert calls == {"step1": 1, "step2": 1}

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.COMPLETED


@pytest.mark.asyncio
async def test_external_publish_already_handed_off_is_not_replayed():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([ExternalStep("publish", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)
    probe = StaticProbe("handed_off")

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await workflow.execute_async(
            {}, checkpoint=_coordinator(store, workflow, probe=probe)
        )

    assert exc.value.code == "external_action_already_handed_off"
    assert calls == {}
    assert probe.calls == 1

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.HELD
    assert checkpoint.hold_code == "external_action_already_handed_off"


@pytest.mark.asyncio
async def test_external_publish_success_is_confirmed_in_checkpoint():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([ExternalStep("publish", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)
    probe = StaticProbe("none")

    result = await workflow.execute_async(
        {}, checkpoint=_coordinator(store, workflow, probe=probe)
    )

    assert result.success is True
    assert calls == {"publish": 1}
    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.COMPLETED
    assert checkpoint.external_action_state["publish"] == ExternalActionState.CONFIRMED.value


@pytest.mark.asyncio
async def test_ambiguous_external_failure_holds_and_never_replays():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow(
        [ExternalStep("publish", calls, fail_attempt=1, fail_code="publish_unconfirmed")]
    )
    store = WorkflowCheckpointStore(allow_in_memory=True)
    probe = StaticProbe("none")

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await workflow.execute_async(
            {}, checkpoint=_coordinator(store, workflow, probe=probe)
        )

    assert exc.value.code == "external_action_ambiguous"
    assert calls == {"publish": 1}

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.HELD
    assert checkpoint.external_action_state["publish"] == ExternalActionState.UNCERTAIN.value

    with pytest.raises(WorkflowCheckpointHold):
        await workflow.execute_async(
            {},
            checkpoint=_coordinator(
                store, workflow, prior_attempt_count=1, resume=True, probe=probe
            ),
        )

    assert calls == {"publish": 1}


@pytest.mark.asyncio
async def test_pre_provider_external_failure_can_safely_retry_same_step():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow(
        [
            ExternalStep(
                "publish",
                calls,
                fail_attempt=1,
                fail_code="publish_validation_not_approved",
            )
        ]
    )
    store = WorkflowCheckpointStore(allow_in_memory=True)
    probe = StaticProbe("none")

    first = await workflow.execute_async(
        {}, checkpoint=_coordinator(store, workflow, probe=probe)
    )
    assert first.success is False
    assert calls == {"publish": 1}

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.IN_PROGRESS
    assert checkpoint.external_action_state["publish"] == ExternalActionState.FAILED_NOT_EXECUTED.value

    second = await workflow.execute_async(
        {},
        checkpoint=_coordinator(
            store, workflow, prior_attempt_count=1, resume=True, probe=probe
        ),
    )
    assert second.success is True
    assert calls == {"publish": 2}


@pytest.mark.asyncio
async def test_missing_checkpoint_for_prior_execution_holds_instead_of_restarting():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([CountingStep("step1", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await workflow.execute_async(
            {},
            checkpoint=_coordinator(
                store, workflow, prior_attempt_count=2, resume=True
            ),
        )

    assert exc.value.code == "checkpoint_missing_for_prior_execution"
    assert calls == {}


@pytest.mark.asyncio
async def test_corrupt_or_mismatched_checkpoint_holds():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([CountingStep("step1", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)

    corrupt = WorkflowCheckpoint(
        automation_job_id=JOB_ID,
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        workflow_name=workflow.name,
        workflow_fingerprint="not-the-real-fingerprint",
        step_order=["different_step"],
        next_step="different_step",
    )
    await store.create(corrupt)

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await workflow.execute_async({}, checkpoint=_coordinator(store, workflow))

    assert exc.value.code == "checkpoint_integrity_failed"
    assert "workflow_fingerprint_mismatch" in exc.value.detail["issues"]
    assert "step_order_mismatch" in exc.value.detail["issues"]
    assert calls == {}


@pytest.mark.asyncio
async def test_completed_checkpoint_is_not_replayed():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([CountingStep("step1", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)

    completed = WorkflowCheckpoint(
        automation_job_id=JOB_ID,
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        workflow_name=workflow.name,
        workflow_fingerprint=hashlib.sha256(b"step1").hexdigest(),
        step_order=["step1"],
        completed_steps=["step1"],
        last_completed_step="step1",
        last_completed_index=0,
        next_step=None,
        next_step_index=1,
        current_step_state=StepExecutionState.COMPLETED,
        status=CheckpointStatus.COMPLETED,
    )
    await store.create(completed)

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await workflow.execute_async({}, checkpoint=_coordinator(store, workflow))

    assert exc.value.code == "checkpoint_already_completed"
    assert calls == {}


@pytest.mark.asyncio
async def test_checkpoint_serialization_drops_secrets_and_raw_bytes():
    class SecretStep(Step):
        name = "secret_step"
        checkpoint_context_keys = (
            "api_token",
            "image_bytes",
            "caption",
            "media_artifact",
        )

        async def async_run(self, context: dict):
            context["api_token"] = "super-secret-token"
            context["image_bytes"] = b"raw-image-bytes"
            context["caption"] = "a safe caption"
            context["media_artifact"] = MediaArtifact.ready(
                image_bytes=b"rendered-image",
                media_url="https://cdn.example.test/image.png",
            )
            return {"ok": True}

    workflow = CheckpointTestWorkflow([SecretStep()])
    store = WorkflowCheckpointStore(allow_in_memory=True)

    result = await workflow.execute_async(
        {}, checkpoint=_coordinator(store, workflow)
    )
    assert result.success is True

    checkpoint = await _load(store)
    payload = checkpoint.step_outputs["secret_step"]
    captured = payload["context"]
    assert "api_token" not in captured
    assert "image_bytes" not in captured
    assert captured["caption"] == "a safe caption"
    assert captured["media_artifact"]["__type__"] == "media_artifact"
    assert "bytes" not in captured["media_artifact"]
    assert payload["_checkpoint_restorable"] is True

    summary = checkpoint.to_summary_dict()
    assert "step_outputs" not in summary
    assert "api_token" not in str(summary)


@pytest.mark.asyncio
async def test_compare_and_set_rejects_stale_writer():
    store = WorkflowCheckpointStore(allow_in_memory=True)
    checkpoint = WorkflowCheckpoint(
        automation_job_id=JOB_ID,
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        workflow_name="workflow",
        workflow_fingerprint="fingerprint",
        step_order=["step1"],
        next_step="step1",
    )
    created = await store.create(checkpoint)
    assert created.version == 1

    await store.cas_update(
        created, expected_version=1, fields={"attempt_count": 1}
    )

    with pytest.raises(CheckpointConflict):
        await store.cas_update(
            created, expected_version=1, fields={"attempt_count": 2}
        )


@pytest.mark.asyncio
async def test_hold_for_reconciliation_uses_stale_not_failed():
    class FakeQuery:
        def __init__(self, client):
            self.client = client
            self.filters = []
            self.values = None

        def update(self, values):
            self.values = deepcopy(values)
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def execute(self):
            rows = self.client.tables["automation_jobs"]
            matches = []
            for row in rows:
                if all(row.get(key) == value for key, value in self.filters):
                    row.update(deepcopy(self.values or {}))
                    matches.append(row)
            return SimpleNamespace(data=deepcopy(matches))

    class FakeClient:
        def __init__(self, row):
            self.tables = {"automation_jobs": [deepcopy(row)]}

        def table(self, name):
            assert name == "automation_jobs"
            return FakeQuery(self)

    row = {
        "id": "job_row_1",
        "job_id": JOB_ID,
        "idempotency_key": "idem-1",
        "workspace_id": WORKSPACE_ID,
        "brand_id": BRAND_ID,
        "workflow_type": "content_publish",
        "platform": "facebook",
        "source": "scheduled",
        "status": JobStatus.RUNNING.value,
        "attempt_count": 1,
        "max_attempts": 3,
        "created_at": "2026-12-14T00:00:00+00:00",
        "updated_at": "2026-12-14T00:00:00+00:00",
    }
    client = FakeClient(row)
    service = JobService(supabase_client=client)
    job = AutomationJob(**row)

    held = await service.hold_for_reconciliation(
        job, error="checkpoint ambiguous", error_code="CHECKPOINT_HOLD"
    )

    assert held.status == JobStatus.STALE
    assert held.last_error_code == "CHECKPOINT_HOLD"
    assert client.tables["automation_jobs"][0]["status"] == JobStatus.STALE.value
    assert client.tables["automation_jobs"][0]["last_error_code"] == "CHECKPOINT_HOLD"


class LeakyFailureStep(Step):
    name = "leaky_failure"

    async def async_run(self, context: dict):
        raise StepFailure(
            "caption: private caption text; token sk-1234567890abcdef; "
            "Authorization: Bearer abcdefghijklmnop; "
            "https://cdn.example.test/image.png?token=supersecret&sig=abc; "
            "provider_response={'secret': 'provider-value'}",
            code="leaky_failure",
        )


@pytest.mark.asyncio
async def test_step_error_diagnostics_are_generic_and_do_not_leak_secrets():
    workflow = CheckpointTestWorkflow([LeakyFailureStep()])
    store = WorkflowCheckpointStore(allow_in_memory=True)

    result = await workflow.execute_async(
        {}, checkpoint=_coordinator(store, workflow)
    )
    assert result.success is False

    checkpoint = await _load(store)
    assert checkpoint.last_error_code == "leaky_failure"
    assert checkpoint.last_error == "step 'leaky_failure' failed (code=leaky_failure)"

    stored = json.dumps(checkpoint.to_db_dict())
    summary = json.dumps(checkpoint.to_summary_dict())
    for forbidden in (
        "sk-1234567890abcdef",
        "Bearer abcdefghijklmnop",
        "token=supersecret",
        "private caption text",
        "provider_response",
    ):
        assert forbidden not in stored
        assert forbidden not in summary
    assert "last_error" not in checkpoint.to_summary_dict()
    assert "hold_reason" not in checkpoint.to_summary_dict()


@pytest.mark.asyncio
async def test_hold_diagnostics_are_generic_and_do_not_leak_secrets():
    calls: dict[str, int] = {}
    workflow = CheckpointTestWorkflow([CountingStep("step1", calls)])
    store = WorkflowCheckpointStore(allow_in_memory=True)
    coordinator = _coordinator(store, workflow)
    await coordinator.prepare({})

    with pytest.raises(WorkflowCheckpointHold) as exc:
        await coordinator._hold(
            "caption private; token sk-1234567890abcdef; "
            "https://cdn.example.test/x?token=supersecret&sig=abc",
            code="test_hold",
        )

    assert exc.value.code == "test_hold"
    assert "sk-1234567890abcdef" not in exc.value.reason
    assert "token=supersecret" not in exc.value.reason
    assert "private" not in exc.value.reason

    checkpoint = await _load(store)
    assert checkpoint.hold_code == "test_hold"
    assert checkpoint.hold_reason == "Workflow checkpoint held (test_hold)"
    assert checkpoint.last_error == "Workflow checkpoint held (test_hold)"
    assert checkpoint.last_error_code == "test_hold"

    summary = checkpoint.to_summary_dict()
    assert "hold_reason" not in summary
    assert "last_error" not in summary
    serialized = json.dumps(summary)
    assert "sk-1234567890abcdef" not in serialized
    assert "token=supersecret" not in serialized
    assert "private" not in serialized


@pytest.mark.asyncio
async def test_two_workers_resume_existing_failed_checkpoint_only_one_advances():
    calls: dict[str, int] = {}
    steps = [
        CountingStep("step1", calls),
        CountingStep("step2", calls),
        CountingStep("step3", calls),
    ]
    workflow = CheckpointTestWorkflow(steps)
    store = WorkflowCheckpointStore(allow_in_memory=True)
    step_order = ["step1", "step2", "step3"]
    fingerprint = hashlib.sha256("|".join(step_order).encode()).hexdigest()

    await store.create(
        WorkflowCheckpoint(
            automation_job_id=JOB_ID,
            workspace_id=WORKSPACE_ID,
            brand_id=BRAND_ID,
            workflow_name=workflow.name,
            workflow_fingerprint=fingerprint,
            step_order=step_order,
            completed_steps=["step1"],
            last_completed_step="step1",
            last_completed_index=0,
            next_step="step2",
            next_step_index=1,
            current_step_state=StepExecutionState.FAILED,
            status=CheckpointStatus.IN_PROGRESS,
            step_outputs={
                "step1": {
                    "output": {"step": "step1"},
                    "context": {},
                    "_checkpoint_restorable": True,
                }
            },
        )
    )

    results = await asyncio.gather(
        workflow.execute_async(
            {},
            checkpoint=_coordinator(
                store, workflow, prior_attempt_count=1, resume=True
            ),
        ),
        workflow.execute_async(
            {},
            checkpoint=_coordinator(
                store, workflow, prior_attempt_count=1, resume=True
            ),
        ),
        return_exceptions=True,
    )

    holds = [item for item in results if isinstance(item, WorkflowCheckpointHold)]
    successes = [item for item in results if isinstance(item, WorkflowResult)]
    assert len(holds) == 1
    assert len(successes) == 1
    assert calls == {"step2": 1, "step3": 1}

    checkpoint = await _load(store)
    assert checkpoint.status == CheckpointStatus.COMPLETED


class _FakeJob:
    job_id = JOB_ID
    workspace_id = WORKSPACE_ID
    status = JobStatus.RUNNING
    attempt_count = 1
    started_at = datetime.now(timezone.utc)


class _FakeJobService:
    def __init__(self, job):
        self.job = job

    def find_by_id(self, job_id):
        return self.job if job_id == self.job.job_id else None


class _FakeContainer:
    def __init__(self, job_service):
        self.job_service = job_service

    def try_resolve(self, _service_type):
        return self.job_service


def _fake_route_container():
    return _FakeContainer(_FakeJobService(_FakeJob()))


@pytest.mark.asyncio
async def test_checkpoint_route_fails_closed_without_workspace_binding(monkeypatch):
    from api.routers.jobs import get_job_checkpoint
    from api.support import auth_workspace_id_var

    store = WorkflowCheckpointStore(allow_in_memory=True)
    monkeypatch.setattr(
        "services.workflow_checkpoint_store.build_workflow_checkpoint_store",
        lambda **_: store,
    )

    token = auth_workspace_id_var.set(None)
    try:
        response = await get_job_checkpoint(
            JOB_ID, container=_fake_route_container(), _auth=True
        )
    finally:
        auth_workspace_id_var.reset(token)

    assert response.status_code == 403
    body = json.loads(response.body)
    assert body["ok"] is False
    assert "workspace" in body["error"].lower()


@pytest.mark.asyncio
async def test_checkpoint_route_rejects_mismatched_workspace(monkeypatch):
    from api.routers.jobs import get_job_checkpoint
    from api.support import auth_workspace_id_var

    store = WorkflowCheckpointStore(allow_in_memory=True)
    monkeypatch.setattr(
        "services.workflow_checkpoint_store.build_workflow_checkpoint_store",
        lambda **_: store,
    )

    token = auth_workspace_id_var.set("workspace-b")
    try:
        response = await get_job_checkpoint(
            JOB_ID, container=_fake_route_container(), _auth=True
        )
    finally:
        auth_workspace_id_var.reset(token)

    assert response.status_code == 404
    body = json.loads(response.body)
    assert body["ok"] is False


@pytest.mark.asyncio
async def test_checkpoint_route_summary_excludes_raw_diagnostics(monkeypatch):
    from api.routers.jobs import get_job_checkpoint
    from api.support import auth_workspace_id_var

    store = WorkflowCheckpointStore(allow_in_memory=True)
    monkeypatch.setattr(
        "services.workflow_checkpoint_store.build_workflow_checkpoint_store",
        lambda **_: store,
    )
    await store.create(
        WorkflowCheckpoint(
            automation_job_id=JOB_ID,
            workspace_id=WORKSPACE_ID,
            brand_id=BRAND_ID,
            workflow_name="checkpoint_test_workflow",
            workflow_fingerprint="fingerprint",
            step_order=["step1"],
            next_step="step1",
            status=CheckpointStatus.HELD,
            hold_code="test_hold",
            hold_reason="sk-1234567890abcdef private caption token=supersecret",
            last_error_code="test_error",
            last_error="Bearer abcdefghijklmnop token=supersecret",
        )
    )

    token = auth_workspace_id_var.set(WORKSPACE_ID)
    try:
        response = await get_job_checkpoint(
            JOB_ID, container=_fake_route_container(), _auth=True
        )
    finally:
        auth_workspace_id_var.reset(token)

    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["count"] == 1
    summary = body["checkpoints"][0]
    assert summary["hold_code"] == "test_hold"
    assert summary["last_error_code"] == "test_error"
    assert "hold_reason" not in summary
    assert "last_error" not in summary
    serialized = json.dumps(body)
    for forbidden in (
        "sk-1234567890abcdef",
        "Bearer abcdefghijklmnop",
        "token=supersecret",
        "private caption",
    ):
        assert forbidden not in serialized
