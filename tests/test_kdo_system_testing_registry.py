from __future__ import annotations

from services.kdo_system_testing_registry import (
    ADAPTERS,
    COMPONENTS,
    VALID_OUTCOMES,
    discover,
    run_all_adapters,
    validate_registry,
)


def test_registry_is_valid_and_covers_whole_kdo():
    report = validate_registry()
    assert report["valid"] is True
    assert report["problems"] == []
    assert report["components"] >= 8
    assert report["adapters"] >= 8


def test_every_component_has_adapter_and_contract_fields():
    component_ids = {component.component_id for component in COMPONENTS}
    adapter_components = {adapter.component_id for adapter in ADAPTERS}
    assert component_ids == adapter_components
    for adapter in ADAPTERS:
        contract = adapter.to_dict()
        for field in (
            "prerequisites",
            "environment",
            "risk",
            "permissions",
            "timeout_seconds",
            "cleanup",
            "evidence",
        ):
            assert field in contract, f"{adapter.adapter_id}:{field}_missing"
        assert contract["timeout_seconds"] > 0
        assert contract["risk"] in {"none", "low", "medium", "high", "critical"}


def test_adapter_outcomes_never_report_pass_without_evidence():
    report = run_all_adapters()
    assert report["results"]
    for outcome in report["results"]:
        assert outcome["status"] in VALID_OUTCOMES
        if outcome["status"] == "passed":
            assert outcome.get("evidence") or outcome.get("detail")


def test_discover_is_deterministic_and_read_only():
    first = discover()
    second = discover()
    assert first["components"] == second["components"]
    assert first["adapters"] == second["adapters"]
    assert first["validation"]["valid"] is True
