"""Contract and UI-state tests for the Command Center operational surface.

These tests do not drive a browser. They prove three things that matter for a
governed control surface:

1. The page is a credential-entry shell with no injected state.
2. Every backend path the page calls is an existing, authorised Director route
   with the expected HTTP method - the UI cannot drift onto an invented API.
3. The action payloads carry the fields the Director request models require,
   and the interface keeps honest unavailable/degraded states and never renders
   raw JSON by default.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates" / "command_center_console.html"


def _template_text() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _endpoint_map() -> dict[str, str]:
    text = _template_text()
    block = text.split("const ENDPOINTS={", 1)[1].split("};", 1)[0]
    return dict(re.findall(r"(\w+)\s*:\s*'(/director/[^']+)'", block))


def _director_app():
    from services.director import Director, create_app

    return create_app(Director(supabase_client=None))


def _director_route_index() -> dict[str, set[str]]:
    app = _director_app()
    index: dict[str, set[str]] = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path and methods:
            index.setdefault(path, set()).update(methods)
    return index


# Every endpoint the page uses, with the HTTP method it uses.
_EXPECTED_METHODS = {
    "missions": "GET",
    "missionControl": "GET",
    "missionTimeline": "GET",
    "missionCost": "GET",
    "askEngine": "POST",
    "answerQuestion": "POST",
    "reconcileQuestion": "POST",
    "resolveDisagreement": "POST",
    "approveTask": "POST",
    "rejectTask": "POST",
}


def test_page_is_served_as_credential_shell_with_hardened_headers():
    from routes.command_center_console import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    for path in ("/command-center", "/command-center/missions"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        csp = response.headers["content-security-policy"]
        assert "connect-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "default-src 'self'" in csp


def test_shell_injects_no_mission_state():
    text = _template_text()
    # No server-side state placeholder and no embedded JSON payload.
    assert "__WORKSPACE_ID__" not in text
    assert 'type="application/json"' not in text
    # The initial DOM must not carry a mission id or fabricated objective.
    assert "No mission selected" in text


def test_every_ui_endpoint_resolves_to_a_real_director_route():
    endpoints = _endpoint_map()
    assert set(endpoints) == set(_EXPECTED_METHODS)
    index = _director_route_index()
    missing = []
    wrong_method = []
    for name, full_path in endpoints.items():
        assert full_path.startswith("/director/"), name
        director_path = full_path[len("/director"):]
        method = _EXPECTED_METHODS[name]
        if director_path not in index:
            missing.append((name, director_path))
        elif method not in index[director_path]:
            wrong_method.append((name, director_path, method, sorted(index[director_path])))
    assert not missing, f"UI references non-existent Director routes: {missing}"
    assert not wrong_method, f"UI uses a method the Director route rejects: {wrong_method}"


def test_action_payloads_carry_required_director_model_fields():
    from services.director.api import (
        ApprovalBody,
        MissionDisagreementResolutionBody,
        MissionEngineAnswerBody,
        MissionEngineMessageBody,
        MissionEngineQuestionReconciliationBody,
        RejectBody,
    )

    text = _template_text()
    model_requirements = {
        "answer": (MissionEngineAnswerBody, ("answer_message_id", "idempotency_prefix", "correlation_id")),
        "reconcile": (
            MissionEngineQuestionReconciliationBody,
            ("resolution", "reason", "idempotency_key", "correlation_id"),
        ),
        "disagreement": (
            MissionDisagreementResolutionBody,
            ("resolution", "idempotency_key", "correlation_id"),
        ),
        "ask": (
            MissionEngineMessageBody,
            (
                "task_id",
                "recipient_engine_id",
                "question",
                "recipient_capability",
                "message_id",
                "idempotency_key",
                "correlation_id",
                "round_number",
            ),
        ),
        "approve": (ApprovalBody, ("actor",)),
        "reject": (RejectBody, ("actor", "reason")),
    }
    for label, (model, expected_fields) in model_requirements.items():
        required = set(getattr(model, "model_fields", {}))
        assert set(expected_fields).issubset(required), label
        for field in expected_fields:
            assert field in text, f"{label} payload omits model field {field!r}"


def test_ui_keeps_honest_degraded_and_authority_states():
    text = _template_text()
    # Honest unavailable / degraded states.
    assert "No state is fabricated" in text
    assert "temporarily unavailable" in text
    assert "unavailable" in text
    assert "is not visible in this workspace" in text
    # Authority is never granted by the interface.
    assert "A completed task is not independent verification" in text
    assert "Approving a mission task is not publication authorisation" in text
    assert "recommendation is not admission" in text.lower()
    assert "server-authorised" in text.lower() or "server-side" in text.lower()
    # Publication truth reads the projection's classification, never a guess.
    assert "pub.classification" in text
    assert "never relabelled success" in text
    # No frontend-only permission bypass: actions require a credential first.
    assert "Connect API" in text
    assert "Authentication required" in text


def test_ui_does_not_render_raw_json_by_default():
    text = _template_text()
    assert "innerHTML" not in text
    # JSON.stringify is only used to encode a request body or an error detail,
    # never to display a mission/agent/evidence payload in the document.
    assert "textContent=JSON.stringify" not in text
    assert "JSON.stringify(payload" not in text
    assert "JSON.stringify(data,null,2)" not in text


def test_live_progress_and_collaboration_surfaces_are_wired():
    text = _template_text()
    # Live mission progress + agent collaboration + claims + blockers + budget
    # + evidence + verification + OODA are all present as named surfaces.
    for marker in (
        "Task graph & live progress",
        "Agent collaboration & claims",
        "Blockers & health",
        "Budget & cost",
        "Evidence, verification & publication",
        "OODA outcome & recommendation",
        "Live mission timeline",
        "Execution lifecycle",
    ):
        assert marker in text, marker


# ── Real Director response-shape contract ─────────────────────────────────────


class _FakeMissionRuntime:
    """Minimal runtime returning the persisted shapes the UI dereferences."""

    def __init__(self):
        from types import SimpleNamespace

        self.snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=4,
            status="executing",
            phase="collaboration",
            task_ids=("task-1",),
            plan_id=None,
            state_snapshot={
                "task_status": {"task-1": "approval_required"},
                "task_assignments": {"task-1": {"engine_id": "writer", "capability": "copy"}},
                "engine_progress": {"task-1": 40},
                "agents": {
                    "agent-1": {
                        "task_id": "task-1",
                        "engine_id": "writer",
                        "status": "running",
                        "contribution": {
                            "recommendations": ["Recommend A."],
                            "recorded_at": "2026-12-05T10:00:00Z",
                            "confidence": 0.7,
                        },
                    }
                },
                "task_results": {},
                "evidence_refs": [{"task_id": "task-1", "source_engine": "writer"}],
                "pending_questions": {
                    "q-1": {
                        "from_engine": "writer",
                        "to_engine": "reviewer",
                        "round": 1,
                        "task_id": "task-1",
                        "recipient_capability": "review",
                    }
                },
                "reconciled_questions": [],
                "unresolved_disagreements": ["d-1"],
                "collaboration_challenges": [],
                "collaboration_disagreements": [
                    {
                        "disagreement_id": "d-1",
                        "summary": "Sources disagree",
                        "positions": {"writer": {"position": "A"}, "reviewer": {"position": "B"}},
                    }
                ],
                "resolved_disagreements": [],
                "budget": {"tokens_used": 100, "max_tokens": 1000, "provider_calls": 2, "rounds_used": 1, "max_rounds": 3},
                "mission_request": {"status": "recorded", "request_id": "req-1"},
            },
        )
        self.events = [
            {
                "event_id": "e1",
                "event_type": "engine.question.asked",
                "message_id": "q-1",
                "task_id": "task-1",
                "payload": {"question": "Which source wins?"},
            }
        ]

    async def load_snapshot(self, **kwargs):
        return self.snapshot

    async def timeline(self, **kwargs):
        return self.events

    async def assess_mission_health(self, **kwargs):
        from services.director.orchestration.mission_health import MissionHealthAssessment

        return MissionHealthAssessment(
            classification="DEGRADED",
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            mission_version=4,
            reason_codes=("open_disagreement",),
            evidence_event_ids=("e1",),
            task_counts=(("approval_required", 1),),
        )


def _build_director_app(monkeypatch, *, with_context=True):
    from types import SimpleNamespace

    from services.director import Director, create_app

    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = create_app(Director(supabase_client=None))

    if with_context:
        @app.middleware("http")
        async def canonical_context(request, call_next):
            request.state.request_context = SimpleNamespace(
                workspace_id="workspace-1",
                principal_id="trusted-user-123",
                role="owner",
                species_privileges=False,
                platform_role=None,
            )
            request.state.auth_identity = SimpleNamespace(valid=True)
            return await call_next(request)

    runtime = _FakeMissionRuntime()
    app.state.director_mission_runtime = runtime
    return app


def test_control_response_contains_every_field_the_ui_reads(monkeypatch):
    app = _build_director_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-1/control",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    payload = response.json()

    # Top-level fields the banner reads.
    for key in (
        "mission_id",
        "workspace_id",
        "mission_status",
        "mission_phase",
        "mission_version",
        "objective",
        "task_graph",
        "publication",
        "collaboration",
        "consultations",
        "recommendation",
        "evidence_refs",
        "execution_lifecycle",
        "pending_questions",
        "health",
        "recovery",
        "budget",
        "admission",
        "events",
    ):
        assert key in payload, key

    # Execution lifecycle exposes the five OODA/lifecycle stages the UI renders.
    stages = payload["execution_lifecycle"]["stages"]
    assert set(stages) == {"request", "admission", "authorization", "execution", "evidence"}
    assert stages["request"]["status"] == "recorded"

    # Collaboration carries questions, disagreements and evidence exchange.
    collab = payload["collaboration"]
    assert collab["questions"]["pending_count"] == 1
    assert collab["disagreements"]["open_ids"] == ["d-1"]
    assert "evidence_exchange" in collab and "agreement" in collab

    # Task graph node exposes status/progress/capability/engine.
    node = payload["task_graph"]["nodes"][0]
    for key in ("task_id", "status", "capability", "engine_id", "progress", "agent_count"):
        assert key in node, key
    assert node["status"] == "approval_required"

    # Engine roster and recommendation shapes.
    engine_ids = {engine["engine_id"] for engine in payload["consultations"]["engines"]}
    assert {"writer", "reviewer"}.issubset(engine_ids)
    assert payload["recommendation"]["items"][0]["recommendation"] == "Recommend A."

    # Blocker sources the UI aggregates.
    assert payload["health"]["reason_codes"] == ["open_disagreement"]
    assert "authority" in payload["recovery"]
    assert payload["budget"]["max_rounds"] == 3


def test_control_without_credentials_is_honest_401(monkeypatch):
    app = _build_director_app(monkeypatch, with_context=False)
    response = TestClient(app).get("/missions/mission-1/control")
    assert response.status_code == 401
    # The page maps this to an explicit "Authentication required" state.
    assert "Authentication required" in _template_text()

