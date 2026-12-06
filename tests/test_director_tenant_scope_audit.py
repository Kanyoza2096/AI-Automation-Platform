from services.director.orchestration.tenant_boundary import audit_event_scope


def event(**overrides):
    base = {
        "event_id": "e1",
        "mission_id": "mission-1",
        "scope_type": "workspace",
        "workspace_id": "workspace-1",
        "task_id": "t1",
        "actor_id": "director",
    }
    base.update(overrides)
    return base


def test_clean_scope_audit():
    audit = audit_event_scope(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        events=[event()],
        task_ids=("t1",),
    )

    assert audit.classification == "clean"
    assert audit.checked_event_count == 1
    assert audit.violations == ()
    payload = audit.to_dict()
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_cross_workspace_event_is_a_violation():
    audit = audit_event_scope(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        events=[event(workspace_id="workspace-2")],
        task_ids=("t1",),
    )

    assert audit.classification == "violated"
    assert audit.violations[0].reason == "workspace_scope_mismatch"
    assert audit.violations[0].observed == "workspace-2"


def test_cross_mission_and_task_scope_violations():
    audit = audit_event_scope(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        events=[event(mission_id="mission-2", task_id="t9")],
        task_ids=("t1",),
    )

    reasons = {violation.reason for violation in audit.violations}
    assert reasons == {"mission_scope_mismatch", "task_scope_mismatch"}


def test_missing_provenance_is_a_violation():
    audit = audit_event_scope(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        events=[event(event_id="", actor_id="")],
        task_ids=("t1",),
    )

    reasons = {violation.reason for violation in audit.violations}
    assert "event_identity_missing" in reasons
    assert "actor_provenance_missing" in reasons


def test_platform_scope_rejects_workspace_id():
    audit = audit_event_scope(
        mission_id="mission-1",
        scope_type="platform",
        workspace_id="workspace-1",
        events=[],
    )

    assert audit.classification == "violated"
    assert audit.violations[0].reason == "platform_audit_cannot_have_workspace"


def test_invalid_identity_is_a_violation():
    audit = audit_event_scope(
        mission_id="",
        scope_type="workspace",
        workspace_id="workspace-1",
        events=[],
    )

    assert audit.classification == "violated"
    assert audit.violations[0].reason == "audit_identity_invalid"
