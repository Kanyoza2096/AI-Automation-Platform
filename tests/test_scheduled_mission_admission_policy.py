from copy import deepcopy

import pytest

from services.director.scheduled_mission_admission import (
    MissionAdmissionPolicyError,
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
    validate_workspace_admission_policy,
    workspace_mission_plan_fingerprint,
    manual_publication_intent_requested,
)


def _policy(**overrides):
    value = {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none", "content_publish": "dual"},
        "max_estimated_tokens": 6000,
        "max_tasks": 6,
        "allowed_specialists": [
            {"engine_id": "content_intelligence", "capability": "research.analyze"},
            {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
        ],
    }
    value.update(overrides)
    return value


def _proposal():
    return {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": "sched_prop_abc",
        "request_id": "request_abc",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "review_required",
        "authority": "none",
        "advisory_only": True,
        "execution_started": False,
        "mission_admitted": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "plan_summary": {"summary": "Prepare the scheduled content brief"},
        "tasks": [
            {
                "task_id": "task-a", "title": "Research", "description": "Research the topic",
                "engine_id": "content_intelligence", "capability": "research.analyze",
                "depends_on": [], "acceptance_criteria": ["Evidence is cited"],
                "estimated_tokens": 1200,
                "allowed_specialists": [{"engine_id": "content_intelligence", "capability": "research.analyze"}],
            },
            {
                "task_id": "task-b", "title": "Health", "description": "Check brand health",
                "engine_id": "condition_engine", "capability": "calculate_brand_health",
                "depends_on": ["task-a"], "acceptance_criteria": ["Health is reported"],
                "estimated_tokens": 800,
                "allowed_specialists": [{"engine_id": "condition_engine", "capability": "calculate_brand_health"}],
            },
        ],
    }


def test_missing_policy_fails_closed_without_approval_or_authority():
    result = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=_proposal(), policy=None
    )
    assert result["decision"] == "blocked"
    assert result["automatic_admission"] is False
    assert result["execution_authority_granted"] is False


def test_explicit_workspace_policy_can_auto_admit_routine_draft_mission():
    result = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=_proposal(), policy=_policy()
    )
    assert result["decision"] == "auto_admit"
    assert result["automatic_admission"] is True
    assert result["approval_mode"] == "none"
    assert result["execution_authority_granted"] is False


def test_content_publishing_is_never_authorized_by_mission_auto_admission():
    result = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=_proposal(), policy=_policy(),
        action_type="content_publish",
    )
    assert result["decision"] == "approval_required"
    assert result["approval_mode"] == "dual"
    assert result["external_action_authority_granted"] is False


def test_unknown_specialist_is_blocked():
    proposal = _proposal()
    proposal["tasks"][0]["engine_id"] = "unregistered_engine"
    result = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    assert result["decision"] == "blocked"
    assert result["reason"] == "task_specialist_not_pre_authorised"


def test_budget_overrun_is_blocked():
    result = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=_proposal(),
        policy=_policy(max_estimated_tokens=1000)
    )
    assert result["decision"] == "blocked"
    assert result["reason"] == "proposal_budget_exceeds_workspace_policy"


def test_proposal_cannot_cross_workspace():
    with pytest.raises(MissionAdmissionPolicyError, match="workspace_mismatch"):
        evaluate_scheduled_mission_admission(
            workspace_id="workspace-b", proposal=_proposal(), policy=_policy()
        )


def test_policy_validation_rejects_invalid_approval_mode():
    with pytest.raises(MissionAdmissionPolicyError, match="approval_mode_invalid"):
        validate_workspace_admission_policy(_policy(
            approval_modes={"scheduled_content_research": "automatic"}
        ))


def test_plan_conversion_requires_auto_admission_and_is_deterministic():
    proposal = _proposal()
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    first = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    second = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    assert first == second
    assert first["workspace_id"] == "workspace-a"
    assert first["mission_id"].startswith("mission_")
    assert first["status"] == "admitted_pending_runtime_authority"
    assert first["execution_started"] is False
    assert first["agents_spawned"] is False
    assert first["external_actions_authorized"] is False


def _scheduled_post_proposal():
    proposal = _proposal()
    proposal.update({
        "trigger_source": "scheduled",
        "correlation_id": "corr-abc",
        "request_fingerprint": "a" * 64,
        "platform": "facebook",
        "scheduled_slot": {
            "date": "2026-12-27",
            "hour": 18,
            "timezone": "Africa/Blantyre",
        },
        "source_job": {
            "source_type": "scheduled_automation_job",
            "workspace_id": "workspace-a",
            "brand_id": "brand-a",
            "automation_job_id": "job-scheduled-post-42",
            "scheduler_job_id": "pub-scheduled-post-42",
            "automation_job_idempotency_key": "scheduled-post-abc",
            "idempotency_key": "scheduled-content:scheduled-post-abc",
            "request_id": "request_abc",
            "correlation_id": "corr-abc",
            "request_fingerprint": "a" * 64,
        },
        "source_record": {
            "type": "scheduled_post",
            "id": "scheduled-row-42",
            "caption": "  Exact original caption  ",
            "scheduled_for": "2026-12-27T16:30:00+00:00",
        },
    })
    return proposal


def test_plan_conversion_preserves_and_fingerprints_scheduled_post_source_identity():
    proposal = _scheduled_post_proposal()
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    assert plan["source_record"] == proposal["source_record"]
    fingerprint = plan["plan_fingerprint"]
    tampered = deepcopy(plan)
    tampered["source_record"]["id"] = "another-row"
    assert workspace_mission_plan_fingerprint(tampered) != fingerprint


def test_plan_conversion_rejects_noncanonical_scheduled_post_timestamp():
    proposal = _scheduled_post_proposal()
    proposal["source_record"]["scheduled_for"] = "2026-12-27T18:30:00+02:00"
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    with pytest.raises(MissionAdmissionPolicyError, match="timestamp_not_canonical"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=proposal, admission_decision=decision
        )


def test_manual_publication_requires_explicit_durable_intent():
    proposal_only = {
        "expected_outcome": "A reviewable content proposal with supporting evidence. "
        "No post is published by this request."
    }
    assert manual_publication_intent_requested(proposal_only) is False
    assert manual_publication_intent_requested({"publication_intent": "true"}) is False
    assert manual_publication_intent_requested({"publication_intent": True}) is True


def test_workspace_plan_fingerprint_survives_database_appended_canonical_task_ids():
    proposal = _proposal()
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    recorded_fingerprint = plan["plan_fingerprint"]

    # The admission RPC adds these canonical IDs after the Python fingerprint
    # is created; the handoff route validates them against mission.task_ids.
    plan["canonical_task_ids"] = ["canonical-task-a", "canonical-task-b"]
    assert workspace_mission_plan_fingerprint(plan) == recorded_fingerprint

    plan["objective"] = "tampered objective"
    assert workspace_mission_plan_fingerprint(plan) != recorded_fingerprint


def test_plan_conversion_preserves_bounded_text_drafting_inputs():
    proposal = _proposal()
    proposal["tasks"].append({
        "task_id": "task-draft",
        "title": "Draft caption",
        "description": "Write a concise Facebook caption.",
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "depends_on": ["task-a"],
        "acceptance_criteria": ["One text-only caption is returned"],
        "estimated_tokens": 900,
        "allowed_specialists": [{
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
        }],
        "inputs_preview": {
            "topic": "Responsible AI adoption",
            "brief": "Write a concise caption about responsible AI adoption.",
            "brand_name": "Brand A",
            "brand_slug": "brand-a",
            "audience": "Existing customers",
            "voice": "Warm and practical",
            "platform": "facebook",
            "source_material": "",
            "access_token": "must-not-pass",
        },
    })
    policy = _policy(allowed_specialists=[
        {"engine_id": "content_intelligence", "capability": "research.analyze"},
        {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
        {"engine_id": "content_drafting", "capability": "content.draft_text"},
    ])
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=policy
    )
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    draft = next(task for task in plan["tasks"] if task["capability"] == "content.draft_text")
    assert draft["inputs_preview"] == {
        "topic": "Responsible AI adoption",
        "brief": "Write a concise caption about responsible AI adoption.",
        "brand_name": "Brand A",
        "brand_slug": "brand-a",
        "audience": "Existing customers",
        "voice": "Warm and practical",
        "platform": "facebook",
        "source_material": "",
    }


def test_scheduled_plan_persists_exact_source_job_correlation():
    proposal = _proposal()
    proposal["trigger_source"] = "scheduled"
    proposal["correlation_id"] = "correlation-123"
    proposal["request_fingerprint"] = "a" * 64
    proposal["scheduled_slot"] = {"date": "2026-12-15", "hour": 9, "timezone": "Africa/Blantyre"}
    proposal["source_job"] = {
        "source_type": "scheduled_automation_job",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "automation_job_id": "automation-job-123",
        "scheduler_job_id": "scheduler-job-123",
        "automation_job_idempotency_key": "brand-a-2026-12-15-9-content",
        "idempotency_key": "scheduled-content:brand-a-2026-12-15-9-content",
        "request_id": "request_abc",
        "correlation_id": "correlation-123",
        "request_fingerprint": "a" * 64,
    }
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision
    )
    assert plan["source_job"] == proposal["source_job"]
    assert plan["plan_fingerprint"]


def test_manual_plan_persists_exact_authenticated_trigger_receipt():
    proposal = _proposal()
    request_id = "8c6eaa9b-cf3a-4f17-8d2a-87e1cfa4fbc2"
    proposal.update({
        "trigger_source": "manual",
        "request_id": request_id,
        "idempotency_key": "manual-content:" + request_id,
        "correlation_id": "5a37b7b8-63d4-5e1e-9a1a-6b7e1b8d1d12",
        "request_fingerprint": "a" * 64,
        "platform": "facebook",
    })
    policy = _policy(
        auto_admit_actions=["manual_content_research"],
        approval_modes={"manual_content_research": "none", "content_publish": "dual"},
    )
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=policy,
        action_type="manual_content_research",
    )
    plan = build_workspace_mission_plan(
        workspace_id="workspace-a", proposal=proposal, admission_decision=decision,
    )
    assert plan["trigger_source"] == "manual"
    assert plan["manual_trigger_receipt"] == {
        "source_type": "authenticated_manual_request",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "request_id": request_id,
        "idempotency_key": "manual-content:" + request_id,
        "correlation_id": proposal["correlation_id"],
        "request_fingerprint": "a" * 64,
        "platform": "facebook",
    }
    assert plan["plan_fingerprint"]


def test_manual_plan_rejects_unbound_trigger_receipt():
    proposal = _proposal()
    proposal.update({
        "trigger_source": "manual",
        "idempotency_key": "manual-content:wrong-request",
        "correlation_id": "correlation-1",
        "request_fingerprint": "b" * 64,
        "platform": "facebook",
    })
    policy = _policy(
        auto_admit_actions=["manual_content_research"],
        approval_modes={"manual_content_research": "none", "content_publish": "dual"},
    )
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=policy,
        action_type="manual_content_research",
    )
    with pytest.raises(MissionAdmissionPolicyError, match="manual_trigger_receipt_invalid"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=proposal, admission_decision=decision,
        )


def test_scheduled_plan_rejects_source_job_scope_or_idempotency_mismatch():
    proposal = _proposal()
    proposal["trigger_source"] = "scheduled"
    proposal["correlation_id"] = "correlation-123"
    proposal["request_fingerprint"] = "b" * 64
    proposal["scheduled_slot"] = {"date": "2026-12-15", "hour": 9, "timezone": "Africa/Blantyre"}
    proposal["source_job"] = {
        "source_type": "scheduled_automation_job",
        "workspace_id": "workspace-other",
        "brand_id": "brand-a",
        "automation_job_id": "automation-job-123",
        "scheduler_job_id": "scheduler-job-123",
        "automation_job_idempotency_key": "brand-a-2026-12-15-9-content",
        "idempotency_key": "scheduled-content:wrong-key",
        "request_id": "request_abc",
        "correlation_id": "correlation-123",
        "request_fingerprint": "b" * 64,
    }
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    with pytest.raises(MissionAdmissionPolicyError, match="source_job_correlation_mismatch"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=proposal, admission_decision=decision
        )


def test_plan_conversion_rejects_human_review_decision():
    decision = {
        "decision": "approval_required",
        "automatic_admission": False,
        "execution_authority_granted": False,
    }
    with pytest.raises(MissionAdmissionPolicyError, match="not_auto_admitted"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=_proposal(), admission_decision=decision
        )


def test_proposal_task_ids_must_be_unique():
    proposal = _proposal()
    proposal["tasks"][1]["task_id"] = proposal["tasks"][0]["task_id"]
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    with pytest.raises(MissionAdmissionPolicyError, match="task_id_duplicate"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=proposal, admission_decision=decision
        )

def test_policy_cannot_mark_external_publish_as_no_approval():
    with pytest.raises(MissionAdmissionPolicyError, match="external_action_cannot_auto_admit"):
        validate_workspace_admission_policy(_policy(
            auto_admit_actions=["scheduled_content_research", "content_publish"],
            approval_modes={"scheduled_content_research": "none", "content_publish": "none"},
        ))


def test_no_approval_mode_requires_explicit_auto_admit_action():
    with pytest.raises(MissionAdmissionPolicyError, match="auto_action_mode_mismatch"):
        validate_workspace_admission_policy(_policy(
            approval_modes={"scheduled_content_research": "none", "research_only": "none"}
        ))

def test_plan_conversion_rejects_dependency_cycle():
    proposal = _proposal()
    proposal["tasks"][0]["depends_on"] = ["task-b"]
    decision = evaluate_scheduled_mission_admission(
        workspace_id="workspace-a", proposal=proposal, policy=_policy()
    )
    with pytest.raises(MissionAdmissionPolicyError, match="dependency_cycle"):
        build_workspace_mission_plan(
            workspace_id="workspace-a", proposal=proposal, admission_decision=decision
        )
