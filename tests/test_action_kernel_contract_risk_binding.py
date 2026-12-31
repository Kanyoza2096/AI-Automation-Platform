"""Action Kernel risk floors come from registered contracts, not caller labels."""
from types import SimpleNamespace

import pytest

from core.decision_gate import DecisionGateError
from services.action_kernel import ActionContract, ActionKernel


class _Gate:
    def require_for_action(self, *args, **kwargs):
        return SimpleNamespace(metadata={})


def _kernel_and_contract(contract_risk):
    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=_Gate())
    contract = ActionContract(
        action_type="publish_content",
        risk_level=contract_risk,
        handler=lambda **kwargs: {"ok": True},
        decision_action="publish",
    )
    return kernel, contract


def test_high_risk_contract_requires_digest_even_when_caller_labels_low():
    kernel, contract = _kernel_and_contract("high")

    with pytest.raises(DecisionGateError, match="parameter-bound"):
        kernel._require_durable_decision(
            decision_id="decision-a",
            contract=contract,
            action_type="publish_content",
            workspace_id="ws-a",
            parameters={"caption": "original"},
            risk_level="low",
            fresh=False,
        )


def test_critical_contract_requires_digest_even_when_caller_labels_medium():
    kernel, contract = _kernel_and_contract("critical")

    with pytest.raises(DecisionGateError, match="parameter-bound"):
        kernel._require_durable_decision(
            decision_id="decision-a",
            contract=contract,
            action_type="publish_content",
            workspace_id="ws-a",
            parameters={"caption": "original"},
            risk_level="medium",
            fresh=False,
        )


def test_medium_contract_does_not_require_high_risk_digest():
    kernel, contract = _kernel_and_contract("medium")

    kernel._require_durable_decision(
        decision_id="decision-a",
        contract=contract,
        action_type="publish_content",
        workspace_id="ws-a",
        parameters={"caption": "original"},
        risk_level="medium",
        fresh=False,
    )
