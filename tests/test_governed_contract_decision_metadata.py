"""Contract audit: every inline_with_decision contract binds a decision action.

An inline contract executes on the strength of a DecisionGate decision. Without
a non-empty decision_action the Action Kernel cannot resolve which decision is
authoritative, so the contract must fail closed at registration. This test
audits every registered inline contract and every sector contract spec.
"""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from services.action_kernel import ActionContract, ActionKernel, build_default_action_kernel
from services.kdo_engineering_worker_authorization import (
    ACTION_TYPE,
    CouncilActionKernelWorkerAuthorizer,
)
from services.sector_brand_schedule_execution import (
    BRAND_UPDATE_POSTING_SCHEDULE,
    register_brand_schedule_action,
)

ROOT = Path(__file__).resolve().parents[1]


class _FakeDurableDB:
    def table(self, _name):
        return self

    def rpc(self, *_args, **_kwargs):
        return self

    def execute(self):
        return type("Result", (), {"data": []})()


def _inline_spec_dicts():
    """Yield (label, spec) for every module-level inline contract spec."""
    for path in sorted((ROOT / "services").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        if '"inline_with_decision": True' not in text:
            continue
        module = importlib.import_module(f"services.{path.stem}")
        for name in dir(module):
            if not (name.endswith("_SPEC") or name.endswith("_SPECS")):
                continue
            value = getattr(module, name)
            if not isinstance(value, dict):
                continue
            if value and all(isinstance(v, dict) for v in value.values()):
                for key, spec in value.items():
                    if isinstance(spec, dict) and spec.get("inline_with_decision") is True:
                        yield f"{module.__name__}.{name}[{key}]", spec
            elif value.get("inline_with_decision") is True:
                yield f"{module.__name__}.{name}", value


def test_registration_rejects_inline_contract_without_decision_action():
    kernel = ActionKernel(None, allow_in_memory=True)
    with pytest.raises(ValueError, match="requires decision_action"):
        kernel.register(
            ActionContract(
                action_type="unbound_inline_action",
                risk_level="high",
                requires_approval=True,
                inline_with_decision=True,
                handler=lambda *_: {"status": "succeeded"},
            )
        )


def test_registration_accepts_inline_contract_with_decision_action():
    kernel = ActionKernel(None, allow_in_memory=True)
    kernel.register(
        ActionContract(
            action_type="bound_inline_action",
            risk_level="high",
            requires_approval=True,
            inline_with_decision=True,
            decision_action="bound_inline_action",
            handler=lambda *_: {"status": "succeeded"},
        )
    )
    metadata = kernel.get_contract_metadata("bound_inline_action")
    assert metadata["decision_action"] == "bound_inline_action"


def test_default_kernel_inline_contracts_declare_decision_action():
    kernel = build_default_action_kernel(allow_in_memory=True)
    inline = []
    for action_type in kernel.registered_action_types():
        metadata = kernel.get_contract_metadata(action_type)
        if metadata.get("inline_with_decision"):
            inline.append(metadata)
            assert isinstance(metadata.get("decision_action"), str)
            assert metadata["decision_action"].strip()
    assert inline, "expected at least one inline contract in the default kernel"


def test_brand_schedule_contract_declares_decision_action():
    kernel = ActionKernel(None, allow_in_memory=True)
    register_brand_schedule_action(kernel)
    metadata = kernel.get_contract_metadata(BRAND_UPDATE_POSTING_SCHEDULE)
    assert metadata["inline_with_decision"] is True
    assert metadata["decision_action"] == BRAND_UPDATE_POSTING_SCHEDULE


def test_engineering_worker_contract_declares_decision_action():
    kernel = ActionKernel(_FakeDurableDB(), allow_in_memory=False)
    CouncilActionKernelWorkerAuthorizer(kernel)
    metadata = kernel.get_contract_metadata(ACTION_TYPE)
    assert metadata["inline_with_decision"] is True
    assert metadata["decision_action"] == ACTION_TYPE


def test_all_sector_inline_specs_declare_a_matching_decision_action():
    specs = list(_inline_spec_dicts())
    assert specs, "expected to discover sector inline contract specs"
    for label, spec in specs:
        decision_action = spec.get("decision_action")
        assert isinstance(decision_action, str) and decision_action.strip(), label
        assert decision_action == spec.get("action_type"), label
