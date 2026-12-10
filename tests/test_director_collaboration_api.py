from types import SimpleNamespace

from fastapi.testclient import TestClient


class FakeCollaborationRuntime:
    def __init__(self, *, task_id="task-a"):
        self.task_id = task_id
        self.calls = []
        self.snapshot = SimpleNamespace(
            version=9,
            status="running",
            phase="collaboration",
            task_ids=(task_id,),
            state_snapshot={
                "task_assignments": {
                    task_id: {"engine_id": "engine-a", "capability": "research.analyze"}
                },
                "pending_questions": {},
                "reconciled_questions": [],
                "collaboration_challenges": [],
                "collaboration_disagreements": [],
                "resolved_disagreements": [],
                "unresolved_disagreements": [],
                "evidence_refs": [],
                "budget": {"max_rounds": 3},
            },
        )

    async def load_snapshot(self, **kwargs):
        self.calls.append(("load_snapshot", kwargs))
        return self.snapshot

    async def raise_challenge(self, **kwargs):
        self.calls.append(("raise_challenge", kwargs))
        return SimpleNamespace(version=10)

    async def detect_disagreement(self, **kwargs):
        self.calls.append(("detect_disagreement", kwargs))
        return SimpleNamespace(version=11)

    async def resolve_disagreement(self, **kwargs):
        self.calls.append(("resolve_disagreement", kwargs))
        return SimpleNamespace(version=12)


def _build_app(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a",
            principal_id="trusted-operator",
            role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    runtime = FakeCollaborationRuntime()
    app.state.director_mission_runtime = runtime
    return app, runtime


def test_challenge_route_records_operator_attestation_not_engine_impersonation(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/challenges",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "challenge_id": "challenge-api-1",
            "claim_id": "claim-api-1",
            "challenge": "The cited source is stale.",
            "evidence_refs": ["evidence-api-1"],
            "round_number": 1,
            "idempotency_key": "challenge-api-event-1",
            "correlation_id": "correlation-api-collaboration",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["challenger_engine"] is None
    assert payload["challenger_actor_id"] == "trusted-operator"
    assert payload["challenger_actor_type"] == "operator"
    assert payload["authority"] == "none"
    assert payload["execution_authority_changed"] is False
    call = next(kwargs for name, kwargs in runtime.calls if name == "raise_challenge")
    assert call.get("actor_engine_id") is None
    assert call["actor_id"] == "trusted-operator"
    assert call["actor_type"] == "operator"
    assert call["evidence_refs"] == ["evidence-api-1"]
    assert call["task_id"] == "task-a"


def test_disagreement_route_records_structured_positions(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/disagreements",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "disagreement_id": "disagreement-api-1",
            "task_id": "task-a",
            "summary": "The engines disagree on source quality.",
            "claim_ids": ["claim-api-1"],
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
            "evidence_refs": [],
            "detected_by_engine_id": "engine-a",
            "idempotency_key": "disagreement-api-event-1",
            "correlation_id": "correlation-api-collaboration",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["disagreement_id"] == "disagreement-api-1"
    assert payload["authority"] == "none"
    call = next(kwargs for name, kwargs in runtime.calls if name == "detect_disagreement")
    assert call["positions"]["engine-b"]["position"] == "The source is stale."
    assert call.get("detected_by_engine_id") is None
    assert call["actor_type"] == "operator"
    assert call["actor_id"] == "trusted-operator"
    assert payload["detected_by"] == "trusted-operator"
    assert payload["detected_by_type"] == "operator"
    assert call["task_id"] == "task-a"


def test_disagreement_route_requires_structured_positions(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/disagreements",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "disagreement_id": "disagreement-api-2",
            "summary": "Missing positions.",
            "claim_ids": ["claim-api-1"],
            "idempotency_key": "disagreement-api-event-2",
            "correlation_id": "correlation-api-collaboration",
        },
    )

    assert response.status_code == 422


def test_disagreement_resolution_route_uses_trusted_operator(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/disagreements/disagreement-api-1/resolve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "resolution": "The newer evidence wins.",
            "idempotency_key": "disagreement-api-resolve-1",
            "correlation_id": "correlation-api-collaboration",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["resolution_provenance"] == "operator_or_director_attested"
    call = next(kwargs for name, kwargs in runtime.calls if name == "resolve_disagreement")
    assert call["actor_id"] == "trusted-operator"
    assert call["actor_type"] == "operator"


def test_collaboration_projection_is_read_only_and_bounded(monkeypatch):
    app, _ = _build_app(monkeypatch)
    response = TestClient(app).get(
        "/missions/mission-a/orchestration/collaboration",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_id"] == "mission-a"
    assert payload["mission_version"] == 9
    assert payload["collaboration"]["authority"] == "none"
    assert payload["collaboration"]["side_effect_class"] == "advisory_only"
    assert payload["collaboration"]["loop_guard"]["max_rounds"] == 3
    assert (
        payload["collaboration"]["loop_guard"]["limits"]["max_open_disagreements"]
        == 25
    )
