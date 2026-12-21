"""Universal workspace-scoped content routing eligibility.

The retired per-brand allowlist must have no effect. Eligibility comes from the
authoritative brand record's workspace and active status.
"""

from types import SimpleNamespace

from services.content_routing import (
    LEGACY_BRAND_ALLOWLIST_ENV,
    ROUTING_FLAG,
    evaluate_brand_content_eligibility,
)


def _brand(brand_id="brand-arbitrary-new", workspace_id="workspace-a", status="active"):
    return SimpleNamespace(id=brand_id, workspace_id=workspace_id, status=status)


def test_active_brand_is_eligible_without_allowlist_or_env(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)
    monkeypatch.delenv(LEGACY_BRAND_ALLOWLIST_ENV, raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand(), workspace_id="workspace-a", entry_point="test",
    )

    assert decision.eligible is True
    assert decision.reason_code == "active_brand_in_workspace"
    assert decision.publishing_authority is False


def test_retired_brand_allowlist_does_not_gate_eligibility(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "true")
    monkeypatch.setenv(LEGACY_BRAND_ALLOWLIST_ENV, "brand-some-old-pilot")

    decision = evaluate_brand_content_eligibility(
        _brand("brand-arbitrary-new"), workspace_id="workspace-a",
    )

    assert decision.eligible is True


def test_explicit_global_kill_switch_holds_every_brand(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "false")

    decision = evaluate_brand_content_eligibility(
        _brand(), workspace_id="workspace-a",
    )

    assert decision.eligible is False
    assert decision.reason_code == "content_routing_disabled_globally"


def test_inactive_brand_is_held(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand(status="paused"), workspace_id="workspace-a",
    )

    assert decision.eligible is False
    assert decision.reason_code == "brand_not_active"


def test_brand_from_another_workspace_is_held(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand(workspace_id="workspace-b"), workspace_id="workspace-a",
    )

    assert decision.eligible is False
    assert decision.reason_code == "brand_workspace_mismatch"


def test_brand_without_concrete_workspace_is_held(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand(workspace_id="default"), workspace_id="workspace-a",
    )

    assert decision.eligible is False
    assert decision.reason_code == "brand_workspace_missing"


def test_missing_brand_is_held(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)

    decision = evaluate_brand_content_eligibility(None, workspace_id="workspace-a")

    assert decision.eligible is False
    assert decision.reason_code == "brand_not_found"
