"""Manual publishing uses the same exact payload digest as kernel execution."""
import importlib

import pytest

from core.decision_gate import DecisionGate, DecisionGateError
from services.publish_orchestration import build_publish_action_parameters


def test_posts_router_imports_authenticated_workspace_resolver():
    posts = importlib.import_module("api.routers.posts")
    from core.plugin_execution import resolve_plugin_workspace

    assert posts.resolve_plugin_workspace is resolve_plugin_workspace


def test_manual_publish_decision_binds_the_platform_specific_kernel_payload(monkeypatch):
    import core.publish_authorization as publish_authorization

    gate = DecisionGate()
    monkeypatch.setattr(publish_authorization, "decision_gate", gate)

    common = dict(
        brand_id="brand-a",
        platform="facebook",
        topic="manual topic",
        caption="manual caption",
        scheduled_post_id=None,
        automation_job_id=None,
        image_url=None,
        image_bytes=None,
        dry_run=False,
    )
    issue_parameters = build_publish_action_parameters(
        **common, decision_id=None, container=object()
    )
    decision = publish_authorization.issue_internal_publish_decision(
        workspace_id="ws-a",
        source="manual",
        risk_level="low",
        brand_id="brand-a",
        platform="facebook",
        action_parameters=issue_parameters,
    )

    execution_parameters = build_publish_action_parameters(
        **common, decision_id=decision.decision_id, container=object()
    )
    gate.require_for_action(
        decision.decision_id,
        action_name="publish",
        workspace_id="ws-a",
        fresh=True,
        parameters=execution_parameters,
        consumption_key="manual-publish-test",
    )


def test_manual_publish_decision_rejects_a_tampered_caption(monkeypatch):
    import core.publish_authorization as publish_authorization

    gate = DecisionGate()
    monkeypatch.setattr(publish_authorization, "decision_gate", gate)

    issue_parameters = build_publish_action_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic="manual topic",
        caption="original caption",
        decision_id=None,
        scheduled_post_id=None,
        automation_job_id=None,
        image_url=None,
        image_bytes=None,
        dry_run=False,
        container=None,
    )
    decision = publish_authorization.issue_internal_publish_decision(
        workspace_id="ws-a",
        source="manual",
        risk_level="low",
        brand_id="brand-a",
        platform="facebook",
        action_parameters=issue_parameters,
    )
    tampered = build_publish_action_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic="manual topic",
        caption="tampered caption",
        decision_id=decision.decision_id,
        scheduled_post_id=None,
        automation_job_id=None,
        image_url=None,
        image_bytes=None,
        dry_run=False,
        container=None,
    )
    with pytest.raises(DecisionGateError, match="parameter binding"):
        gate.require_for_action(
            decision.decision_id,
            action_name="publish",
            workspace_id="ws-a",
            fresh=True,
            parameters=tampered,
            consumption_key="manual-publish-test",
        )
