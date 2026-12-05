import pytest

from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionRuntimeSnapshot,
    MissionStateMachine,
    MissionTransitionRejected,
)


def _snapshot():
    return MissionRuntimeSnapshot(
        mission_id="mission-collaboration-test",
        scope_type="workspace",
        workspace_id="workspace-collaboration-test",
        version=0,
        status="admitted",
        phase="admission",
        task_ids=("task-a",),
        state_snapshot=MissionStateMachine.initial_state(
            ["task-a"], max_reasoning_rounds=3
        ),
    )


def _command(event_type, *, actor_type="director", actor_id="director",
             key=None, task_id=None, payload=None, **kwargs):
    return MissionEventCommand(
        event_type=event_type,
        idempotency_key=key or f"key-{event_type}-{payload}",
        actor_type=actor_type,
        actor_id=actor_id,
        correlation_id="corr-collaboration-test",
        task_id=task_id,
        payload=payload or {},
        **kwargs,
    )


def _advance(machine, snapshot, command):
    return machine.prepare(snapshot, command).next_snapshot


def _assigned(machine):
    current = _advance(machine, _snapshot(), _command(
        "task.assigned",
        task_id="task-a",
        payload={"engine_id": "engine-a", "capability": "research.analyze"},
    ))
    return _advance(machine, current, _command(
        "task.approved",
        actor_type="operator",
        actor_id="operator-1",
        task_id="task-a",
    ))


def test_engine_challenge_records_claim_evidence_and_provenance():
    machine = MissionStateMachine()
    current = _assigned(machine)

    current = _advance(machine, current, _command(
        "engine.challenge.raised",
        actor_type="engine",
        actor_id="engine-a",
        task_id="task-a",
        payload={
            "challenge_id": "challenge-1",
            "claim_id": "claim-1",
            "challenge": "The cited source is stale.",
        },
        evidence_refs=({"ref": "evidence-1"},),
    ))

    challenge = current.state_snapshot["collaboration_challenges"][0]
    assert challenge["challenge_id"] == "challenge-1"
    assert challenge["claim_id"] == "claim-1"
    assert challenge["task_id"] == "task-a"
    assert challenge["challenger_engine"] == "engine-a"
    assert challenge["evidence_refs"] == ["evidence-1"]
    assert challenge["provenance"] == "engine_attested"
    assert challenge["status"] == "open"
    assert challenge["authority"] == "none"
    assert challenge["side_effect_class"] == "advisory_only"
    assert current.state_snapshot["evidence_refs"][-1]["context"] == "challenge"


def test_engine_challenge_rejects_unassigned_engine_and_duplicate_id():
    machine = MissionStateMachine()
    current = _assigned(machine)

    with pytest.raises(MissionTransitionRejected, match="challenge_engine_assignment_mismatch"):
        machine.prepare(current, _command(
            "engine.challenge.raised",
            actor_type="engine",
            actor_id="engine-b",
            task_id="task-a",
            payload={
                "challenge_id": "challenge-1",
                "claim_id": "claim-1",
                "challenge": "Wrong engine.",
            },
            evidence_refs=({"ref": "evidence-1"},),
        ))

    current = _advance(machine, current, _command(
        "engine.challenge.raised",
        actor_type="engine",
        actor_id="engine-a",
        task_id="task-a",
        payload={
            "challenge_id": "challenge-1",
            "claim_id": "claim-1",
            "challenge": "The cited source is stale.",
        },
        evidence_refs=({"ref": "evidence-1"},),
    ))
    with pytest.raises(MissionTransitionRejected, match="challenge_id_already_recorded"):
        machine.prepare(current, _command(
            "engine.challenge.raised",
            actor_type="engine",
            actor_id="engine-a",
            task_id="task-a",
            payload={
                "challenge_id": "challenge-1",
                "claim_id": "claim-1",
                "challenge": "Duplicate.",
            },
            evidence_refs=({"ref": "evidence-2"},),
        ))


def test_operator_challenge_is_not_recorded_as_engine_attestation():
    machine = MissionStateMachine()
    current = _assigned(machine)
    current = _advance(machine, current, _command(
        "engine.challenge.raised",
        actor_type="operator",
        actor_id="operator-1",
        task_id="task-a",
        payload={
            "challenge_id": "challenge-operator-1",
            "claim_id": "claim-1",
            "challenge": "The evidence needs independent review.",
        },
        evidence_refs=({"ref": "evidence-operator-1"},),
    ))

    challenge = current.state_snapshot["collaboration_challenges"][0]
    assert challenge["challenger_engine"] is None
    assert challenge["challenger_actor_id"] == "operator-1"
    assert challenge["challenger_actor_type"] == "operator"
    assert challenge["provenance"] == "operator_attested"
    evidence = current.state_snapshot["evidence_refs"][-1]
    assert evidence["source_engine"] == ""
    assert evidence["source_actor_id"] == "operator-1"
    assert evidence["source_actor_type"] == "operator"


def test_task_challenge_limit_is_enforced():
    machine = MissionStateMachine()
    current = _assigned(machine)
    for index in range(5):
        current = _advance(machine, current, _command(
            "engine.challenge.raised",
            actor_type="engine",
            actor_id="engine-a",
            task_id="task-a",
            payload={
                "challenge_id": f"challenge-{index}",
                "claim_id": f"claim-{index}",
                "challenge": "Challenge.",
            },
            evidence_refs=({"ref": f"evidence-{index}"},),
        ))
    with pytest.raises(MissionTransitionRejected, match="task_challenge_limit_exceeded"):
        machine.prepare(current, _command(
            "engine.challenge.raised",
            actor_type="engine",
            actor_id="engine-a",
            task_id="task-a",
            payload={
                "challenge_id": "challenge-overflow",
                "claim_id": "claim-overflow",
                "challenge": "Overflow.",
            },
            evidence_refs=({"ref": "evidence-overflow"},),
        ))


def test_structured_disagreement_records_positions_and_resolution_provenance():
    machine = MissionStateMachine()
    current = _assigned(machine)
    current.state_snapshot["pending_questions"]["question-engine-b"] = {
        "task_id": "task-a",
        "from_engine": "engine-a",
        "to_engine": "engine-b",
    }

    current = _advance(machine, current, _command(
        "engine.disagreement.detected",
        actor_type="engine",
        actor_id="engine-a",
        task_id="task-a",
        payload={
            "disagreement_id": "disagreement-1",
            "summary": "The engines disagree on source quality.",
            "claim_ids": ["claim-1"],
            "positions": {
                "engine-a": {
                    "position": "The source is current.",
                    "evidence_refs": ["evidence-a"],
                },
                "engine-b": {
                    "position": "The source is stale.",
                    "evidence_refs": ["evidence-b"],
                },
            },
        },
    ))

    record = current.state_snapshot["collaboration_disagreements"][0]
    assert record["disagreement_id"] == "disagreement-1"
    assert record["claim_ids"] == ["claim-1"]
    assert record["positions"]["engine-b"]["position"] == "The source is stale."
    assert record["detected_by"] == "engine-a"
    assert record["detected_by_type"] == "engine"
    assert record["provenance"] == "structured"
    assert record["attestation_provenance"] == "engine_attested"
    assert record["positions"]["engine-b"]["reported_by"] == "engine-a"
    assert record["status"] == "open"
    assert record["authority"] == "none"
    assert current.state_snapshot["unresolved_disagreements"] == ["disagreement-1"]
    assert {
        item["context"] for item in current.state_snapshot["evidence_refs"]
    } == {"disagreement_position"}

    current = _advance(machine, current, _command(
        "engine.disagreement.resolved",
        actor_type="operator",
        actor_id="operator-1",
        task_id="task-a",
        payload={
            "disagreement_id": "disagreement-1",
            "resolution": "The newer evidence wins.",
            "resolved_at": "2026-12-05T00:00:00Z",
        },
    ))

    record = current.state_snapshot["collaboration_disagreements"][0]
    assert record["status"] == "resolved"
    assert record["resolution"] == "The newer evidence wins."
    assert record["resolved_by"] == "operator-1"
    assert record["resolution_provenance"] == "operator_or_director_attested"
    resolution = current.state_snapshot["resolved_disagreements"][0]
    assert resolution["structured"] is True
    assert resolution["resolution_provenance"] == "operator_or_director_attested"
    assert current.state_snapshot["unresolved_disagreements"] == []


def test_legacy_disagreement_remains_accepted_with_explicit_unstructured_provenance():
    machine = MissionStateMachine()
    current = _snapshot()

    current = _advance(machine, current, _command(
        "engine.disagreement.detected",
        actor_type="engine",
        actor_id="risk_engine",
        payload={
            "disagreement_id": "disagreement-legacy",
            "summary": "Conflicting source interpretation.",
        },
    ))

    record = current.state_snapshot["collaboration_disagreements"][0]
    assert record["provenance"] == "legacy_unstructured"
    assert record["positions"] == {}
    assert current.state_snapshot["unresolved_disagreements"] == ["disagreement-legacy"]


def test_structured_disagreement_rejects_unrelated_engine_position_and_missing_position_evidence():
    machine = MissionStateMachine()
    current = _assigned(machine)
    current.state_snapshot["pending_questions"]["question-engine-b"] = {
        "task_id": "task-a",
        "from_engine": "engine-a",
        "to_engine": "engine-b",
    }
    payload = {
        "disagreement_id": "disagreement-scope-1",
        "summary": "Unrelated engine position.",
        "claim_ids": ["claim-1"],
        "positions": {
            "engine-unrelated": {
                "position": "An asserted position.",
                "evidence_refs": ["evidence-unrelated"],
            },
            "engine-a": {
                "position": "A known position.",
                "evidence_refs": ["evidence-a"],
            },
        },
    }
    with pytest.raises(
        MissionTransitionRejected,
        match="disagreement_position_engine_not_in_scope",
    ):
        machine.prepare(current, _command(
            "engine.disagreement.detected",
            actor_type="operator",
            actor_id="operator-1",
            task_id="task-a",
            payload=payload,
        ))

    payload["disagreement_id"] = "disagreement-no-evidence"
    payload["positions"] = {
        "engine-a": {"position": "A known position.", "evidence_refs": ["evidence-a"]},
        "engine-b": {"position": "No supporting reference.", "evidence_refs": []},
    }
    with pytest.raises(
        MissionTransitionRejected,
        match="disagreement_position_evidence_required",
    ):
        machine.prepare(current, _command(
            "engine.disagreement.detected",
            actor_type="operator",
            actor_id="operator-1",
            task_id="task-a",
            payload=payload,
        ))


def test_structured_disagreement_requires_two_engine_positions():
    machine = MissionStateMachine()
    current = _assigned(machine)
    with pytest.raises(
        MissionTransitionRejected,
        match="disagreement_requires_multiple_engine_positions",
    ):
        machine.prepare(current, _command(
            "engine.disagreement.detected",
            actor_type="operator",
            actor_id="operator-1",
            task_id="task-a",
            payload={
                "disagreement_id": "disagreement-single-position",
                "summary": "Only one engine position was supplied.",
                "claim_ids": ["claim-1"],
                "positions": {
                    "engine-a": {
                        "position": "One position is not a disagreement.",
                        "evidence_refs": ["evidence-a"],
                    }
                },
            },
        ))


def test_structured_disagreement_rejects_duplicate_id_and_oversized_positions():
    machine = MissionStateMachine()
    current = _assigned(machine)
    current.state_snapshot["pending_questions"]["question-engine-b"] = {
        "task_id": "task-a",
        "from_engine": "engine-a",
        "to_engine": "engine-b",
    }
    payload = {
        "disagreement_id": "disagreement-1",
        "summary": "Conflict.",
        "claim_ids": ["claim-1"],
        "positions": {
            "engine-a": {"position": "A", "evidence_refs": ["evidence-a"]},
            "engine-b": {"position": "B", "evidence_refs": ["evidence-b"]},
        },
    }
    current = _advance(machine, current, _command(
        "engine.disagreement.detected",
        actor_type="engine",
        actor_id="engine-a",
        task_id="task-a",
        payload=payload,
    ))
    with pytest.raises(MissionTransitionRejected, match="disagreement_id_already_recorded"):
        machine.prepare(current, _command(
            "engine.disagreement.detected",
            actor_type="engine",
            actor_id="engine-a",
            task_id="task-a",
            payload=payload,
        ))
    with pytest.raises(MissionTransitionRejected, match="disagreement_position_limit_exceeded"):
        machine.prepare(current, _command(
            "engine.disagreement.detected",
            actor_type="engine",
            actor_id="engine-a",
            task_id="task-a",
            payload={
                "disagreement_id": "disagreement-2",
                "summary": "Too many positions.",
                "claim_ids": ["claim-1"],
                "positions": {
                    f"engine-{index}": {
                        "position": "A",
                        "evidence_refs": [f"evidence-{index}"],
                    }
                    for index in range(5)
                },
            },
        ))
