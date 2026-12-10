from types import SimpleNamespace

from services.director.orchestration.mission_control_projection import (
    summarize_consultations,
    summarize_objective,
    summarize_recommendation,
    summarize_recovery_history,
    summarize_task_graph,
)


def test_summarize_consultations_projects_engine_progress_and_followups():
    summary = summarize_consultations({
        "task_ids": ["task-1", "task-2"],
        "task_status": {"task-1": "executing", "task-2": "verified"},
        "task_assignments": {
            "task-1": {"engine_id": "research", "capability": "web"},
            "task-2": {"engine_id": "writer", "capability": "copy"},
        },
        # MissionRuntimeSnapshot persists task progress as a numeric percentage.
        "engine_progress": {"task-1": 55},
        "agents": {
            "agent-1": {
                "task_id": "task-1",
                "engine_id": "research",
                "status": "running",
                "contribution": {
                    "recommendations": ["Verify the source."],
                    "recorded_at": "2026-12-05T10:01:00Z",
                    "confidence": 0.8,
                },
            }
        },
        "task_results": {
            "task-1": {
                # This is the same contribution already stored on agent-1.
                "agent_contributions": [
                    {
                        "agent_id": "agent-1",
                        "engine_id": "research",
                        "recorded_at": "2026-12-05T10:01:00Z",
                    }
                ]
            },
            "task-2": {
                "agent_contributions": [
                    {
                        "agent_id": "agent-2",
                        "engine_id": "writer",
                        "recorded_at": "2026-12-05T10:02:00Z",
                    }
                ]
            }
        },
        "pending_questions": {"q-1": {"to_engine": "research", "task_id": "task-1"}},
        "pending_handoffs": {"task-1": "writer", "task-2": "helper"},
        "collaboration_challenges": [
            {"challenger_engine": "writer", "task_id": "task-1", "status": "open"},
            {"challenger_engine": "research", "task_id": "task-1", "status": "resolved"},
        ],
    })

    assert summary["engine_count"] == 3
    by_engine = {item["engine_id"]: item for item in summary["engines"]}
    assert by_engine["research"]["status"] == "executing"
    assert by_engine["research"]["task_count"] == 1
    assert by_engine["research"]["tasks"][0]["progress"]["percent"] == 55.0
    assert by_engine["research"]["tasks"][0]["progress"]["status"] == "executing"
    assert by_engine["research"]["pending_question_count"] == 1
    assert by_engine["research"]["contribution_count"] == 1
    assert by_engine["research"]["open_challenge_count"] == 0
    assert by_engine["research"]["pending_handoff_count"] == 0
    assert by_engine["writer"]["status"] == "complete"
    assert by_engine["writer"]["contribution_count"] == 1
    assert by_engine["writer"]["open_challenge_count"] == 1
    assert by_engine["writer"]["pending_handoff_count"] == 1
    assert by_engine["helper"]["task_count"] == 0
    assert by_engine["helper"]["pending_handoff_count"] == 1
    assert summary["pending_handoff_count"] == 2
    assert summary["execution_authority_granted"] is False


def test_engine_status_does_not_hide_a_failed_task_behind_running_work():
    from services.director.orchestration.mission_control_projection import _engine_status

    assert _engine_status([
        {"status": "executing"},
        {"status": "failed"},
    ]) == "attention"


def test_summarize_recommendation_consolidates_advisory_items_only():
    summary = summarize_recommendation({
        "agents": {
            "agent-1": {
                "task_id": "task-1",
                "engine_id": "research",
                "contribution": {
                    "recommendations": ["Do A.", "Do A."],
                    "recorded_at": "2026-12-05T10:00:00Z",
                    "confidence": 0.7,
                },
            }
        },
        "task_results": {
            "task-2": {
                "agent_contributions": [
                    {
                        "agent_id": "agent-2",
                        "engine_id": "writer",
                        "recommendations": ["Do B."],
                    }
                ]
            }
        },
    })

    assert summary["status"] == "available"
    assert summary["count"] == 2
    assert [item["recommendation"] for item in summary["items"]] == ["Do A.", "Do B."]
    assert summary["advisory_only"] is True
    assert summary["execution_authority_granted"] is False
    assert summary["admission_required"] is True
    assert (
        summary["transition"]["recommendation_to_strategic_plan"]
        == "separate_governed_action"
    )


def test_summarize_recovery_history_filters_and_removes_retry_authority():
    summary = summarize_recovery_history([
        {"event_id": "e-1", "event_type": "task.assigned", "task_id": "task-1"},
        {
            "event_id": "e-2",
            "event_type": "task.reconciliation.observed",
            "task_id": "task-1",
            "actor_type": "director",
            "actor_id": "director",
            "status": "running",
            "payload": {
                "reason_codes": ["outcome_unknown"],
                "classification": "outcome_unknown",
                "attempt_id": "attempt-1",
                "raw_provider_output": "must not be projected",
            },
        },
    ])

    assert summary["count"] == 1
    event = summary["events"][0]
    assert event["event_type"] == "task.reconciliation.observed"
    assert event["classification"] == "outcome_unknown"
    assert event["reason_codes"] == ["outcome_unknown"]
    assert "raw_provider_output" not in event
    assert event["automatic_retry_permitted"] is False
    assert summary["automatic_retry_permitted"] is False


def test_summarize_task_graph_merges_state_and_canonical_dependencies():
    snapshot = SimpleNamespace(
        task_ids=("task-1", "task-2"),
        state_snapshot={
            "task_ids": ["task-1", "task-2"],
            "task_status": {"task-1": "executing", "task-2": "approval_required"},
            "task_assignments": {
                "task-1": {"engine_id": "research", "capability": "web"},
                "task-2": {"engine_id": "writer", "capability": "copy"},
            },
            "engine_progress": {"task-1": 40},
            "agents": {"agent-1": {"task_id": "task-1"}},
            "task_results": {"task-1": {"agent_contributions": [{"agent_id": "agent-1"}]}},
        },
    )
    graph = {
        "storage_scope": "canonical_workspace_tasks",
        "truncated": False,
        "nodes": [
            {"task_id": "task-1", "description": "Research.", "success_criteria": ["c1"]},
            {"task_id": "task-2", "description": "Write."},
        ],
        "edges": [{"prerequisite": "task-1", "dependent": "task-2", "resolved": True}],
    }

    summary = summarize_task_graph(snapshot, graph)

    assert summary["node_count"] == 2
    assert summary["edge_count"] == 1
    assert summary["dependencies_available"] is True
    assert summary["source"] == "canonical_workspace_tasks"
    node = {item["task_id"]: item for item in summary["nodes"]}["task-1"]
    assert node["engine_id"] == "research"
    assert node["progress"]["percent"] == 40.0
    assert node["progress"]["status"] == "executing"
    assert node["agent_count"] == 1
    assert node["contribution_count"] == 1


def test_summarize_task_graph_marks_bounded_dependency_edges_as_truncated():
    snapshot = SimpleNamespace(
        task_ids=("task-1", "task-2"),
        state_snapshot={"task_ids": ["task-1", "task-2"]},
    )
    graph = {
        "storage_scope": "canonical_workspace_tasks",
        "truncated": False,
        "nodes": [
            {"task_id": "task-1"},
            {"task_id": "task-2"},
        ],
        "edges": [
            {"prerequisite": f"upstream-{index}", "dependent": "task-2", "resolved": False}
            for index in range(51)
        ],
    }

    summary = summarize_task_graph(snapshot, graph)

    assert summary["node_count"] == 2
    assert summary["total_node_count"] == 2
    assert summary["edge_count"] == 51
    assert len(summary["edges"]) == 50
    assert summary["truncated"] is True


def test_summarize_objective_is_explicit_when_plan_is_unavailable():
    unavailable = summarize_objective(None, plan_id="plan-1", reason="plan_not_available")
    assert unavailable["status"] == "unavailable"
    assert unavailable["plan_id"] == "plan-1"
    assert unavailable["reason"] == "plan_not_available"
    assert unavailable["execution_authority_granted"] is False

    available = summarize_objective({
        "plan_id": "plan-1",
        "summary": "Plan summary",
        "revision_version": 2,
        "objective": {
            "description": "Mission objective",
            "success_criteria": ["criterion"],
            "constraints": ["constraint"],
        },
    })
    assert available["status"] == "available"
    assert available["description"] == "Mission objective"
    assert available["success_criteria"] == ["criterion"]
    assert available["constraints"] == ["constraint"]
    assert available["revision_version"] == 2


def test_workspace_native_auto_admission_projection_does_not_claim_human_gates():
    from services.director.orchestration.mission_control_projection import (
        summarize_mission_admission,
    )

    admission = summarize_mission_admission([{
        "event_type": "mission.admitted",
        "payload": {
            "plan_id": "wplan-1",
            "admission_decision": "auto_admit",
            "approval_mode": "none",
            "policy_revision": 4,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        },
    }])

    assert admission["admission_type"] == "workspace_policy"
    assert admission["decision"] == "auto_admit"
    assert admission["approval_mode"] == "none"
    assert admission["policy_revision"] == 4
    assert admission["workspace_plan_id"] == "wplan-1"
    assert admission["requires_human_approval"] is False
    assert admission["strategic_plan_approval_required"] is False
    assert admission["mission_admission_approval_required"] is False
    assert admission["execution_authority_granted"] is False
    assert admission["external_action_authority_granted"] is False


def test_mission_admission_projection_keeps_legacy_gate_separate():
    from services.director.orchestration.mission_control_projection import (
        summarize_mission_admission,
    )

    admission = summarize_mission_admission([], plan_id="legacy-plan")

    assert admission["admission_type"] == "legacy_or_unclassified"
    assert admission["requires_human_approval"] is True
    assert admission["strategic_plan_approval_required"] is True
    assert admission["mission_admission_approval_required"] is True
    assert admission["execution_authority_granted"] is False


def test_workspace_native_plan_objective_projection_is_read_only():
    from services.director.orchestration.mission_control_projection import (
        summarize_workspace_objective,
    )

    objective = summarize_workspace_objective({
        "objective": "Research the scheduled brand content topic.",
        "tasks": [
            {"acceptance_criteria": ["Evidence-backed research", "Citations recorded"]},
            {"acceptance_criteria": ["Evidence-backed research", "Editorial gaps identified"]},
        ],
    }, plan_id="wplan-1")

    assert objective["status"] == "available"
    assert objective["plan_type"] == "workspace_native"
    assert objective["description"] == "Research the scheduled brand content topic."
    assert objective["success_criteria"] == [
        "Evidence-backed research", "Citations recorded", "Editorial gaps identified"
    ]
    assert objective["advisory_only"] is True
    assert objective["execution_authority_granted"] is False


def test_non_none_auto_admission_mode_does_not_appear_automatically_approved():
    from services.director.orchestration.mission_control_projection import (
        summarize_mission_admission,
    )

    admission = summarize_mission_admission([{
        "event_type": "mission.admitted",
        "payload": {
            "admission_decision": "auto_admit",
            "approval_mode": "dual",
            "policy_revision": 5,
        },
    }], plan_id="legacy-plan")

    assert admission["admission_type"] == "legacy_or_unclassified"
    assert admission["requires_human_approval"] is True
