"""Director-authorized engineering handoff tests.

Everything is offline: the provider HTTP client is a ``httpx.MockTransport``, the
durable stores are the real SQLite engineering/link stores, the Action Kernel and
DecisionGate are the real in-memory implementations. No credential is real, no
network call is made, and the feature flag stays off.
"""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from core.decision_gate import DecisionGate
from services.action_kernel import ActionKernel
from services.kdo_engineering_openhands_cloud import (
    OpenHandsCloudSettings,
    OpenHandsCloudTaskProvider,
)
from services.kdo_engineering_openhands_dispatch import OpenHandsDispatchService
from services.kdo_engineering_openhands_dispatch_authority import (
    ADVISORY_AUTHORITY_REJECTED,
    AUTHORITY_SOURCE_REQUIRED,
    CONTRACT_NOT_REGISTERED,
    CONTRACT_SERVICE_MISMATCH,
    DECISION_GATE_REQUIRED,
    DISPATCH_FAILED,
    DURABLE_PLAN_APPROVAL_MISMATCH,
    DURABLE_PLAN_APPROVAL_REQUIRED,
    INTAKE_CONFLICT,
    MISSION_TASK_CRITERIA_REQUIRED,
    MISSION_TASK_OBJECTIVE_REQUIRED,
    MISSION_TASK_SCOPE_MISMATCH,
    OPENHANDS_DISPATCH_ACTION_TYPE,
    OUTCOME_UNCERTAIN,
    PROVIDER_DISABLED,
    RECEIPT_VERIFIER_REQUIRED,
    SERVICE_UNAVAILABLE,
    TASK_NOT_FOUND,
    TASK_STATE_NOT_DISPATCHABLE,
    TENANT_WORKSPACE_INVARIANT_VIOLATED,
    TENANT_WORKSPACE_MISMATCH,
    WORKFLOW_AUTHORIZATION_DENIED,
    authorize_and_dispatch,
    engineering_task_from_mission_task,
    intake_engineering_need_from_mission,
    register_openhands_dispatch_contract,
)
from services.kdo_engineering_openhands_links import (
    SQLiteOpenHandsConversationLinkStore,
)
from services.kdo_engineering_phase16_2 import KDOPhase162Workflow
from services.kdo_engineering_phase16_2 import SQLiteEngineeringWorkspaceRepository
from services.kdo_engineering_task_repository import SQLiteEngineeringTaskRepository
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

SECRET = "oh-cloud-authority-secret-0123456789"
BASE_URL = "https://app.all-hands.dev"
REPO_FULL_NAME = "Kanyoza2096/AI-Automation-Platform"
BASE_REVISION = "b" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"
TENANT = "ws-1"
REVIEWER = "reviewer@example.com"
OPERATOR = "director-operator@example.com"
STEPS = ["Read the README", "Fix the statements"]


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class Recorder:
    """Mocked provider transport that records every request."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def methods(self) -> list[str]:
        return [request.method for request in self.requests]


class AuditRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        return kwargs


class FakeMissionStore:
    """Store-boundary double: returns the persisted row only for the exact scope."""

    def __init__(self, rows: dict[str, dict]) -> None:
        self.rows = rows
        self.reads: list[dict] = []

    async def get_workspace_task(self, *, task_id: str, workspace_id: str, mission_id: str):
        self.reads.append(
            {"task_id": task_id, "workspace_id": workspace_id, "mission_id": mission_id}
        )
        row = self.rows.get(task_id)
        if not isinstance(row, dict):
            return None
        payload = row.get("payload") or {}
        if (
            row.get("workspace_id") != workspace_id
            or row.get("scope_type") != "workspace"
            or payload.get("workspace_id") != workspace_id
            or payload.get("scope_type") != "workspace"
            or payload.get("mission_id") != mission_id
        ):
            return None
        return row


def _json(payload, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


def _start_task(**overrides) -> dict:
    payload = {
        "id": START_TASK_ID,
        "status": "READY",
        "app_conversation_id": CONVERSATION_ID,
        "sandbox_id": "sandbox-abc123",
        "agent_server_url": "https://sandbox.example.invalid",
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:00:00Z",
    }
    payload.update(overrides)
    return payload


def _plan_review(steps=None, **overrides) -> dict:
    normalized = [step.strip() for step in (steps or STEPS)]
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    review = {
        "state": "approved",
        "steps": normalized,
        "digest": digest,
        "approved_digest": digest,
        "reviewed_by": REVIEWER,
        "reviewed_at": "2026-12-25T00:00:00+00:00",
    }
    review.update(overrides)
    return review


def _binding(**overrides) -> dict:
    binding = {
        "provider": "github",
        "repository_id": 123456,
        "repository_full_name": REPO_FULL_NAME,
        "private": True,
        "default_branch": "staging",
        "requested_ref": "staging",
        "commit_sha": BASE_REVISION,
        "bound_by": OPERATOR,
        "bound_at": "2026-12-25T00:00:00+00:00",
    }
    binding.update(overrides)
    return binding


def _task(**overrides) -> EngineeringTaskContract:
    fields: dict = {
        "task_id": "task-1",
        "tenant_id": TENANT,
        "workspace_id": TENANT,
        "objective": "Correct the README so it matches the code",
        "acceptance_criteria": ("README statements match the code",),
        "idempotency_key": "idem-task-1",
        "status": EngineeringTaskStatus.PLANNED,
        "revision": 4,
        "repository_ref": f"https://github.com/{REPO_FULL_NAME}.git",
        "base_revision": BASE_REVISION,
        "metadata": {"repository_binding": _binding()},
        "evidence": {"plan_review": _plan_review()},
    }
    fields.update(overrides)
    return EngineeringTaskContract(**fields)


def _settings(**overrides) -> OpenHandsCloudSettings:
    values = {
        "api_key": SECRET,
        "base_url": BASE_URL,
        "enabled": True,
        "connect_timeout_seconds": 1.0,
        "read_timeout_seconds": 2.0,
    }
    values.update(overrides)
    return OpenHandsCloudSettings(**values)


class Harness:
    def __init__(
        self,
        *,
        recorder: "Recorder | None" = None,
        link_db_path: str = ":memory:",
        enabled: bool = True,
        tasks: SQLiteEngineeringTaskRepository | None = None,
        workspaces: SQLiteEngineeringWorkspaceRepository | None = None,
        register_contract: bool = True,
        decision_gate: DecisionGate | None = None,
        authorized_actions=("dispatch_openhands_task",),
    ) -> None:
        self.recorder = recorder if recorder is not None else Recorder(_json(_start_task()))
        self.tasks = tasks or SQLiteEngineeringTaskRepository()
        self.workspaces = workspaces or SQLiteEngineeringWorkspaceRepository()
        self.audit = AuditRecorder()
        self.link_store = SQLiteOpenHandsConversationLinkStore(
            link_db_path, audit_sink=self.audit
        )
        self.settings = _settings(enabled=enabled)
        self.provider = OpenHandsCloudTaskProvider(
            settings=self.settings,
            transport=httpx.MockTransport(self.recorder),
            link_store=self.link_store,
        )
        self.service = OpenHandsDispatchService(
            provider=self.provider,
            tasks_repo=self.tasks,
            settings=self.settings,
            audit_sink=self.audit,
        )
        self.gate = decision_gate or DecisionGate()
        self.kernel = ActionKernel(allow_in_memory=True, decision_gate=self.gate)
        if register_contract:
            register_openhands_dispatch_contract(self.kernel, self.service)
        self.authorized_actions = tuple(authorized_actions)
        self.workflow = KDOPhase162Workflow(
            task_repository=self.tasks,
            workspace_repository=self.workspaces,
            source_repository_path=".",
            managed_root=".",
            authorize=self._authorize,
        )

    def _authorize(self, actor_id: str, action: str, tenant_id: str, workspace_id: str) -> bool:
        return actor_id == OPERATOR and action in self.authorized_actions

    def approve_plan(self, task: EngineeringTaskContract) -> None:
        review = dict((task.evidence or {}).get("plan_review") or {})
        self.workspaces.record_plan_review(
            tenant_id=task.tenant_id,
            workspace_id=task.workspace_id,
            task_id=task.task_id,
            plan_digest=str(review.get("digest")),
            reviewer_id=str(review.get("reviewed_by")),
            decision="approved",
            reason="Reviewed through KDO Control Plane",
        )

    async def dispatch(self, **overrides):
        kwargs = {
            "workflow": self.workflow,
            "action_kernel": self.kernel,
            "openhands_service": self.service,
            "task_id": "task-1",
            "tenant_id": TENANT,
            "workspace_id": TENANT,
            "actor_id": OPERATOR,
            "receipt_verifier": lambda scope, receipt: True,
        }
        kwargs.update(overrides)
        return await authorize_and_dispatch(**kwargs)


def _harness(**overrides) -> Harness:
    return Harness(**overrides)


# ---------------------------------------------------------------------------
# Intelligence is never authority
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "advisory_source",
    [
        "advisory_recommendation",
        "intelligence_brain_recommendation",
        "cognition_recommendation",
        "model_proposal",
        "governance_decision",
        "operator_proposal",
    ],
)
async def test_advisory_recommendations_can_never_dispatch(advisory_source):
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())
    transport = harness.recorder

    result = await harness.dispatch(authority_source=advisory_source)

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == ADVISORY_AUTHORITY_REJECTED
    assert result["dispatched"] is False
    assert result["provider_called"] is False
    assert result["advisory_never_authorizes_execution"] is True
    assert "Director authorization contract" in result["missing_contract"]
    # No store read, no decision, no provider call.
    assert transport.methods == []
    assert harness.kernel._memory_intents == {}


@pytest.mark.parametrize("source", ["", "   ", "director", "trusted", "system"])
async def test_unknown_or_missing_authority_source_is_refused(source):
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch(authority_source=source)

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == AUTHORITY_SOURCE_REQUIRED
    assert result["dispatched"] is False
    assert harness.recorder.methods == []


# ---------------------------------------------------------------------------
# The authorized path dispatches exactly once
# ---------------------------------------------------------------------------


async def test_authorized_director_handoff_dispatches_exactly_once():
    harness = _harness()
    original = harness.tasks.create(_task())
    harness.approve_plan(original)

    first = await harness.dispatch()

    assert first["status"] == "dispatched"
    assert first["dispatched"] is True
    assert first["provider_called"] is True
    assert first["authority_source"] == "director_authorization"
    assert first["director_approved_by"] == REVIEWER
    assert first["task_id"] == "task-1"
    assert first["plan_digest"] == _plan_review()["digest"]
    assert first["repository_full_name"] == REPO_FULL_NAME
    assert first["base_revision"] == BASE_REVISION
    assert first["start_task_id"] == START_TASK_ID
    assert first["app_conversation_id"] == CONVERSATION_ID
    assert first["decision_id"]
    assert first["receipt"]["status"] == "succeeded"
    # Evidence, never authority.
    assert first["dispatch_authorized"] is False
    assert first["execution_authority_granted"] is False
    assert first["publish_authorized"] is False
    assert first["authoritative"] is False
    assert first["verification_status"] == "not_verified"
    assert first["task_lifecycle_modified"] is False

    assert harness.recorder.methods == ["POST"]
    body = json.loads(harness.recorder.requests[0].content)
    assert body["selected_repository"] == REPO_FULL_NAME
    assert body["selected_branch"] == "staging"
    assert SECRET not in json.dumps(body)

    stored = harness.tasks.get("task-1", tenant_id=TENANT, workspace_id=TENANT)
    assert stored == original
    assert stored.fingerprint() == original.fingerprint()

    # Replay through the same durable intent must not post again.
    second = await harness.dispatch()
    assert second["status"] == "replayed"
    assert second["replayed"] is True
    assert second["provider_called"] is False
    assert second["evidence_source"] == "durable_execution_ledger_replay"
    assert second["provider_object_id"] == CONVERSATION_ID
    assert second["plan_digest"] == first["plan_digest"]
    assert second["base_revision"] == BASE_REVISION
    assert second["dispatch_authorized"] is False
    assert second["task_lifecycle_modified"] is False
    assert harness.recorder.methods == ["POST"]


async def test_replay_after_restart_reuses_the_durable_link(tmp_path):
    link_db = str(tmp_path / "links.db")
    transport = Recorder(_json(_start_task()))

    first = Harness(recorder=transport, link_db_path=link_db)
    task = first.tasks.create(_task())
    first.approve_plan(task)
    dispatched = await first.dispatch()
    assert dispatched["status"] == "dispatched"
    assert transport.methods == ["POST"]

    # A fresh process: new kernel, new decision gate, new task store, same
    # durable link store.
    restarted = Harness(
        recorder=Recorder(),
        link_db_path=link_db,
        tasks=SQLiteEngineeringTaskRepository(),
        workspaces=SQLiteEngineeringWorkspaceRepository(),
    )
    restarted.tasks.create(_task())
    restarted.approve_plan(_task())
    replayed = await restarted.dispatch()

    assert replayed["status"] == "dispatched"
    assert replayed["app_conversation_id"] == CONVERSATION_ID
    assert replayed["start_task_id"] == START_TASK_ID
    # The durable store answered; no second provider POST was made.
    assert transport.methods == ["POST"]
    assert restarted.recorder.methods == []


# ---------------------------------------------------------------------------
# Scope: KDO has one identifier, so tenant_id must equal workspace_id
# ---------------------------------------------------------------------------


class ReadCountingRepo:
    """Counts reads so a refusal can prove it happened before any store access."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.reads = 0
        self.creates = 0

    def get(self, *args, **kwargs):
        self.reads += 1
        return self.inner.get(*args, **kwargs)

    def create(self, *args, **kwargs):
        self.creates += 1
        return self.inner.create(*args, **kwargs)

    def list_scope(self, *args, **kwargs):
        return self.inner.list_scope(*args, **kwargs)


async def test_tenant_workspace_mismatch_is_refused_before_any_read():
    tasks = ReadCountingRepo(SQLiteEngineeringTaskRepository())
    harness = Harness(tasks=tasks)
    harness.tasks.create(_task())
    harness.approve_plan(_task())
    reads_before = tasks.reads

    result = await harness.dispatch(tenant_id="tenant-other")

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == TENANT_WORKSPACE_MISMATCH
    assert result["missing_contract"] == "tenant_id == workspace_id (KDO has one scope identifier)"
    assert result["tenant_id"] == "tenant-other"
    assert result["workspace_id"] == TENANT
    assert result["provider_called"] is False
    assert result["dispatched"] is False
    # No store read, no decision, no provider call.
    assert tasks.reads == reads_before
    assert harness.kernel._memory_intents == {}
    assert harness.recorder.methods == []


@pytest.mark.parametrize("workspace", ["", "   ", None])
async def test_missing_workspace_fails_closed(workspace):
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch(workspace_id=workspace)

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == "openhands_dispatch_scope_required"
    assert result["missing_contract"] == "workspace scope"
    assert harness.recorder.methods == []


async def test_tenant_defaults_to_the_single_workspace_identifier():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.approve_plan(task)

    result = await harness.dispatch(tenant_id=None)

    assert result["status"] == "dispatched"
    assert result["tenant_id"] == result["workspace_id"] == TENANT
    decision = harness.gate.get(next(iter(harness.gate._decisions)))
    # The authorization envelope keeps the single identifier equal too.
    assert decision.workspace_id == TENANT
    assert decision.metadata["tenant_id"] == decision.workspace_id == TENANT
    assert decision.metadata["decision_binding"]["workspace_id"] == TENANT


async def test_task_in_another_workspace_cannot_dispatch():
    harness = _harness()
    harness.tasks.create(_task())

    # One identifier: the tenant is the requested workspace, so the lookup is a
    # genuine out-of-scope read rather than a malformed envelope.
    result = await harness.dispatch(workspace_id="ws-other", tenant_id=None)

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == TASK_NOT_FOUND
    assert harness.recorder.methods == []


async def test_a_persisted_task_that_violates_the_invariant_cannot_dispatch():
    harness = _harness()
    invalid = _task(tenant_id="tenant-a", workspace_id=TENANT)
    harness.tasks.create(_task())
    harness.approve_plan(_task())
    # Defence in depth: even if a store ever answered with a row whose tenant and
    # workspace disagree, the handoff refuses it.
    harness.tasks.get = lambda *_args, **_kwargs: invalid

    result = await harness.dispatch(tenant_id=None)

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == TENANT_WORKSPACE_INVARIANT_VIOLATED
    assert result["task_tenant_id"] == "tenant-a"
    assert result["task_workspace_id"] == TENANT
    assert harness.recorder.methods == []


async def test_unscoped_or_anonymous_callers_are_refused():
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    anonymous = await harness.dispatch(actor_id="authenticated_user")
    assert anonymous["blocked_reason"] == "openhands_dispatch_scope_required"

    blank = await harness.dispatch(workspace_id="")
    assert blank["blocked_reason"] == "openhands_dispatch_scope_required"

    assert harness.recorder.methods == []


# ---------------------------------------------------------------------------
# The existing Director authorization contract is required
# ---------------------------------------------------------------------------


async def test_missing_durable_plan_review_blocks_the_handoff():
    harness = _harness()
    harness.tasks.create(_task())  # evidence approved, no durable review record

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == DURABLE_PLAN_APPROVAL_REQUIRED
    assert harness.recorder.methods == []


async def test_durable_plan_review_must_match_the_task_evidence():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.workspaces.record_plan_review(
        tenant_id=TENANT,
        workspace_id=TENANT,
        task_id=task.task_id,
        plan_digest="0" * 64,
        reviewer_id=REVIEWER,
        decision="approved",
    )

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == DURABLE_PLAN_APPROVAL_MISMATCH
    assert harness.recorder.methods == []


async def test_durable_plan_review_with_a_different_reviewer_blocks():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.workspaces.record_plan_review(
        tenant_id=TENANT,
        workspace_id=TENANT,
        task_id=task.task_id,
        plan_digest=str(_plan_review()["digest"]),
        reviewer_id="someone-else@example.com",
        decision="approved",
    )

    result = await harness.dispatch()

    assert result["blocked_reason"] == DURABLE_PLAN_APPROVAL_MISMATCH
    assert harness.recorder.methods == []


@pytest.mark.parametrize(
    "overrides,expected",
    [
        # ``queued`` already entered the internal build lane: a second external
        # execution of the same revision would duplicate work.
        ({"status": EngineeringTaskStatus.QUEUED}, TASK_STATE_NOT_DISPATCHABLE),
        ({"status": EngineeringTaskStatus.RUNNING}, TASK_STATE_NOT_DISPATCHABLE),
        (
            {"evidence": {"plan_review": _plan_review(state="submitted")}},
            "openhands_cloud_plan_not_approved",
        ),
        (
            {"evidence": {"plan_review": _plan_review(approved_digest="f" * 64)}},
            "openhands_cloud_plan_digest_mismatch",
        ),
        ({"metadata": {}}, "openhands_cloud_repository_binding_unverified"),
        (
            {"base_revision": "c" * 40},
            "openhands_cloud_repository_binding_unverified",
        ),
    ],
)
async def test_unapproved_or_unbound_tasks_cannot_dispatch(overrides, expected):
    harness = _harness()
    task = harness.tasks.create(_task(**overrides))
    harness.approve_plan(task)

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == expected
    assert result["missing_contract"]
    assert result["dispatched"] is False
    assert harness.recorder.methods == []


async def test_workflow_authorization_is_required():
    harness = _harness(authorized_actions=("enqueue_build",))
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch()

    assert result["blocked_reason"] == WORKFLOW_AUTHORIZATION_DENIED
    assert harness.recorder.methods == []


# ---------------------------------------------------------------------------
# Documented blocked states when a contract is missing
# ---------------------------------------------------------------------------


async def test_unregistered_action_contract_reports_the_exact_missing_contract():
    harness = _harness(register_contract=False)
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == CONTRACT_NOT_REGISTERED
    assert "kdo_engineering_openhands_dispatch" in result["missing_contract"]
    assert "requires_approval=True" in result["missing_contract"]
    assert harness.recorder.methods == []


async def test_contract_bound_to_another_service_is_refused():
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())
    other = Harness(recorder=Recorder())
    # The kernel's registered contract belongs to `harness.service`, not `other`.
    result = await harness.dispatch(openhands_service=other.service)

    assert result["blocked_reason"] == CONTRACT_SERVICE_MISMATCH
    assert harness.recorder.methods == []
    assert other.recorder.methods == []


async def test_missing_decision_gate_is_refused():
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())
    harness.kernel.decision_gate = None

    result = await harness.dispatch()

    assert result["blocked_reason"] == DECISION_GATE_REQUIRED
    assert harness.recorder.methods == []


async def test_missing_receipt_verifier_is_refused():
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch(receipt_verifier=None)

    assert result["blocked_reason"] == RECEIPT_VERIFIER_REQUIRED
    assert harness.recorder.methods == []


async def test_missing_dispatch_service_is_refused():
    harness = _harness()
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch(openhands_service=None)

    assert result["blocked_reason"] == SERVICE_UNAVAILABLE
    assert "OpenHandsDispatchService" in result["missing_contract"]


async def test_disabled_provider_is_refused_before_any_decision():
    harness = _harness(enabled=False)
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch()

    assert result["blocked_reason"] == PROVIDER_DISABLED
    assert result["missing_contract"] == "KDO_OPENHANDS_CLOUD_ENABLED"
    assert harness.recorder.methods == []


# ---------------------------------------------------------------------------
# Provider failures stay uncertain, never success, never auto-retried
# ---------------------------------------------------------------------------


async def test_a_clean_service_refusal_is_reported_as_a_failure_not_uncertain():
    from services.kdo_engineering_openhands_dispatch import OpenHandsDispatchError

    harness = _harness()
    task = harness.tasks.create(_task())
    harness.approve_plan(task)

    def refusing_dispatch(**_kwargs):
        raise OpenHandsDispatchError(
            "openhands_dispatch_task_state_not_dispatchable", category="conflict"
        )

    harness.service.dispatch = refusing_dispatch

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == DISPATCH_FAILED
    # Nothing external changed, so there is nothing to reconcile.
    assert "reconciliation_required" not in result
    assert result["dispatch_error"] == "openhands_dispatch_task_state_not_dispatchable"
    assert result["dispatched"] is False


async def test_ambiguous_provider_failure_is_uncertain_and_not_retried():
    transport = Recorder(httpx.ConnectTimeout("timed out"))
    harness = Harness(recorder=transport)
    harness.tasks.create(_task())
    harness.approve_plan(_task())

    result = await harness.dispatch()

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == OUTCOME_UNCERTAIN
    assert result["reconciliation_required"] is True
    assert result["dispatched"] is False
    assert len(transport.methods) == 1


# ---------------------------------------------------------------------------
# Intake: a Director need becomes a scoped engineering task (a proposal only)
# ---------------------------------------------------------------------------


def _mission_task_row(**overrides) -> dict:
    payload = {
        "mission_id": "mission-1",
        "workspace_id": TENANT,
        "scope_type": "workspace",
        "status": "pending",
        "description": "Add an evidence link to the monthly report",
        "capability": "software_engineering",
        "sector": "engineering",
        "success_criteria": [
            "The report links to the evidence bundle",
            "Tests cover the new link",
        ],
    }
    payload.update(overrides.pop("payload", {}))
    row = {
        "id": "task-abc",
        "workspace_id": TENANT,
        "scope_type": "workspace",
        "status": "pending",
        "payload": payload,
    }
    row.update(overrides)
    return row


async def test_intake_proposes_a_scoped_engineering_task():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row()})

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["status"] == "proposed"
    assert result["intake_status"] == "created"
    assert result["task_status"] == "proposed"
    assert result["provider_called"] is False
    assert result["dispatch_authorized"] is False
    assert result["execution_authority_granted"] is False
    assert result["verification_status"] == "not_verified"
    assert store.reads == [
        {"task_id": "task-abc", "workspace_id": TENANT, "mission_id": "mission-1"}
    ]

    stored = tasks.get(result["task_id"], tenant_id=TENANT, workspace_id=TENANT)
    assert stored.tenant_id == stored.workspace_id == TENANT
    assert stored.status is EngineeringTaskStatus.PROPOSED
    assert stored.objective == "Add an evidence link to the monthly report"
    assert stored.acceptance_criteria == (
        "The report links to the evidence bundle",
        "Tests cover the new link",
    )
    # Scope, repository and plan come from later trusted records, never intake.
    assert stored.repository_ref is None
    assert stored.base_revision is None
    assert "plan_review" not in stored.evidence
    assert stored.metadata["origin"] == "director_mission"
    assert stored.metadata["mission_id"] == "mission-1"
    assert stored.metadata["mission_task_id"] == "task-abc"
    assert stored.authority_granted is False
    assert stored.execution_requested is False
    assert stored.provider_called is False


async def test_intake_is_idempotent():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row()})
    kwargs = {
        "store": store,
        "tasks_repo": tasks,
        "mission_id": "mission-1",
        "task_id": "task-abc",
        "workspace_id": TENANT,
        "actor_id": OPERATOR,
    }

    first = await intake_engineering_need_from_mission(**kwargs)
    second = await intake_engineering_need_from_mission(**kwargs)

    assert first["task_id"] == second["task_id"]
    assert first["task_fingerprint"] == second["task_fingerprint"]
    assert second["intake_status"] == "existing"
    assert len(tasks.list_scope(tenant_id=TENANT, workspace_id=TENANT)) == 1


async def test_intake_ignores_authority_and_repository_fields_in_the_payload():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore(
        {
            "task-abc": _mission_task_row(
                payload={
                    "repository_ref": "https://github.com/evil/repo.git",
                    "base_revision": "d" * 40,
                    "repository_binding": _binding(repository_full_name="evil/repo"),
                    "authority_granted": True,
                    "execution_requested": True,
                    "approved": True,
                    "plan_review": _plan_review(),
                }
            )
        }
    )

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    stored = tasks.get(result["task_id"], tenant_id=TENANT, workspace_id=TENANT)
    assert stored.repository_ref is None
    assert stored.base_revision is None
    assert "repository_binding" not in stored.metadata
    assert "plan_review" not in stored.evidence
    assert stored.authority_granted is False
    assert stored.execution_requested is False
    assert stored.status is EngineeringTaskStatus.PROPOSED


async def test_intake_refuses_a_tenant_that_differs_from_the_workspace():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row()})

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        tenant_id="tenant-other",
        actor_id=OPERATOR,
    )

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == TENANT_WORKSPACE_MISMATCH
    assert store.reads == []
    assert tasks.list_scope(tenant_id=TENANT, workspace_id=TENANT) == []


async def test_intake_defaults_tenant_to_the_workspace_identifier():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row()})

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        tenant_id=None,
        actor_id=OPERATOR,
    )

    stored = tasks.get(result["task_id"], tenant_id=TENANT, workspace_id=TENANT)
    assert stored.tenant_id == stored.workspace_id == TENANT


async def test_intake_of_a_task_outside_the_workspace_scope_is_refused():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row(workspace_id="ws-other")})

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == "director_mission_task_not_found"
    assert tasks.list_scope(tenant_id=TENANT, workspace_id=TENANT) == []


def test_intake_rejects_an_inconsistent_mission_task_row():
    row = _mission_task_row(workspace_id="ws-other")

    result = engineering_task_from_mission_task(
        mission_task=row,
        mission_id="mission-1",
        tenant_id=TENANT,
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == MISSION_TASK_SCOPE_MISMATCH


def test_intake_requires_acceptance_criteria():
    result = engineering_task_from_mission_task(
        mission_task=_mission_task_row(payload={"success_criteria": []}),
        mission_id="mission-1",
        tenant_id=TENANT,
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["blocked_reason"] == MISSION_TASK_CRITERIA_REQUIRED


def test_intake_requires_an_objective():
    result = engineering_task_from_mission_task(
        mission_task=_mission_task_row(payload={"description": "", "title": ""}),
        mission_id="mission-1",
        tenant_id=TENANT,
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["blocked_reason"] == MISSION_TASK_OBJECTIVE_REQUIRED


async def test_intake_rejects_an_anonymous_actor():
    tasks = SQLiteEngineeringTaskRepository()
    store = FakeMissionStore({"task-abc": _mission_task_row()})

    result = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id="authenticated_user",
    )

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == "openhands_dispatch_scope_required"
    assert store.reads == []


async def test_intake_without_a_store_contract_reports_the_missing_contract():
    result = await intake_engineering_need_from_mission(
        store=object(),
        tasks_repo=SQLiteEngineeringTaskRepository(),
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )

    assert result["blocked_reason"] == "director_mission_task_not_found"
    assert "get_workspace_task" in result["missing_contract"]


async def test_an_intaken_proposal_alone_cannot_dispatch():
    harness = _harness()
    store = FakeMissionStore({"task-abc": _mission_task_row()})
    intake = await intake_engineering_need_from_mission(
        store=store,
        tasks_repo=harness.tasks,
        mission_id="mission-1",
        task_id="task-abc",
        workspace_id=TENANT,
        actor_id=OPERATOR,
    )
    assert intake["status"] == "proposed"

    result = await harness.dispatch(task_id=intake["task_id"])

    assert result["status"] == "blocked"
    assert result["blocked_reason"] == TASK_STATE_NOT_DISPATCHABLE
    assert harness.recorder.methods == []


def test_intake_conflict_reason_is_used_for_unreadable_stores():
    class ExplodingRepo:
        def get(self, *_args, **_kwargs):
            raise RuntimeError("store down")

        def create(self, *_args, **_kwargs):
            raise AssertionError("create must not be reached")

    async def run():
        return await intake_engineering_need_from_mission(
            store=FakeMissionStore({"task-abc": _mission_task_row()}),
            tasks_repo=ExplodingRepo(),
            mission_id="mission-1",
            task_id="task-abc",
            workspace_id=TENANT,
            actor_id=OPERATOR,
        )

    result = __import__("asyncio").run(run())
    assert result["blocked_reason"] == INTAKE_CONFLICT


# ---------------------------------------------------------------------------
# The contract itself
# ---------------------------------------------------------------------------


def test_contract_is_high_risk_inline_and_decision_bound():
    harness = Harness()
    contract = harness.kernel.get_contract_metadata(OPENHANDS_DISPATCH_ACTION_TYPE)

    assert contract["risk_level"] == "high"
    assert contract["requires_approval"] is True
    assert contract["inline_with_decision"] is True
    assert contract["decision_action"] == OPENHANDS_DISPATCH_ACTION_TYPE
    assert "plan_digest" in contract["required_parameters"]
    assert "base_revision" in contract["required_parameters"]


def test_contract_cannot_be_registered_twice():
    harness = Harness()

    with pytest.raises(ValueError, match="already_registered"):
        register_openhands_dispatch_contract(harness.kernel, harness.service)


async def test_autorun_is_decided_at_the_authorization_boundary():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.approve_plan(task)

    await harness.dispatch(autorun=False)

    body = json.loads(harness.recorder.requests[0].content)
    assert body["initial_message"]["run"] is False


async def test_the_decision_is_bound_to_the_plan_digest_and_reviewer():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.approve_plan(task)

    await harness.dispatch()

    decision = harness.gate.get(
        next(iter(harness.gate._decisions))
    )
    binding = decision.metadata["decision_binding"]
    assert binding["kind"] == "director_handoff"
    assert binding["action_name"] == OPENHANDS_DISPATCH_ACTION_TYPE
    assert binding["workspace_id"] == TENANT
    assert binding["approved_by"] == REVIEWER
    assert decision.metadata["plan_digest"] == _plan_review()["digest"]
    assert decision.metadata["base_revision"] == BASE_REVISION
    # The high-risk parameter digest must cover the approved revision.
    from core.decision_gate import DecisionGate

    expected = {
        "tenant_id": TENANT,
        "workspace_id": TENANT,
        "task_id": "task-1",
        "agent_id": "kdo-engineering-openhands-dispatch",
        "tool_name": "openhands-cloud-dispatch",
        "plan_digest": _plan_review()["digest"],
        "base_revision": BASE_REVISION,
        "repository_full_name": REPO_FULL_NAME,
        "approved_by": REVIEWER,
        "autorun": True,
    }
    assert decision.metadata["action_parameter_digest"] == (
        DecisionGate.canonical_parameter_digest(expected)
    )


async def test_a_provider_projection_that_claims_authority_is_rejected():
    harness = _harness()
    task = harness.tasks.create(_task())
    harness.approve_plan(task)

    def claiming_dispatch(**_kwargs):
        return {
            "status": "conversation_recorded",
            "task_id": "task-1",
            "task_revision": 4,
            "plan_digest": _plan_review()["digest"],
            "repository_full_name": REPO_FULL_NAME,
            "base_revision": BASE_REVISION,
            "agent_loop_started": True,
            "link": {
                "start_task_id": START_TASK_ID,
                "app_conversation_id": CONVERSATION_ID,
                "sandbox_id": "sandbox-abc123",
            },
            "dispatch_authorized": True,
            "execution_authority_granted": True,
            "publish_authorized": True,
            "authoritative": True,
            "verification_status": "verified",
        }

    harness.service.dispatch = claiming_dispatch

    result = await harness.dispatch()

    # A conversation may exist, so this is reconciled rather than retried, and
    # it is never reported as an authorized or authoritative success.
    assert result["status"] == "blocked"
    assert result["blocked_reason"] == OUTCOME_UNCERTAIN
    assert result["reconciliation_required"] is True
    assert result["dispatch_error"] == "openhands_dispatch_authority_claim_rejected"
    assert result["dispatched"] is False
    assert result["dispatch_authorized"] is False
    assert result["execution_authority_granted"] is False
