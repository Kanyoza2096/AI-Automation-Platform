"""Read-only swarm contribution summary for Mission Control."""
from services.director.orchestration.swarm_summary import summarize_swarm


def test_summarize_swarm_counts_agents_contributions_and_evidence():
    summary = summarize_swarm(
        {
            "agents": {
                "a1": {"status": "completed", "task_id": "t1"},
                "a2": {"status": "running", "task_id": "t2"},
            },
            "task_results": {
                "t1": {
                    "agent_contributions": [
                        {
                            "agent_id": "a1",
                            "status": "completed",
                            "evidence_refs": ["s1", "s2"],
                        },
                        {
                            "agent_id": "a1",
                            "status": "completed",
                            "evidence_refs": ["s2"],
                        },
                    ]
                },
                "t2": {
                    "agent_contributions": [
                        {"agent_id": "a2", "status": "running", "evidence_refs": []}
                    ]
                },
            },
        }
    )

    assert summary["agent_count"] == 2
    assert summary["agent_status_counts"] == {"completed": 1, "running": 1}
    assert summary["contribution_count"] == 3
    assert summary["contribution_status_counts"] == {"completed": 2, "running": 1}
    assert summary["tasks_with_contributions"] == ["t1", "t2"]
    assert summary["evidence_ref_count"] == 2
    assert summary["advisory_only"] is True
    assert summary["execution_authority_granted"] is False


def test_summarize_swarm_is_empty_and_safe_for_missing_state():
    summary = summarize_swarm({})

    assert summary["agent_count"] == 0
    assert summary["contribution_count"] == 0
    assert summary["tasks_with_contributions"] == []
    assert summary["evidence_ref_count"] == 0
    assert summary["advisory_only"] is True
