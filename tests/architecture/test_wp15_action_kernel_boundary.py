"""WP15 Action Kernel connector-boundary regression tests."""
from __future__ import annotations

from types import SimpleNamespace
import inspect

import pytest

from core.request_context import RequestContext, clear_request_context, set_request_context
from services.action_kernel import ActionContract, ActionKernel


class RecordingExecutor:
    def __init__(self):
        self.calls = 0

    async def execute(self, **kwargs):
        self.calls += 1
        result = kwargs["operation"]()
        if inspect.isawaitable(result):
            result = await result
        return {
            "status": "succeeded",
            "execution_id": "execution-wp15",
            "output": result if isinstance(result, dict) else {},
        }


def _context():
    return RequestContext(
        principal_id="authenticated-operator-7",
        workspace_id="workspace-wp15",
        role="operator",
        permissions=("write",),
        principal_type="human",
        auth_method="supabase_jwt",
    )


def _kernel(*, authorizer=None, handler_calls=None):
    calls = handler_calls if handler_calls is not None else []
    kernel = ActionKernel(allow_in_memory=True, connector_authorizer=authorizer)
    executor = RecordingExecutor()
    kernel.executor = executor

    async def handler(parameters, intent):
        calls.append((dict(parameters), intent))
        return {"provider_result": "ok"}

    kernel.register(ActionContract(
        action_type="wp15_connector_publish",
        risk_level="medium",
        handler=handler,
        connector_key="facebook",
        connector_action="publish",
    ))
    return kernel, executor, calls


@pytest.mark.asyncio
async def test_connector_execution_fails_closed_without_authoritative_resolver(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        kernel, executor, calls = _kernel()
        result = await kernel.execute(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={"caption": "hello"},
            risk_level="medium",
            idempotency_key="wp15-no-resolver",
        )
        assert result["status"] == "approval_required"
        assert result["output"]["code"] == "connector_governance_denied"
        assert "authoritative_connector_governance_unavailable" in result["output"]["reason"]
        assert executor.calls == 0
        assert calls == []
    finally:
        clear_request_context()


@pytest.mark.asyncio
async def test_connector_boundary_uses_authenticated_requester_and_contract_risk(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        observed = []

        def authorize(invocation):
            observed.append(invocation)
            return SimpleNamespace(
                allowed=True,
                reason="connector_authorized",
                execution_authority_granted=False,
            )

        kernel, executor, calls = _kernel(authorizer=authorize)
        result = await kernel.execute(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={
                "caption": "hello",
                # Caller attempts to forge the reserved identity snapshot.
                "_kdo_connector_requester": {
                    "principal_id": "attacker",
                    "workspace_id": "workspace-other",
                    "principal_type": "human",
                    "auth_method": "supabase_jwt",
                },
            },
            risk_level="medium",
            idempotency_key="wp15-trusted-requester",
        )

        assert result["status"] == "succeeded"
        assert executor.calls == 1
        assert len(calls) == 1
        assert "_kdo_connector_requester" not in calls[0][0]
        assert "_kdo_connector_requester" not in calls[0][1].parameters
        assert len(observed) == 1
        assert observed[0].requested_by == "authenticated-operator-7"
        assert observed[0].workspace_id == "workspace-wp15"
        assert observed[0].connector_key == "facebook"
        assert observed[0].action == "publish"
        assert observed[0].risk == "medium"
    finally:
        clear_request_context()


@pytest.mark.asyncio
async def test_connector_boundary_rejects_resolver_that_claims_execution_authority(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        def authorize(_invocation):
            return SimpleNamespace(
                allowed=True,
                reason="incorrect_authority",
                execution_authority_granted=True,
            )

        kernel, executor, calls = _kernel(authorizer=authorize)
        result = await kernel.execute(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={"caption": "hello"},
            risk_level="medium",
            idempotency_key="wp15-no-authority-escalation",
        )
        assert result["status"] == "approval_required"
        assert "must_not_grant_execution_authority" in result["output"]["reason"]
        assert executor.calls == 0
        assert calls == []
    finally:
        clear_request_context()



@pytest.mark.asyncio
async def test_durable_outbox_revalidates_signed_requester_before_provider_handler(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        observed = []

        def authorize(invocation):
            observed.append(invocation)
            return SimpleNamespace(
                allowed=True,
                reason="connector_authorized",
                execution_authority_granted=False,
            )

        kernel, executor, calls = _kernel(authorizer=authorize)
        accepted = await kernel.enqueue(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={
                "caption": "queued",
                "_kdo_connector_requester": {"principal_id": "forged"},
            },
            risk_level="medium",
            idempotency_key="wp15-durable-requester",
        )
        assert accepted["accepted"] is True
        row = kernel._memory_intents[accepted["intent_id"]]
        assert row["parameters"]["_kdo_connector_requester"]["principal_id"] == "authenticated-operator-7"

        result = await kernel.process_outbox_row(row)

        assert result["status"] == "succeeded"
        assert executor.calls == 1
        assert len(observed) == 1
        assert observed[0].requested_by == "authenticated-operator-7"
        assert len(calls) == 1
        assert "_kdo_connector_requester" not in calls[0][0]
        assert "_kdo_connector_requester" not in calls[0][1].parameters
    finally:
        clear_request_context()


@pytest.mark.asyncio
async def test_durable_outbox_rejects_tampered_requester_snapshot_before_handler(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        observed = []

        def authorize(invocation):
            observed.append(invocation)
            return SimpleNamespace(allowed=True, execution_authority_granted=False)

        kernel, executor, calls = _kernel(authorizer=authorize)
        accepted = await kernel.enqueue(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={"caption": "queued"},
            risk_level="medium",
            idempotency_key="wp15-tampered-requester",
        )
        row = kernel._memory_intents[accepted["intent_id"]]
        row["parameters"]["_kdo_connector_requester"]["principal_id"] = "attacker"

        result = await kernel.process_outbox_row(row)

        assert result["status"] == "approval_required"
        assert result["output"]["code"] == "connector_governance_denied"
        assert "signature_invalid" in result["output"]["reason"]
        assert executor.calls == 0
        assert observed == []
        assert calls == []
    finally:
        clear_request_context()



@pytest.mark.asyncio
async def test_worker_with_connector_governance_disabled_rejects_signed_connector_row(monkeypatch):
    monkeypatch.setenv("KDO_ACTION_REQUESTER_CONTEXT_HMAC_KEY", "test-key-material-that-is-at-least-32-bytes")
    clear_request_context()
    set_request_context(_context())
    try:
        admitted, _executor, _calls = _kernel(authorizer=lambda _invocation: SimpleNamespace(
            allowed=True, execution_authority_granted=False
        ))
        accepted = await admitted.enqueue(
            workspace_id="workspace-wp15",
            action_type="wp15_connector_publish",
            parameters={"caption": "queued"},
            risk_level="medium",
            idempotency_key="wp15-worker-config-mismatch",
        )
        row = admitted._memory_intents[accepted["intent_id"]]

        unconfigured = ActionKernel(allow_in_memory=True)
        handler_calls = []

        async def handler(parameters, intent):
            handler_calls.append(parameters)
            return {"provider_result": "must-not-run"}

        unconfigured.register(ActionContract(
            action_type="wp15_connector_publish",
            risk_level="medium",
            handler=handler,
        ))
        result = await unconfigured.process_outbox_row(row)

        assert result["status"] == "approval_required"
        assert result["output"]["code"] == "connector_governance_denied"
        assert "configuration_mismatch" in result["output"]["reason"]
        assert handler_calls == []
    finally:
        clear_request_context()
