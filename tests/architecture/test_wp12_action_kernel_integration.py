"""WP-12 autonomy policy is enforced by the existing Action Kernel."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.action_kernel import ActionContract, ActionKernel


def policy(*, level="L2", risk_ceiling="medium", allowed_actions=("content_adjust_mix",)):
    return {
        "policy": {
            "level": level,
            "risk_ceiling": risk_ceiling,
            "policy_version": "test-policy-v1",
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "enabled": True,
            "revoked": False,
        },
        "allowed_actions": list(allowed_actions),
    }


@pytest.mark.asyncio
async def test_action_kernel_denies_actions_outside_workspace_autonomy_allowlist():
    called = []
    kernel = ActionKernel(
        allow_in_memory=True,
        autonomy_policy_resolver=lambda workspace_id: policy(),
    )
    kernel.register(ActionContract(
        action_type="content_publish",
        risk_level="low",
        handler=lambda params, intent: called.append(intent.action_type)
        or {"status": "succeeded", "provider_object_id": "post-1"},
    ))

    result = await kernel.execute(
        workspace_id="ws-1",
        action_type="content_publish",
        parameters={"brand_id": "brand-1"},
        risk_level="low",
        source="test",
        idempotency_key="wp12-deny-1",
    )

    assert result["status"] == "governance_required"
    assert result["output"]["code"] == "autonomy_policy_denied"
    assert result["output"]["autonomy_decision"]["reason"] == "autonomy_action_not_allowlisted"
    assert called == []


@pytest.mark.asyncio
async def test_action_kernel_enforces_contract_risk_ceiling_before_decision_gate():
    called = []
    kernel = ActionKernel(
        allow_in_memory=True,
        autonomy_policy_resolver=lambda workspace_id: policy(
            level="L2",
            risk_ceiling="medium",
            allowed_actions=("finance_payment",),
        ),
    )
    kernel.register(ActionContract(
        action_type="finance_payment",
        risk_level="critical",
        requires_approval=True,
        handler=lambda params, intent: called.append(intent.action_type)
        or {"status": "succeeded", "provider_object_id": "payment-1"},
    ))

    result = await kernel.execute(
        workspace_id="ws-1",
        action_type="finance_payment",
        parameters={"payment_id": "payment-1"},
        risk_level="critical",
        source="test",
        idempotency_key="wp12-deny-2",
    )

    assert result["status"] == "governance_required"
    assert result["output"]["autonomy_decision"]["reason"] == "autonomy_risk_exceeds_policy"
    assert called == []


@pytest.mark.asyncio
async def test_action_kernel_allows_bounded_action_but_keeps_existing_receipt_boundary():
    called = []
    kernel = ActionKernel(
        allow_in_memory=True,
        autonomy_policy_resolver=lambda workspace_id: policy(),
    )
    kernel.register(ActionContract(
        action_type="content_adjust_mix",
        risk_level="low",
        handler=lambda params, intent: called.append(intent.action_type)
        or {"status": "succeeded", "provider_object_id": "brand-1"},
    ))

    result = await kernel.execute(
        workspace_id="ws-1",
        action_type="content_adjust_mix",
        parameters={"brand_id": "brand-1"},
        risk_level="low",
        source="test",
        idempotency_key="wp12-allow-1",
    )

    assert result["status"] == "succeeded"
    assert called == ["content_adjust_mix"]
    assert result["intent_id"]
