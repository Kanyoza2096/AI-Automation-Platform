"""Regression tests for strict inline governed-action authorization."""
from __future__ import annotations

import inspect
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.decision_gate import DecisionGate, DecisionGateError, DecisionSource, PlatformSystemIssuer
from services.action_kernel import ActionContract, ActionKernel


class RecordingExecutor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, **kwargs):
        self.calls += 1
        result = kwargs["operation"]()
        if inspect.isawaitable(result):
            result = await result
        return {
            "status": "succeeded",
            "execution_id": "execution-test",
            "output": result if isinstance(result, dict) else {"result": result},
        }


def build_kernel(*, decision_action: str | None = "publish"):
    gate = DecisionGate()
    kernel = ActionKernel(allow_in_memory=True, decision_gate=gate)
    executor = RecordingExecutor()
    kernel.executor = executor
    handler_calls = []

    async def handler(parameters, intent):
        handler_calls.append((parameters, intent))
        return {"ok": True, "outcome": "succeeded"}

    kernel.register(
        ActionContract(
            action_type="publish_test",
            risk_level="high",
            required_parameters=("decision_id",),
            requires_approval=True,
            inline_with_decision=True,
            decision_action=decision_action,
            handler=handler,
        )
    )
    return kernel, gate, executor, handler_calls


async def execute(
    kernel,
    decision_id: str,
    *,
    parameter_decision_id: str | None = None,
    parameters: dict | None = None,
):
    payload = {
        "decision_id": (
            parameter_decision_id
            if parameter_decision_id is not None
            else decision_id
        )
    }
    payload.update(parameters or {})
    return await kernel.execute(
        workspace_id="workspace-a",
        action_type="publish_test",
        parameters=payload,
        risk_level="high",
        decision_id=decision_id,
        idempotency_key=f"test-{decision_id}-{sorted((parameters or {}).items())}",
        source="director-test",
    )


def issue(
    gate: DecisionGate,
    *,
    workspace_id: str = "workspace-a",
    action_name: str = "publish",
    approved: bool = True,
    parameters: dict | None = None,
):
    kwargs = {}
    if workspace_id == "platform":
        kwargs = {
            "trusted_system_issuer": PlatformSystemIssuer("recovery_guardian.governed_recovery"),
            "target_workspace_ids": ("workspace-a",),
        }
    return gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=workspace_id,
        action_name=action_name,
        approved=approved,
        reason="test authorization",
        parameter_digest=DecisionGate.canonical_parameter_digest(parameters or {}),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_unknown_decision_is_rejected_before_intent_or_handler():
    kernel, _gate, executor, handler_calls = build_kernel()

    result = await execute(kernel, "decision-does-not-exist")

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []
    assert kernel._memory_intents == {}


@pytest.mark.asyncio
async def test_unapproved_decision_is_rejected():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate, approved=False)

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert executor.calls == 0
    assert handler_calls == []


@pytest.mark.asyncio
async def test_decision_for_another_action_is_rejected():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate, action_name="delete")

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert executor.calls == 0
    assert handler_calls == []


@pytest.mark.asyncio
async def test_decision_for_another_workspace_is_rejected():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate, workspace_id="workspace-b")

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert executor.calls == 0
    assert handler_calls == []


@pytest.mark.asyncio
async def test_decision_argument_must_match_handler_parameter():
    kernel, gate, executor, handler_calls = build_kernel()
    argument_decision = issue(gate)
    parameter_decision = issue(gate)

    result = await execute(
        kernel,
        argument_decision.decision_id,
        parameter_decision_id=parameter_decision.decision_id,
    )

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []


def test_inline_governed_contract_without_action_binding_is_rejected_at_registration():
    with pytest.raises(ValueError, match="requires decision_action"):
        build_kernel(decision_action=None)


@pytest.mark.asyncio
async def test_approved_action_and_workspace_bound_decision_executes():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate)

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "succeeded"
    assert executor.calls == 1
    assert len(handler_calls) == 1


@pytest.mark.asyncio
async def test_platform_decision_can_authorize_platform_wide_action_in_workspace():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate, workspace_id="platform")

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "succeeded"
    assert executor.calls == 1
    assert len(handler_calls) == 1


@pytest.mark.asyncio
async def test_high_risk_inline_unbound_decision_is_refused_before_handler():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-a",
        action_name="publish",
        approved=True,
        reason="unbound high-risk approval",
    )

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []


@pytest.mark.asyncio
async def test_trusted_policy_marker_is_not_an_unbound_high_risk_bypass():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-a",
        action_name="publish",
        approved=True,
        metadata={"parameter_binding": "trusted_server_policy"},
    )

    result = await execute(kernel, decision.decision_id)

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []


@pytest.mark.asyncio
async def test_exact_parameter_bound_digest_executes_inline():
    kernel, gate, executor, handler_calls = build_kernel()
    parameters = {"caption": "hello"}
    decision = issue(gate, parameters=parameters)

    result = await execute(kernel, decision.decision_id, parameters=parameters)

    assert result["status"] == "succeeded"
    assert executor.calls == 1
    assert len(handler_calls) == 1


@pytest.mark.asyncio
async def test_tampered_inline_payload_is_refused_before_handler():
    kernel, gate, executor, handler_calls = build_kernel()
    decision = issue(gate, parameters={"caption": "hello"})

    result = await execute(kernel, decision.decision_id, parameters={"caption": "tampered"})

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []


class _DecisionResult:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return self


class _DecisionQuery:
    def __init__(self, store):
        self.store = store
        self.filters = {}
        self.limit_value = None
        self.upsert_row = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def upsert(self, row, **_kwargs):
        self.upsert_row = dict(row)
        return self

    def execute(self):
        if self.upsert_row is not None:
            row = self.upsert_row
            self.store.rows[row["decision_id"]] = row
            return _DecisionResult([row])
        rows = [
            row for row in self.store.rows.values()
            if all(row.get(key) == value for key, value in self.filters.items())
        ]
        if self.limit_value is not None:
            rows = rows[:self.limit_value]
        return _DecisionResult(rows)


class _DecisionStore:
    def __init__(self):
        self.rows = {}

    def table(self, name):
        assert name == "decisions"
        return _DecisionQuery(self)


@pytest.mark.asyncio
async def test_inline_execution_rechecks_persisted_revocation_not_stale_cache():
    store = _DecisionStore()
    gate = DecisionGate(supabase_client=store)
    kernel = ActionKernel(allow_in_memory=True, decision_gate=gate)
    executor = RecordingExecutor()
    kernel.executor = executor
    handler_calls = []

    async def handler(parameters, intent):
        handler_calls.append((parameters, intent))
        return {"ok": True}

    kernel.register(
        ActionContract(
            action_type="publish_test",
            risk_level="high",
            required_parameters=("decision_id",),
            requires_approval=True,
            inline_with_decision=True,
            decision_action="publish",
            handler=handler,
        )
    )
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="workspace-a",
        action_name="publish",
        approved=True,
        parameter_digest=gate.canonical_parameter_digest({}),
    )
    # The process cache still has the approved object; another process has
    # already persisted a revocation in the authoritative decision row.
    store.rows[decision.decision_id]["metadata"]["revoked"] = True

    result = await kernel.execute(
        workspace_id="workspace-a",
        action_type="publish_test",
        parameters={"decision_id": decision.decision_id},
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key="revoked-inline-decision",
        source="director-test",
    )

    assert result["status"] == "approval_required"
    assert result["output"]["code"] == "decision_authorization_invalid"
    assert executor.calls == 0
    assert handler_calls == []
    assert kernel._memory_intents == {}


def test_decision_consumption_is_idempotent_only_for_the_same_action_intent():
    gate = DecisionGate()
    decision = issue(gate, parameters={"caption": "hello"})

    first = gate.consume_for_action(
        decision.decision_id,
        action_name="publish",
        workspace_id="workspace-a",
        parameters={"caption": "hello"},
        consumption_key="intent-a",
    )
    replay = gate.consume_for_action(
        decision.decision_id,
        action_name="publish",
        workspace_id="workspace-a",
        parameters={"caption": "hello"},
        consumption_key="intent-a",
    )

    assert first["allowed"] is True
    assert first["replayed"] is False
    assert replay["allowed"] is True
    assert replay["replayed"] is True

    with pytest.raises(DecisionGateError, match="already been consumed"):
        gate.consume_for_action(
            decision.decision_id,
            action_name="publish",
            workspace_id="workspace-a",
            parameters={"caption": "hello"},
            consumption_key="intent-b",
        )


def test_concurrent_decision_consumers_for_different_intents_have_one_winner():
    gate = DecisionGate()
    decision = issue(gate, parameters={"caption": "one operation"})

    def attempt(consumer_key):
        try:
            result = gate.consume_for_action(
                decision.decision_id,
                action_name="publish",
                workspace_id="workspace-a",
                parameters={"caption": "one operation"},
                consumption_key=consumer_key,
            )
            return result["allowed"] is True
        except DecisionGateError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ("intent-left", "intent-right")))

    assert sorted(results) == [False, True]
