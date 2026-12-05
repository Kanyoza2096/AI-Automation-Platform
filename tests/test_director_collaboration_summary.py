from services.director.orchestration.collaboration_summary import summarize_collaboration


def test_summarize_collaboration_counts_provenance_and_limits():
    summary = summarize_collaboration({
        "pending_questions": {
            "q-1": {"task_id": "task-a"},
            "q-2": {"task_id": "task-b"},
        },
        "reconciled_questions": [
            {"resolution": "answered"},
            {"resolution": "timed_out"},
        ],
        "collaboration_challenges": [
            {
                "challenge_id": "c-1",
                "claim_id": "claim-1",
                "task_id": "task-a",
                "challenger_engine": "engine-a",
                "evidence_refs": ["e-1"],
                "status": "open",
            },
            {
                "challenge_id": "c-2",
                "claim_id": "claim-2",
                "task_id": "task-b",
                "challenger_engine": "engine-b",
                "evidence_refs": [],
                "status": "open",
            },
        ],
        "collaboration_disagreements": [
            {
                "disagreement_id": "d-1",
                "summary": "Conflict.",
                "claim_ids": ["claim-1"],
                "positions": {
                    "engine-a": {"position": "A", "evidence_refs": ["e-1"]},
                    "engine-b": {"position": "B", "evidence_refs": ["e-2"]},
                },
                "detected_by": "engine-a",
                "provenance": "structured",
                "status": "open",
            },
            {
                "disagreement_id": "d-2",
                "summary": "Legacy conflict.",
                "claim_ids": [],
                "positions": {},
                "detected_by": "director",
                "provenance": "legacy_unstructured",
                "status": "open",
            },
        ],
        "resolved_disagreements": [
            {
                "disagreement_id": "d-0",
                "resolved_by": "operator-1",
                "resolved_by_type": "operator",
                "resolution_provenance": "operator_or_director_attested",
                "structured": True,
            }
        ],
        "unresolved_disagreements": ["d-1", "d-2"],
        "pending_handoffs": {"task-a": "engine-b", "task-b": "engine-a"},
        "evidence_refs": [
            {
                "ref": "e-1",
                "source_engine": "engine-a",
                "task_id": "task-a",
                "context": "challenge",
            },
            {
                "ref": "e-2",
                "source_engine": "engine-b",
                "task_id": "task-b",
                "context": "disagreement_position",
            },
        ],
        "active_reasoning_round": 2,
        "budget": {"max_rounds": 3},
    })

    assert summary["authority"] == "none"
    assert summary["side_effect_class"] == "advisory_only"
    assert summary["questions"]["pending_count"] == 2
    assert summary["questions"]["by_resolution"] == {"answered": 1, "timed_out": 1}
    assert summary["handoffs"]["pending_count"] == 2
    assert summary["handoffs"]["by_target_engine"] == {"engine-a": 1, "engine-b": 1}
    assert {"task_id": "task-a", "to_engine": "engine-b"} in summary["handoffs"]["pending"]
    assert summary["challenges"]["count"] == 2
    assert summary["challenges"]["open_count"] == 2
    assert summary["challenges"]["by_task"] == {"task-a": 1, "task-b": 1}
    assert summary["disagreements"]["unresolved_count"] == 2
    assert summary["disagreements"]["structured_count"] == 1
    assert summary["disagreements"]["position_count"] == 2
    assert summary["disagreements"]["resolved_count"] == 1
    assert summary["agreement"]["classification"] == "disputed"
    assert summary["agreement"]["open_disagreement_count"] == 2
    assert summary["contradictions"]["count"] == 1
    assert summary["contradictions"]["open_count"] == 1
    assert summary["evidence_exchange"]["total_refs"] == 2
    assert summary["evidence_exchange"]["task_count"] == 2
    assert summary["evidence_exchange"]["by_source_engine"] == {
        "engine-a": 1,
        "engine-b": 1,
    }
    assert summary["provenance"]["structured_challenges"] == 1
    assert summary["provenance"]["structured_disagreements"] == 1
    assert summary["provenance"]["legacy_disagreements"] == 1
    assert summary["provenance"]["resolved_with_provenance"] == 1
    assert summary["loop_guard"]["active_reasoning_round"] == 2
    assert summary["loop_guard"]["max_rounds"] == 3
    assert summary["loop_guard"]["limits"]["max_challenges"] == 25
    assert summary["loop_guard"]["limits"]["max_evidence_references"] == 50


def test_open_challenge_prevents_uncontested_agreement_classification():
    summary = summarize_collaboration({
        "evidence_refs": [{"ref": "e-1", "source_engine": "engine-a"}],
        "collaboration_challenges": [
            {
                "challenge_id": "c-1",
                "claim_id": "claim-1",
                "challenger_engine": None,
                "challenger_actor_id": "operator-1",
                "challenger_actor_type": "operator",
                "challenge": "Please verify the evidence.",
                "evidence_refs": ["e-1"],
                "status": "open",
                "provenance": "operator_attested",
            }
        ],
    })

    assert summary["agreement"]["classification"] == "challenged"
    assert summary["agreement"]["open_challenge_count"] == 1
    assert summary["challenges"]["recent"][0]["challenger_actor_type"] == "operator"
    assert summary["challenges"]["recent"][0]["challenge"] == "Please verify the evidence."


def test_summarize_collaboration_handles_empty_state():
    summary = summarize_collaboration({})

    assert summary["questions"]["pending_count"] == 0
    assert summary["handoffs"]["pending_count"] == 0
    assert summary["handoffs"]["pending"] == []
    assert summary["challenges"]["count"] == 0
    assert summary["disagreements"]["unresolved_count"] == 0
    assert summary["disagreements"]["recent"] == []
    assert summary["agreement"]["classification"] == "unestablished"
    assert summary["contradictions"]["count"] == 0
    assert summary["evidence_exchange"]["total_refs"] == 0
    assert summary["loop_guard"]["limits"]["max_disagreements_per_task"] == 5


def test_summarize_collaboration_bounds_recent_records():
    summary = summarize_collaboration({
        "collaboration_challenges": [
            {
                "challenge_id": f"c-{index}",
                "claim_id": f"claim-{index}",
                "task_id": "task-a",
                "challenger_engine": "engine-a",
                "evidence_refs": ["e"],
                "status": "open",
            }
            for index in range(7)
        ],
        "collaboration_disagreements": [
            {
                "disagreement_id": f"d-{index}",
                "summary": "Conflict.",
                "claim_ids": ["claim-1"],
                "positions": {"engine-a": {"position": "A", "evidence_refs": ["e"]}},
                "detected_by": "engine-a",
                "provenance": "structured",
                "status": "open",
            }
            for index in range(7)
        ],
    })

    assert len(summary["challenges"]["recent"]) == 5
    assert len(summary["disagreements"]["recent"]) == 5
