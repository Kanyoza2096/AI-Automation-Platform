from __future__ import annotations

import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _approved_publish_context(**overrides):
    """Context the fail-closed publish gate requires before it will publish."""
    context = {
        "caption": "hello",
        "topic": "topic",
        "platform": "facebook",
        "source": "scheduled",
        "risk_level": "low",
        "content_review_status": "approved",
        "validation_result": MagicMock(is_approved=True),
        "evidence_validation": {"status": "disabled"},
        "semantic_review": {"approved": True, "status": "approved"},
    }
    context.update(overrides)
    return context


def _supabase_module_stub():
    """The ledger resolves `supabase.Client`; the sandbox may not have it installed."""
    module = types.ModuleType("supabase")
    module.Client = type("Client", (), {})
    return patch.dict(sys.modules, {"supabase": module})


class _FakeLedger:
    """Durable-ledger stand-in: records the claim and the provider object id."""

    def __init__(self, db=None):
        self.record = MagicMock(
            status="started", execution_id="exe-test", locked_by=None, provider_object_id=None
        )

    def begin(self, **kwargs):
        return self.record

    def claim(self, record):
        return record

    def complete(self, record, **kwargs):
        record.status = kwargs["status"]
        record.provider_object_id = kwargs.get("provider_object_id")
        return record


@pytest.mark.asyncio
async def test_publish_step_creates_bounded_decision_for_scheduled_trigger():
    from workflows.post_workflow import PublishStep

    brand = MagicMock(id="brand-1", workspace_id="ws-1", name="Demo")
    step = PublishStep(registry=MagicMock(), brand=brand)

    with patch(
        "core.publish_authorization.issue_internal_publish_decision"
    ) as issue, patch(
        "services.publish_orchestration.execute_governed_publish", new_callable=AsyncMock
    ) as publish:
        issue.return_value = MagicMock(decision_id="dec-auto-1")
        publish.return_value = {"status": "succeeded", "output": {"ok": True, "queued": True, "outbox_id": "obx-1"}}

        result = await step.async_run(_approved_publish_context())

    issue.assert_called_once()
    assert issue.call_args.kwargs["workspace_id"] == "ws-1"
    assert issue.call_args.kwargs["source"] == "scheduled"
    publish.assert_called_once()
    assert publish.call_args.kwargs["decision_id"] == "dec-auto-1"
    assert publish.call_args.kwargs["brand_id"] == "brand-1"
    assert result["queued"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing",
    ["content_review_status", "validation_result", "evidence_validation", "semantic_review"],
)
async def test_publish_step_refuses_to_publish_without_every_gate_state(missing):
    """The review gate is fail-closed: one absent state blocks publication."""
    from workflows.base import StepFailure
    from workflows.post_workflow import PublishStep

    brand = MagicMock(id="brand-1", workspace_id="ws-1", name="Demo")
    step = PublishStep(registry=MagicMock(), brand=brand)
    context = _approved_publish_context()
    context.pop(missing)

    with patch(
        "services.publish_orchestration.execute_governed_publish", new_callable=AsyncMock
    ) as publish:
        with pytest.raises(StepFailure):
            await step.async_run(context)

    publish.assert_not_awaited()


def test_internal_publish_decision_is_bounded_to_low_risk_and_trusted_triggers():
    from core.publish_authorization import issue_internal_publish_decision
    from core.decision_gate import DecisionGateError, decision_gate

    from core.decision_gate import decision_gate
    action_parameters = {
        "brand_id": "brand-1", "platform": "facebook", "topic": "topic",
        "caption": "caption", "decision_id": None, "scheduled_post_id": None,
        "automation_job_id": "job-1", "image_url": None, "dry_run": False,
        "container": None,
    }
    d = issue_internal_publish_decision(
        workspace_id="ws-safe",
        source="manual",
        risk_level="low",
        brand_id="brand-1",
        platform="facebook",
        action_parameters=action_parameters,
    )
    assert d.approved is True
    assert d.workspace_id == "ws-safe"
    assert d.metadata["trigger_source"] == "manual"
    assert d.metadata["action_parameter_digest"] == decision_gate.canonical_parameter_digest(action_parameters)
    decision_gate.require_for_action(
        d.decision_id, action_name="publish", workspace_id="ws-safe",
        parameters=action_parameters,
    )
    mismatched_parameters = {**action_parameters, "caption": "tampered"}
    with pytest.raises(DecisionGateError, match="parameter binding"):
        decision_gate.require_for_action(
            d.decision_id, action_name="publish", workspace_id="ws-safe",
            parameters=mismatched_parameters,
        )

    retry = issue_internal_publish_decision(
        workspace_id="ws-safe",
        source="queued_retry",
        risk_level="low",
        brand_id="brand-1",
        platform="facebook",
    )
    assert retry.approved is True
    assert retry.workspace_id == "ws-safe"
    assert retry.metadata["trigger_source"] == "queued_retry"

    with pytest.raises(DecisionGateError):
        issue_internal_publish_decision(
            workspace_id="ws-safe", source="manual", risk_level="high"
        )
    with pytest.raises(DecisionGateError):
        issue_internal_publish_decision(
            workspace_id="ws-safe", source="unknown", risk_level="low"
        )


@pytest.mark.asyncio
async def test_connector_receives_brand_for_tenant_specific_facebook_credentials():
    from domain.publishing.canonical_pipeline import _connector_execute

    plugin = MagicMock()
    plugin.publish.return_value = {"ok": True, "post_id": "fb-123"}
    container = MagicMock()
    container.social_plugins = {"facebook": plugin}
    container.industry_plugins = {}
    brand = MagicMock(id="brand-7", workspace_id="ws-7", name="Tenant Page")

    with _supabase_module_stub(), patch(
        "repositories.social_account_repository.SocialAccountRepository.find_by_brand_and_platform",
        return_value=None,
    ), patch("services.execution_ledger.ExecutionLedger", _FakeLedger):
        result = await _connector_execute(
            container=container,
        workspace_id="ws-7",
        brand_id="brand-7",
        brand=brand,
        platform="facebook",
        caption="hello",
        topic="topic",
        decision_id="dec-7",
        idempotency_key=None,
            allow_simulate=False,
        )
    assert result["status"] == "succeeded"
    assert result["platform_post_id"] == "fb-123"
    assert plugin.publish.call_args.kwargs["brand"] is brand


@pytest.mark.asyncio
async def test_canonical_pipeline_executes_facebook_plugin_end_to_end_after_governance():
    from domain.publishing.canonical_pipeline import run_canonical_publish
    from core.decision_gate import decision_gate, DecisionSource

    plugin = MagicMock()
    plugin.publish.return_value = {"ok": True, "post_id": "fb-e2e-1"}
    container = MagicMock()
    container.social_plugins = {"facebook": plugin}
    container.industry_plugins = {}
    brand = MagicMock(id="brand-e2e", workspace_id="ws-e2e", name="E2E")
    decision = decision_gate.issue(
        source=DecisionSource.DIRECTOR_AUTO, workspace_id="ws-e2e",
        action_name="publish", approved=True, risk_level="low",
    )

    class FakeLedger:
        def __init__(self, db=None): self.record = MagicMock(status="started", execution_id="exe-e2e", locked_by=None, provider_object_id=None)
        def begin(self, **kwargs): return self.record
        def claim(self, record): return record
        def complete(self, record, **kwargs):
            self.record.status = kwargs["status"]
            self.record.provider_object_id = kwargs.get("provider_object_id")
            return self.record

    with patch("services.execution_ledger.ExecutionLedger", FakeLedger), \
         patch("domain.publishing.canonical_pipeline._guardian_evaluate", AsyncMock(return_value={"status": "allow"})), \
         patch("domain.publishing.canonical_pipeline._metabolism_check", AsyncMock(return_value={"status": "ok"})), \
         patch("domain.publishing.canonical_pipeline._director_deliberate", AsyncMock(return_value={"status": "skipped"})): 
        with _supabase_module_stub(), patch(
            "repositories.social_account_repository.SocialAccountRepository.find_by_brand_and_platform",
            return_value=None,
        ):
            result = await run_canonical_publish(
                container=container, workspace_id="ws-e2e", brand_id="brand-e2e",
                brand=brand, platform="facebook", topic="hello", caption="hello world",
                decision_id=decision.decision_id, durable=False,
            )

    assert result["ok"] is True
    assert result["platform_post_id"] == "fb-e2e-1"
    assert plugin.publish.call_args.kwargs["brand"] is brand

def test_director_has_no_publish_capability_bound():
    """The scheduler is the sole publisher; the Director publish handler is fenced."""
    from services.director_bindings import (
        INTENTIONALLY_UNBOUND_CAPABILITIES,
        _build_handlers_for,
    )

    handlers = _build_handlers_for(MagicMock(), MagicMock())

    assert "publish_scheduled_content" not in handlers
    assert "publish_scheduled_content" in INTENTIONALLY_UNBOUND_CAPABILITIES


def test_fenced_publish_capability_is_not_reported_as_a_broken_binding():
    from services.director_bindings import (
        INTENTIONALLY_UNBOUND_CAPABILITIES,
        assert_no_unbound_capabilities,
    )

    director = MagicMock()
    director.capabilities = {
        name: MagicMock(handler=lambda params: None)
        for name in INTENTIONALLY_UNBOUND_CAPABILITIES
    }

    assert assert_no_unbound_capabilities(director) == []


@pytest.mark.asyncio
async def test_kernel_managed_publish_does_not_revalidate_consumed_decision():
    """The Action Kernel has already consumed this decision before its handler runs."""
    from domain.publishing.canonical_pipeline import run_canonical_publish

    plugin = MagicMock()
    plugin.publish.return_value = {"ok": True, "post_id": "fb-kernel-managed-1"}
    container = MagicMock()
    container.social_plugins = {"facebook": plugin}
    container.industry_plugins = {}
    brand = MagicMock(id="brand-kernel", workspace_id="ws-kernel", name="Kernel")

    with patch(
        "core.publish_authorization.assert_publish_allowed",
        side_effect=AssertionError("pipeline must not revalidate a consumed kernel decision"),
    ), patch(
        "domain.publishing.canonical_pipeline._guardian_evaluate",
        new_callable=AsyncMock,
        return_value={"status": "allow"},
    ), patch(
        "domain.publishing.canonical_pipeline._metabolism_check",
        new_callable=AsyncMock,
        return_value={"status": "ok"},
    ), patch(
        "domain.publishing.canonical_pipeline._director_deliberate",
        new_callable=AsyncMock,
        return_value={"status": "skipped"},
    ), patch(
        "repositories.social_account_repository.SocialAccountRepository.find_by_brand_and_platform",
        return_value=None,
    ):
        result = await run_canonical_publish(
            container=container,
            workspace_id="ws-kernel",
            brand_id="brand-kernel",
            brand=brand,
            platform="facebook",
            topic="kernel handoff",
            caption="A governed publish",
            decision_id="dec-already-consumed-by-kernel",
            source="manual",
            durable=False,
            execution_managed=True,
            idempotency_key="intent-kernel-1",
        )

    assert result["ok"] is True
    assert result["platform_post_id"] == "fb-kernel-managed-1"
    director_stage = next(stage for stage in result["trace"] if stage["stage"] == "director")
    assert director_stage["authorization_owner"] == "action_kernel"
    assert director_stage["decision_consumed"] is True
    plugin.publish.assert_called_once()
