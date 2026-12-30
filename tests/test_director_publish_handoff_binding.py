"""End-to-end binding between a Director publish handoff and the Action Kernel.

The Director handoff creates a durable outbox row. The outbox drainer rebuilds
the canonical publish payload and the Action Kernel re-authorizes the exact
DecisionGate digest before any provider call. These tests pin that contract
without contacting a provider or a live database.
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from core.decision_gate import DecisionGate, DecisionGateError
from core.publish_outbox import OutboxItem, PublishOutbox
from services.director.api import _director_handoff_authorization_parameters
from services.publish_orchestration import build_publish_authorization_parameters

CAPTION = "A grounded brand update from the Knowledge Base."
TOPIC = "Knowledge Base topic"


def _evidence_parameters(*, trigger_source: str = "scheduled") -> dict:
    return {
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "brand_id": "brand-a",
        "platform": "facebook",
        "topic": TOPIC,
        "caption_sha256": hashlib.sha256(CAPTION.encode("utf-8")).hexdigest(),
        "knowledge_refs": ["kdo-kb:entry-123"],
        "trigger_source": trigger_source,
        "idempotency_key": "director-mission-publish:mission-a",
        "correlation_id": "corr-a",
    }


def _outbox_item(
    *, automation_job_id: str | None = "job-a",
    scheduled_post_id: str | None = None,
) -> OutboxItem:
    decision_parameters = _director_handoff_authorization_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        automation_job_id=automation_job_id,
        scheduled_post_id=scheduled_post_id,
    )
    handoff_action_parameters = _evidence_parameters()
    handoff_action_parameters["scheduled_post_id"] = scheduled_post_id
    handoff_evidence = {
        "mission_id": "mission-a",
        "workspace_plan_id": "plan-a",
        "trigger_source": "scheduled",
        "director_agent_id": "director-a",
        "draft_task_id": "draft-task",
        "knowledge_task_id": "kb-task",
        "plan_fingerprint": "a" * 64,
        "knowledge_evidence": [{"ref": "kdo-kb:entry-123", "title": "KB entry"}],
        "caption_sha256": hashlib.sha256(CAPTION.encode("utf-8")).hexdigest(),
        "action_parameters": handoff_action_parameters,
        "decision_parameters": decision_parameters,
    }
    if scheduled_post_id is not None:
        handoff_evidence["source_request_id"] = "request-a"
        handoff_evidence["source_record"] = {
            "type": "scheduled_post",
            "id": scheduled_post_id,
            "caption": "original scheduled caption",
            "scheduled_for": "2026-12-27T16:30:00+00:00",
        }
        handoff_action_parameters["scheduled_post_source_sha256"] = hashlib.sha256(
            json.dumps(
                handoff_evidence["source_record"], sort_keys=True,
                separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
    return OutboxItem(
        id="obx-director-a",
        workspace_id="ws-a",
        decision_id="decision-a",
        correlation_id="corr-a",
        idempotency_key="director-mission-publish:mission-a",
        brand_id="brand-a",
        platform="facebook",
        caption=CAPTION,
        topic=TOPIC,
        risk_level="low",
        automation_job_id=automation_job_id,
        payload={
            **({"scheduled_post_id": scheduled_post_id} if scheduled_post_id is not None else {}),
            "director_handoff": handoff_evidence,
        },
    )


def test_handoff_decision_authorizes_the_kernel_publish_payload(monkeypatch):
    gate = DecisionGate()
    import core.publish_authorization as publish_authorization

    monkeypatch.setattr(publish_authorization, "decision_gate", gate)

    handoff_parameters = _director_handoff_authorization_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        automation_job_id="job-a",
    )
    decision = publish_authorization.issue_internal_publish_decision(
        workspace_id="ws-a",
        source="scheduled",
        risk_level="low",
        correlation_id="corr-a",
        brand_id="brand-a",
        platform="facebook",
        action_parameters=handoff_parameters,
    )

    # Exactly what execute_governed_publish builds for the Action Kernel.
    kernel_parameters = build_publish_authorization_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        decision_id=decision.decision_id,
        scheduled_post_id=None,
        automation_job_id="job-a",
        image_url=None,
        image_bytes=None,
        dry_run=False,
        container=None,
    )

    gate.require_for_action(
        decision.decision_id,
        action_name="publish",
        workspace_id="ws-a",
        fresh=True,
        parameters=kernel_parameters,
        consumption_key="act_test",
    )


def test_decision_bound_to_handoff_evidence_cannot_authorize_the_kernel(monkeypatch):
    gate = DecisionGate()
    import core.publish_authorization as publish_authorization

    monkeypatch.setattr(publish_authorization, "decision_gate", gate)

    decision = publish_authorization.issue_internal_publish_decision(
        workspace_id="ws-a",
        source="scheduled",
        risk_level="low",
        correlation_id="corr-a",
        brand_id="brand-a",
        platform="facebook",
        action_parameters=_evidence_parameters(),
    )
    kernel_parameters = build_publish_authorization_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        decision_id=decision.decision_id,
        scheduled_post_id=None,
        automation_job_id="job-a",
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
            parameters=kernel_parameters,
            consumption_key="act_test",
        )


def test_director_outbox_accepts_a_real_decision_gate_record(monkeypatch):
    gate = DecisionGate()
    import core.publish_authorization as publish_authorization

    monkeypatch.setattr(publish_authorization, "decision_gate", gate)
    item = _outbox_item()
    decision = publish_authorization.issue_internal_publish_decision(
        workspace_id="ws-a",
        source="scheduled",
        risk_level="low",
        correlation_id="corr-a",
        brand_id="brand-a",
        platform="facebook",
        action_parameters=item.payload["director_handoff"]["decision_parameters"],
    )
    item.decision_id = decision.decision_id

    PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_accepts_canonical_decision_parameters(monkeypatch):
    from core.decision_gate import DecisionSource, decision_gate

    item = _outbox_item()
    digest = decision_gate.canonical_parameter_digest(
        item.payload["director_handoff"]["decision_parameters"]
    )
    decision = SimpleNamespace(
        source=DecisionSource.DIRECTOR_AUTO,
        action_name="publish",
        approved=True,
        correlation_id="corr-a",
        metadata={
            "action_parameter_digest": digest,
            "trigger_source": "scheduled",
            "brand_id": "brand-a",
            "platform": "facebook",
            "bounded_auto_authorization": True,
        },
    )
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_caption_changed_after_authorization(monkeypatch):
    from core.decision_gate import DecisionSource, decision_gate

    item = _outbox_item()
    digest = decision_gate.canonical_parameter_digest(
        item.payload["director_handoff"]["decision_parameters"]
    )
    decision = SimpleNamespace(
        source=DecisionSource.DIRECTOR_AUTO,
        action_name="publish",
        approved=True,
        correlation_id="corr-a",
        metadata={
            "action_parameter_digest": digest,
            "trigger_source": "scheduled",
            "brand_id": "brand-a",
            "platform": "facebook",
            "bounded_auto_authorization": True,
        },
    )
    item.caption = "A different caption."
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    with pytest.raises(RuntimeError, match="payload no longer matches"):
        PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_media_injected_after_authorization(monkeypatch):
    from core.decision_gate import DecisionSource, decision_gate

    item = _outbox_item()
    digest = decision_gate.canonical_parameter_digest(
        item.payload["director_handoff"]["decision_parameters"]
    )
    decision = SimpleNamespace(
        source=DecisionSource.DIRECTOR_AUTO,
        action_name="publish",
        approved=True,
        correlation_id="corr-a",
        metadata={
            "action_parameter_digest": digest,
            "trigger_source": "scheduled",
            "brand_id": "brand-a",
            "platform": "facebook",
            "bounded_auto_authorization": True,
        },
    )
    item.payload["image_bytes_b64"] = "aW1hZ2U="
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    with pytest.raises(RuntimeError, match="payload no longer matches"):
        PublishOutbox()._validate_director_handoff(item)


@pytest.mark.asyncio
async def test_durable_handoff_defers_rendering_and_never_calls_a_provider(monkeypatch):
    from domain.publishing import canonical_pipeline

    enqueued: list[dict] = []

    async def guardian(*args, **kwargs):
        return {"status": "ok"}

    async def metabolism(*args, **kwargs):
        return {"status": "ok"}

    async def governance(*args, **kwargs):
        return {"status": "skipped", "reason": "authorized_source"}

    async def connector(*args, **kwargs):
        raise AssertionError("durable handoff must not execute a provider connector")

    class FakeOutbox:
        def enqueue(self, **kwargs):
            enqueued.append(kwargs)
            return SimpleNamespace(id="obx-handoff")

    monkeypatch.setattr(canonical_pipeline, "_guardian_evaluate", guardian)
    monkeypatch.setattr(canonical_pipeline, "_metabolism_check", metabolism)
    monkeypatch.setattr(canonical_pipeline, "_director_deliberate", governance)
    monkeypatch.setattr(canonical_pipeline, "_connector_execute", connector)
    monkeypatch.setattr("core.publish_outbox.publish_outbox", FakeOutbox())
    monkeypatch.setattr(
        "core.publish_authorization.assert_publish_allowed",
        lambda *a, **k: SimpleNamespace(decision_id="decision-a"),
    )

    result = await canonical_pipeline.run_canonical_publish(
        container=None,
        workspace_id="ws-a",
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        source="scheduled",
        risk_level="low",
        decision_id="decision-a",
        durable=True,
        idempotency_key="director-mission-publish:mission-a",
        correlation_id="corr-a",
        automation_job_id="job-a",
        brand=SimpleNamespace(id="brand-a", workspace_id="ws-a"),
        defer_image_generation=True,
    )

    assert result["ok"] is True
    assert result["queued"] is True
    assert len(enqueued) == 1
    payload = enqueued[0]["payload"]
    assert "image_bytes_b64" not in payload
    assert "media_url" not in payload
    render_stages = [stage for stage in result["trace"] if stage["stage"] == "render"]
    assert render_stages and render_stages[0]["status"] == "deferred"


def test_outbox_drainer_executes_with_an_authorized_source():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "core/publish_outbox.py").read_text(
        encoding="utf-8"
    )
    process = source[source.index("async def process_item"):]
    assert 'source="outbox"' in process
    assert 'source="outbox_drainer"' not in process


def test_outbox_replay_reuses_one_durable_item_per_mission():
    outbox = PublishOutbox()
    outbox._is_production = staticmethod(lambda: False)
    first = outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-a",
        correlation_id="corr-a",
        brand_id="brand-a",
        platform="facebook",
        caption=CAPTION,
        topic=TOPIC,
        idempotency_key="director-mission-publish:mission-a",
    )
    replay = outbox.enqueue(
        workspace_id="ws-a",
        decision_id="decision-a",
        correlation_id="corr-a",
        brand_id="brand-a",
        platform="facebook",
        caption=CAPTION,
        topic=TOPIC,
        idempotency_key="director-mission-publish:mission-a",
    )
    assert replay.id == first.id
    assert replay.decision_id == "decision-a"


def test_scheduled_post_id_is_part_of_the_canonical_publish_authorization():
    params = _director_handoff_authorization_parameters(
        brand_id="brand-a",
        platform="facebook",
        topic=TOPIC,
        caption=CAPTION,
        automation_job_id="job-a",
        scheduled_post_id="scheduled-row-42",
    )
    assert params["scheduled_post_id"] == "scheduled-row-42"


def test_director_outbox_rejects_scheduled_post_id_without_matching_source_record():
    item = _outbox_item(scheduled_post_id="scheduled-row-42")
    item.payload["director_handoff"].pop("source_record")
    outbox = PublishOutbox()
    with pytest.raises(RuntimeError, match="source identity is incomplete"):
        outbox._validate_director_handoff(item)


def test_director_outbox_rejects_source_record_for_different_scheduled_post():
    item = _outbox_item(scheduled_post_id="scheduled-row-42")
    item.payload["director_handoff"]["source_record"]["id"] = "different-row"
    outbox = PublishOutbox()
    with pytest.raises(RuntimeError, match="source identity is incomplete"):
        outbox._validate_director_handoff(item)


class _ScheduledPostSourceQuery:
    def __init__(self, row):
        self.row = row
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, _value):
        return self

    def execute(self):
        matches = all(self.row.get(key) == value for key, value in self.filters.items())
        return SimpleNamespace(data=[self.row] if matches else [])


class _ScheduledPostSourceDB:
    def __init__(self, row):
        self.row = row

    def table(self, _name):
        return _ScheduledPostSourceQuery(self.row)


def test_director_outbox_revalidates_scheduled_post_source_before_publish(monkeypatch):
    from core.decision_gate import DecisionSource, decision_gate
    from services.publish_orchestration import build_publish_authorization_parameters

    item = _outbox_item(scheduled_post_id="scheduled-row-42")
    source_row = {
        "id": "scheduled-row-42",
        "workspace_id": "ws-a",
        "brand_id": "brand-a",
        "caption": "original scheduled caption",
        "scheduled_for": "2026-12-27T16:30:00+00:00",
        "status": "director_pending",
        "director_request_id": "request-a",
        "director_automation_job_id": "job-a",
    }
    outbox = PublishOutbox()
    outbox._db = _ScheduledPostSourceDB(source_row)

    canonical = build_publish_authorization_parameters(
        brand_id=item.brand_id,
        platform=item.platform,
        topic=item.topic,
        caption=item.caption,
        decision_id=item.decision_id,
        scheduled_post_id="scheduled-row-42",
        automation_job_id=item.automation_job_id,
        image_url=None,
        image_bytes=None,
        dry_run=False,
        container=None,
    )
    digest = decision_gate.canonical_parameter_digest(canonical)
    decision = SimpleNamespace(
        source=DecisionSource.DIRECTOR_AUTO,
        action_name="publish",
        approved=True,
        correlation_id=item.correlation_id,
        metadata={
            "action_parameter_digest": digest,
            "trigger_source": "scheduled",
            "brand_id": item.brand_id,
            "platform": item.platform,
            "bounded_auto_authorization": True,
        },
    )
    monkeypatch.setattr(
        "core.publish_authorization.assert_publish_allowed",
        lambda *args, **kwargs: decision,
    )
    outbox._validate_director_handoff(item)


def test_director_outbox_rejects_changed_scheduled_post_source_caption(monkeypatch):
    item = _outbox_item(scheduled_post_id="scheduled-row-42")
    source_row = {
        "id": "scheduled-row-42",
        "workspace_id": "ws-a",
        "brand_id": "brand-a",
        "caption": "tampered caption",
        "scheduled_for": "2026-12-27T16:30:00+00:00",
        "status": "director_pending",
        "director_request_id": "request-a",
        "director_automation_job_id": "job-a",
    }
    outbox = PublishOutbox()
    outbox._db = _ScheduledPostSourceDB(source_row)
    monkeypatch.setattr(
        "core.publish_authorization.assert_publish_allowed",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    with pytest.raises(RuntimeError, match="source identity changed"):
        outbox._validate_director_handoff(item)


def test_scheduled_post_outbox_without_director_handoff_fails_closed():
    item = _outbox_item(scheduled_post_id="scheduled-row-42")
    item.payload["director_handoff"] = None
    outbox = PublishOutbox()
    with pytest.raises(RuntimeError, match="missing its handoff evidence"):
        outbox._validate_director_handoff(item)
