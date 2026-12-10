from services.director.scheduled_mission_admission import (
    MissionAdmissionPolicyError,
)
from services.director.workspace_admission_policy_store import WorkspaceAdmissionPolicyStore


def _policy():
    return {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none", "content_publish": "dual"},
        "max_estimated_tokens": 5000,
        "max_tasks": 5,
        "allowed_specialists": [{"engine_id": "content_intelligence", "capability": "research.analyze"}],
    }


class _Response:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, result):
        self.result = result
    def execute(self):
        return _Response(self.result)


class _DB:
    def __init__(self, result):
        self.result = result
        self.calls = []
    def rpc(self, name, args):
        self.calls.append((name, args))
        return _Query(self.result)


def test_get_returns_none_for_missing_policy():
    db = _DB({"found": False})
    import asyncio
    assert asyncio.run(WorkspaceAdmissionPolicyStore(db).get("workspace-a")) is None
    assert db.calls[0][0] == "get_director_workspace_admission_policy"
    assert db.calls[0][1] == {"p_workspace_id": "workspace-a"}


def test_save_uses_expected_revision_and_trusted_actor_fields():
    db = _DB({"saved": True, "revision": 1, "workspace_id": "workspace-a"})
    import asyncio
    result = asyncio.run(WorkspaceAdmissionPolicyStore(db).save(
        workspace_id="workspace-a", policy=_policy(), actor_id="human-123",
        reason="Enable routine research admission", expected_revision=0,
    ))
    assert result["revision"] == 1
    args = db.calls[0][1]
    assert args["p_expected_revision"] == 0
    assert args["p_actor_id"] == "human-123"
    assert args["p_workspace_id"] == "workspace-a"


def test_save_rejects_invalid_policy_before_rpc():
    db = _DB({"saved": True})
    import asyncio, pytest
    with pytest.raises(MissionAdmissionPolicyError):
        asyncio.run(WorkspaceAdmissionPolicyStore(db).save(
            workspace_id="workspace-a", policy={"enabled": True}, actor_id="human-123",
            reason="invalid", expected_revision=0,
        ))
    assert db.calls == []


def test_save_surfaces_optimistic_revision_conflict():
    db = _DB({"saved": False, "error": "policy_revision_conflict", "current_revision": 4})
    import asyncio, pytest
    with pytest.raises(RuntimeError, match="policy_revision_conflict:4"):
        asyncio.run(WorkspaceAdmissionPolicyStore(db).save(
            workspace_id="workspace-a", policy=_policy(), actor_id="human-123",
            reason="update", expected_revision=2,
        ))
