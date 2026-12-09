from types import SimpleNamespace

import pytest

from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
    ScheduledProposalValidationError,
    _safe_brand_profile,
    _validate_plan,
)
from services.director.scheduled_mission_requests import build_scheduled_mission_request


def _request():
    return build_scheduled_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        automation_job_id="job_a",
        job_id="pub_20261209_abcdef12",
        automation_job_idempotency_key="brand-a-2026-12-09-7-content",
        slot_date="2026-12-09",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )


def _brand():
    return {
        "id": "brand-a",
        "workspace_id": "workspace-a",
        "name": "Brand A",
        "tone": "friendly",
        "language": "en",
        "audience_description": "Existing customers",
        "status": "active",
    }


def _adapters():
    return [{
        "engine_id": "content_intelligence",
        "scope_type": "workspace",
        "authority": "none",
        "capabilities": ["research.analyze"],
    }]


def _plan(**overrides):
    data = {
        "summary": "Review the scheduled content objective with supporting evidence.",
        "rationale": "The request benefits from independent evidence review.",
        "success_criteria": ["Relevant evidence is gathered", "Findings are attributable"],
        "tasks": [
            {
                "step_id": "research",
                "title": "Gather supporting evidence",
                "objective": "Collect evidence relevant to the scheduled objective.",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "sector": "research",
                "depends_on": [],
                "acceptance_criteria": ["Sources are relevant", "Limitations are recorded"],
                "rationale": "Ground the proposed content in evidence.",
                "estimated_tokens": 1200,
            },
            {
                "step_id": "synthesis",
                "title": "Review the findings",
                "objective": "Summarise findings and identify gaps.",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "sector": "research",
                "depends_on": ["research"],
                "acceptance_criteria": ["Findings are compared", "Evidence gaps are identified"],
                "rationale": "Produce a reviewable recommendation.",
                "estimated_tokens": 1000,
            },
        ],
    }
    data.update(overrides)
    return data


def test_plan_validator_creates_deterministic_workspace_scoped_proposal_tasks():
    request = _request()
    tasks, summary = _validate_plan(
        _plan(), request=request, brand=_brand(), workspace_adapters=_adapters()
    )

    assert len(tasks) == 2
    assert tasks[0]["task_id"].startswith("smtask_")
    assert tasks[0]["task_id"] == _validate_plan(
        _plan(), request=request, brand=_brand(), workspace_adapters=_adapters()
    )[0][0]["task_id"]
    assert tasks[0]["workspace_id"] == "workspace-a"
    assert tasks[0]["brand_id"] == "brand-a"
    assert tasks[0]["scope_type"] == "workspace"
    assert tasks[0]["allowed_specialists"] == [{
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
    }]
    assert tasks[1]["depends_on"] == [tasks[0]["task_id"]]
    assert summary["task_count"] == 2


def test_plan_validator_rejects_capabilities_outside_registered_workspace_adapters():
    invalid = _plan()
    invalid["tasks"][0]["engine_id"] = "meta_engine"
    invalid["tasks"][0]["capability"] = "platform.health.snapshot"
    with pytest.raises(
        ScheduledProposalValidationError,
        match="capability_not_workspace_registered",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=_adapters(),
        )


def test_plan_validator_rejects_dependency_cycles():
    invalid = _plan()
    invalid["tasks"][0]["depends_on"] = ["synthesis"]
    with pytest.raises(
        ScheduledProposalValidationError,
        match="dependency_cycle",
    ):
        _validate_plan(
            invalid, request=_request(), brand=_brand(),
            workspace_adapters=_adapters(),
        )


def test_brand_projection_excludes_secrets_and_unrelated_metadata():
    result = _safe_brand_profile({
        **_brand(),
        "custom_style_guide": "Use the approved editorial voice.",
        "access_token": "must-not-leak",
        "metadata": {"api_key": "must-not-leak"},
        "social_accounts": [{"access_token": "must-not-leak"}],
    })
    assert result["name"] == "Brand A"
    assert result["custom_style_guide"] == "Use the approved editorial voice."
    assert "access_token" not in result
    assert "metadata" not in result
    assert "social_accounts" not in result


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, proposals=None, rpc_result=None):
        self.proposals = list(proposals or [])
        self.rpc_result = rpc_result
        self.rpc_calls = []

    def table(self, name):
        assert name == "director_scheduled_mission_proposals"
        return _FakeQuery(self.proposals)

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=self.rpc_result))


@pytest.mark.asyncio
async def test_processor_replay_returns_existing_proposal_without_calling_planner():
    request = _request()
    client = _FakeSupabase(proposals=[{
        "proposal_id": "sched_prop_existing",
        "workspace_id": "workspace-a",
        "request_id": request["request_id"],
        "request_fingerprint": request["request_fingerprint"],
        "status": "review_required",
    }])
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is True
    assert client.rpc_calls == []


@pytest.mark.asyncio
async def test_processor_keeps_request_retryable_when_another_worker_holds_lease():
    request = _request()
    client = _FakeSupabase(
        proposals=[],
        rpc_result={"claimed": False, "status": "processing"},
    )
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=client,
        gateway=object(),
    )

    assert await processor.process(request) is False
    assert len(client.rpc_calls) == 1
    assert client.rpc_calls[0][0] == "claim_director_scheduled_mission_request"


def test_proposal_migration_enforces_review_only_authority_and_worker_claims():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "213_director_scheduled_mission_proposals.sql"
    ).read_text(encoding="utf-8")
    assert "claim_director_scheduled_mission_request" in migration
    assert "release_director_scheduled_mission_request" in migration
    assert "record_director_scheduled_mission_proposal" in migration
    assert "processing_lease_until" in migration
    assert "p_status = 'review_required' AND NOT EXISTS" in migration
    assert "b.workspace_id::text = p_workspace_id" in migration
    assert "'proposal_ready'" in migration
    assert "p_payload->>'external_actions_authorized' IS DISTINCT FROM 'false'" in migration
    assert "TO service_role" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration
