"""Route-level proof that the live worker-wave route composes objectives.

The Skill Planner, Skill Registry and SkillService are real. The colony wave and
the durable store are the same in-memory doubles used by the colony dispatch
integration tests.
"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.skill_support import FakeAdapter, FakeAdapterRegistry
from tests.test_director_brand_identity_persistence import (
    _app as _single_agent_app,
    _canonical_payload,
    _runtime as _single_agent_runtime,
)
from tests.test_director_colony_dispatch_integration import (
    BODY,
    HEADERS,
    PATH,
    RecordingColonyStore,
    RecordingRuntime,
    _app,
)

POLICY_START = "<<<KDO_POLICY:BEGIN>>>"
LEGACY_START = "Mission task:"


def _runtime() -> RecordingRuntime:
    runtime = RecordingRuntime(
        RecordingColonyStore(),
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    runtime.adapters = FakeAdapterRegistry([FakeAdapter("fake_writer", "writer.draft")])
    return runtime


def _patch_wave(monkeypatch):
    calls = []

    async def fake_coordinated_wave(runtime, **kwargs):
        calls.append(kwargs)
        return {
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "wave_id": "wave-1",
            "status": "completed",
            "results": [{"agent_id": "agent-a", "status": "completed"}],
            "replayed": False,
        }

    import services.director.orchestration.colony as colony

    monkeypatch.setattr(colony, "run_coordinated_wave", fake_coordinated_wave)
    return calls


def test_disabled_flag_keeps_the_legacy_objective_bundle(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_PROMPT_COMPOSITION_ENABLED", raising=False)
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", raising=False)
    runtime = _runtime()
    app = _app(monkeypatch, runtime)
    calls = _patch_wave(monkeypatch)

    response = TestClient(app).post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    objective = calls[0]["objectives"]["agent-a"]
    assert objective.startswith(LEGACY_START)
    assert POLICY_START not in objective
    assert calls[0]["skill_service"] is None
    assert "prompt_composition" not in response.json()


def test_enabled_flag_composes_a_skill_prompt_for_the_objective(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_PROMPT_COMPOSITION_ENABLED", "true")
    monkeypatch.delenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", raising=False)
    runtime = _runtime()
    app = _app(monkeypatch, runtime)
    calls = _patch_wave(monkeypatch)

    response = TestClient(app).post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    objective = calls[0]["objectives"]["agent-a"]
    assert objective.startswith(POLICY_START)
    assert "<<<KDO_TASK:BEGIN>>>" in objective
    # No skill is registered for capability ``research`` in this fixture, so the
    # composition reports an explicit fallback and never invents one.
    assert "<<<KDO_FALLBACK:BEGIN>>>" in objective

    trace = response.json()["prompt_composition"]
    assert trace["authority"] == "advisory_only"
    assert trace["execution_authority_granted"] is False
    assert trace["publish_permitted"] is False
    task_trace = trace["tasks"]["agent-a"]
    assert task_trace["selected_skills"] == []
    assert task_trace["fallback_used"] is True
    assert task_trace["workspace_id"] == "workspace-a"
    assert task_trace["task_id"] == "task-a"
    assert task_trace["prompt_sha256"].startswith(tuple("0123456789abcdef"))
    assert "Canonical persisted task brief" not in str(task_trace)


def test_single_agent_execute_composes_behind_the_same_flag(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_PROMPT_COMPOSITION_ENABLED", "true")
    runtime = _single_agent_runtime(_canonical_payload())
    runtime.adapters = FakeAdapterRegistry([FakeAdapter("fake_writer", "writer.draft")])
    app = _single_agent_app(monkeypatch, runtime)

    response = TestClient(app).post(
        "/missions/mission-a/orchestration/agents/agent-draft/execute",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_prefix": "agent-draft-idempotency",
            "correlation_id": "agent-draft-correlation",
        },
    )

    assert response.status_code == 200, response.text
    objective = runtime.calls[0]["objective"]
    assert objective.startswith(POLICY_START)
    assert "<<<KDO_FALLBACK:BEGIN>>>" in objective
    # Durable inputs are untouched by prompt composition.
    assert runtime.calls[0]["inputs"]["brand_slug"] == "ships-and-shrugs"
    assert runtime.calls[0]["inputs"]["capability"] == "content.draft_text"
    trace = response.json()["prompt_composition"]
    assert trace["workspace_id"] == "ws-a"
    assert trace["task_id"] == "task-draft"
    assert trace["publish_permitted"] is False


def test_prompt_composition_does_not_change_publish_authority(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_PROMPT_COMPOSITION_ENABLED", "true")
    runtime = _runtime()
    app = _app(monkeypatch, runtime)
    calls = _patch_wave(monkeypatch)

    response = TestClient(app).post(PATH, headers=HEADERS, json=BODY)

    body = response.json()
    # The wave layer still owns admission/execution; composition only shapes the
    # objective string and never adds publishing authority.
    assert body.get("authority") in (None, "advisory_only")
    assert body["prompt_composition"]["publish_permitted"] is False
    assert body["prompt_composition"]["execution_authority_granted"] is False
    assert calls[0]["skill_service"] is None
