"""Append-only blackboard: versioned, idempotent, mission-scoped."""
from __future__ import annotations

import pytest

from services.director.orchestration.blackboard import (
    Artifact,
    Blackboard,
    BlackboardError,
)


def _artifact(**overrides) -> Artifact:
    payload = {
        "artifact_id": "art-1",
        "mission_id": "mission-1",
        "workspace_id": "workspace-a",
        "kind": "draft",
        "author_role": "writer",
        "task_id": "task-1",
        "content_ref": "blob://draft-1",
        "provenance": ("task:task-1",),
    }
    payload.update(overrides)
    return Artifact(**payload)


def test_publish_then_read_latest():
    board = Blackboard()
    board.publish(_artifact())

    artifacts = board.read(mission_id="mission-1", workspace_id="workspace-a")

    assert len(artifacts) == 1
    assert artifacts[0].artifact_id == "art-1"


def test_republishing_identical_artifact_is_idempotent():
    board = Blackboard()
    board.publish(_artifact())
    board.publish(_artifact())

    assert len(board) == 1


def test_same_id_with_different_payload_conflicts():
    board = Blackboard()
    board.publish(_artifact())

    with pytest.raises(BlackboardError) as excinfo:
        board.publish(_artifact(content_ref="blob://other"))

    assert excinfo.value.reason == "artifact_id_conflict"


def test_version_two_requires_version_one():
    board = Blackboard()

    with pytest.raises(BlackboardError) as excinfo:
        board.publish(_artifact(artifact_id="art-2", version=2))

    assert excinfo.value.reason == "artifact_version_gap"


def test_second_version_one_for_same_stream_conflicts():
    board = Blackboard()
    board.publish(_artifact())

    with pytest.raises(BlackboardError) as excinfo:
        board.publish(_artifact(artifact_id="art-2", version=1))

    assert excinfo.value.reason == "artifact_version_conflict"


def test_revision_supersedes_previous_draft():
    board = Blackboard()
    board.publish(_artifact())
    board.publish(
        _artifact(
            artifact_id="art-2",
            kind="revision",
            version=1,
            supersedes="art-1",
            author_role="writer",
        )
    )

    artifacts = board.read(mission_id="mission-1", workspace_id="workspace-a", kinds=("revision",))

    assert [artifact.artifact_id for artifact in artifacts] == ["art-2"]
    assert artifacts[0].supersedes == "art-1"


def test_supersedes_unknown_artifact_is_rejected():
    board = Blackboard()

    with pytest.raises(BlackboardError) as excinfo:
        board.publish(_artifact(kind="revision", supersedes="ghost"))

    assert excinfo.value.reason == "artifact_supersedes_unknown"


def test_supersedes_across_missions_is_rejected():
    board = Blackboard()
    board.publish(_artifact())
    board.publish(_artifact(artifact_id="art-9", mission_id="mission-2", content_ref="blob://m2"))

    with pytest.raises(BlackboardError) as excinfo:
        board.publish(
            _artifact(artifact_id="art-3", mission_id="mission-2", kind="revision", supersedes="art-1")
        )

    assert excinfo.value.reason == "artifact_supersedes_cross_mission"


def test_read_never_crosses_workspace():
    board = Blackboard()
    board.publish(_artifact())

    assert board.read(mission_id="mission-1", workspace_id="workspace-b") == ()


def test_unknown_kind_is_rejected():
    with pytest.raises(BlackboardError) as excinfo:
        _artifact(kind="gossip")

    assert excinfo.value.reason == "artifact_kind_unsupported"


def test_latest_only_collapses_history():
    board = Blackboard()
    board.publish(_artifact())
    board.publish(_artifact(artifact_id="art-2", kind="critique", author_role="theologian_reviewer"))

    latest = board.read(mission_id="mission-1", workspace_id="workspace-a")
    history = board.history(mission_id="mission-1", workspace_id="workspace-a")

    assert len(latest) == 2
    assert len(history) == 2
    assert [artifact.kind for artifact in latest] == ["critique", "draft"]


def test_latest_lookup_by_stream():
    board = Blackboard()
    board.publish(_artifact())

    found = board.latest(
        mission_id="mission-1", workspace_id="workspace-a", kind="draft", author_role="writer", task_id="task-1"
    )

    assert found is not None
    assert found.artifact_id == "art-1"
    assert (
        board.latest(
            mission_id="mission-1", workspace_id="workspace-a", kind="draft", author_role="writer", task_id="task-9"
        )
        is None
    )


def test_artifacts_carry_no_authority_fields():
    view = _artifact().to_operator_view()

    assert "authority" not in view
    assert "grants_publish_authority" not in view
