

def test_publish_outbox_idempotency_key_is_namespaced_by_workspace():
    from core.publish_outbox import PublishOutbox

    outbox = PublishOutbox()
    outbox._is_production = staticmethod(lambda: False)
    first = outbox.enqueue(
        workspace_id="ws-a", decision_id="d-a", correlation_id="c-a",
        idempotency_key="shared-key", platform="facebook"
    )
    second = outbox.enqueue(
        workspace_id="ws-b", decision_id="d-b", correlation_id="c-b",
        idempotency_key="shared-key", platform="facebook"
    )
    assert first.id != second.id
    assert first.workspace_id == "ws-a"
    assert second.workspace_id == "ws-b"


def test_publish_outbox_reuses_same_idempotency_within_workspace():
    from core.publish_outbox import PublishOutbox

    outbox = PublishOutbox()
    outbox._is_production = staticmethod(lambda: False)
    first = outbox.enqueue(
        workspace_id="ws-a", decision_id="d-a", correlation_id="c-a",
        idempotency_key="same-key", platform="facebook"
    )
    second = outbox.enqueue(
        workspace_id="ws-a", decision_id="d-a", correlation_id="c-b",
        idempotency_key="same-key", platform="facebook"
    )
    assert second.id == first.id

def _director_handoff_outbox_item(*, bind_to_evidence=False):
    import hashlib
    from core.decision_gate import DecisionSource, decision_gate
    from core.publish_outbox import OutboxItem
    from services.publish_orchestration import build_publish_authorization_parameters

    caption = "A grounded brand update from the Knowledge Base."
    refs = ["kdo-kb:entry-123"]
    action_parameters = {
        "workspace_id": "ws-a", "mission_id": "mission-a", "brand_id": "brand-a",
        "platform": "facebook", "topic": "Knowledge Base topic",
        "caption_sha256": hashlib.sha256(caption.encode()).hexdigest(),
        "knowledge_refs": refs, "trigger_source": "manual",
        "idempotency_key": "director-mission-publish:mission-a", "correlation_id": "corr-a",
    }
    decision_parameters = build_publish_authorization_parameters(
        brand_id="brand-a", platform="facebook", topic="Knowledge Base topic",
        caption=caption, decision_id=None, scheduled_post_id=None,
        automation_job_id=None, image_url=None, image_bytes=None,
        dry_run=False, container=None,
    )
    digest = decision_gate.canonical_parameter_digest(
        action_parameters if bind_to_evidence else decision_parameters
    )
    item = OutboxItem(
        id="obx-director-a", workspace_id="ws-a", decision_id="decision-a",
        correlation_id="corr-a", idempotency_key="director-mission-publish:mission-a",
        brand_id="brand-a", platform="facebook", caption=caption, topic="Knowledge Base topic",
        payload={"director_handoff": {
            "mission_id": "mission-a", "workspace_plan_id": "plan-a", "trigger_source": "manual",
            "director_agent_id": "director-a", "draft_task_id": "draft-task",
            "knowledge_task_id": "kb-task", "plan_fingerprint": "a" * 64,
            "knowledge_evidence": [{"ref": refs[0], "title": "KB entry"}],
            "caption_sha256": action_parameters["caption_sha256"],
            "action_parameters": action_parameters,
            "decision_parameters": decision_parameters,
        }},
    )
    decision = type("Decision", (), {
        "source": DecisionSource.DIRECTOR_AUTO, "action_name": "publish", "approved": True,
        "correlation_id": "corr-a",
        "metadata": {"action_parameter_digest": digest, "trigger_source": "manual",
            "brand_id": "brand-a", "platform": "facebook", "bounded_auto_authorization": True},
    })()
    return item, decision


def test_director_outbox_revalidates_exact_decision_and_content_digest(monkeypatch):
    from core.publish_outbox import PublishOutbox

    item, decision = _director_handoff_outbox_item()
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_content_changed_after_authorization(monkeypatch):
    import pytest
    from core.publish_outbox import PublishOutbox

    item, decision = _director_handoff_outbox_item()
    item.caption = "A different caption."
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    with pytest.raises(RuntimeError, match="payload no longer matches"):
        PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_non_kb_evidence():
    import pytest
    from core.publish_outbox import PublishOutbox

    item, _ = _director_handoff_outbox_item()
    item.payload["director_handoff"]["knowledge_evidence"][0]["ref"] = "https://example.com"
    with pytest.raises(RuntimeError, match="Knowledge Base evidence"):
        PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_decision_bound_only_to_handoff_evidence(monkeypatch):
    import pytest
    from core.publish_outbox import PublishOutbox

    # Regression: the pre-fix handoff bound the decision to the evidence
    # envelope instead of the canonical kernel payload, so the Action Kernel
    # rejected the approved outbox item at execution time.
    item, decision = _director_handoff_outbox_item(bind_to_evidence=True)
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    with pytest.raises(RuntimeError, match="DecisionGate record is not bound"):
        PublishOutbox()._validate_director_handoff(item)


def test_director_outbox_rejects_missing_canonical_decision_parameters(monkeypatch):
    import pytest
    from core.publish_outbox import PublishOutbox

    item, decision = _director_handoff_outbox_item()
    item.payload["director_handoff"].pop("decision_parameters")
    monkeypatch.setattr("core.publish_authorization.assert_publish_allowed", lambda *a, **k: decision)
    with pytest.raises(RuntimeError, match="missing its canonical decision parameters"):
        PublishOutbox()._validate_director_handoff(item)

