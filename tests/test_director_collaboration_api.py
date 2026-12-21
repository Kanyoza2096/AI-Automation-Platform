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

    def _review_snapshot(self, *, status="review_required", review_status="pending"):
        review = {
            "round": 1,
            "status": review_status,
            "reviewer_agent_ids": ["review-agent-1"],
            "reviewer_engine": "engine-b",
            "reviewer_wave_id": "wave-api-1",
            "policy": {
                "depth": "independent",
                "require_independent_reviewer": True,
                "max_revision_rounds": 1,
            },
            "authority": "none",
            "side_effect_class": "advisory_only",
        }
        return SimpleNamespace(
            version=13,
            status="running",
            state_snapshot={
                "task_status": {self.task_id: status},
                "task_reviews": {self.task_id: [review]},
                "task_revisions": {},
                "task_revision_rounds": {},
                "agents": {
                    "review-agent-1": {
                        "engine_id": "engine-b",
                        "capability": "review.analyze",
                        "status": "completed",
                        "contribution": {
                            "adapter_invoked": True,
                            "execution_provenance": "advisory_adapter_invocation",
                            "execution_attempt_id": "review-attempt-1",
                            "evidence": [{"ref": "witness:seeded"}],
                        },
                    }
                },
            },
        )

    async def request_task_review(self, **kwargs):
        self.calls.append(("request_task_review", kwargs))
        return self._review_snapshot(review_status="passed")

    async def record_task_review(self, **kwargs):
        self.calls.append(("record_task_review", kwargs))
        return self._review_snapshot(review_status=kwargs["verdict"])

    async def execute_task_revision(self, **kwargs):
        self.calls.append(("execute_task_revision", kwargs))
        snapshot = self._review_snapshot(status="review_required", review_status="passed")
        snapshot.state_snapshot["task_revision_rounds"] = {self.task_id: 1}
        snapshot.state_snapshot["task_revisions"] = {
            self.task_id: [{"revision_round": 1, "findings": ["Seeded finding."]}]
        }
        contribution = SimpleNamespace(
            status="completed",
            engine_id="engine-a",
            capability="draft.write",
            summary="Revised draft.",
        )
        return snapshot, contribution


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


def test_review_request_route_forces_operator_identity_and_no_engine_impersonation(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/review/request",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "complexity_score": 0.7,
            "risk_level": "medium",
            "explicit_required": True,
            "reviewer_estimated_tokens": 1500,
            "idempotency_key": "review-request-api-1",
            "correlation_id": "correlation-api-review",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["task_status"] == "review_required"
    assert payload["review_required"] is True
    assert payload["execution_authority_changed"] is False
    assert payload["adapter_invoked"] is True
    assert payload["review_execution_complete"] is True
    assert payload["review_verdict_recorded"] is True
    assert payload["reviewer_wave_id"] == "wave-api-1"
    assert payload["reviewer_execution"]["adapter_invoked"] is True
    assert payload["reviewer_execution"]["evidence_refs"] == ["witness:seeded"]
    call = next(kwargs for name, kwargs in runtime.calls if name == "request_task_review")
    assert call["director_id"] == "trusted-operator"
    assert call["explicit_required"] is True
    assert "complexity_score" not in call
    assert "risk_level" not in call


def test_review_record_and_revision_routes_are_operator_attested(monkeypatch):
    app, runtime = _build_app(monkeypatch)
    client = TestClient(app)
    record = client.post(
        "/missions/mission-a/orchestration/tasks/task-a/review/record",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "reviewer_agent_id": "review-agent-1",
            "verdict": "challenged",
            "reason_codes": ["seeded_expression_mismatch"],
            "findings": ["The supplied expression does not match the witness."],
            "evidence_refs": ["witness:seeded"],
            "challenge_id": "challenge-api-2",
            "idempotency_key": "review-record-api-1",
            "correlation_id": "correlation-api-review",
        },
    )
    assert record.status_code == 200, record.text
    record_payload = record.json()
    assert record_payload["review_provenance"] == "operator_attested_review"
    assert record_payload["review_attested_by"] == "trusted-operator"
    assert record_payload["authority"] == "none"
    record_call = next(kwargs for name, kwargs in runtime.calls if name == "record_task_review")
    assert record_call["actor_type"] == "operator"
    assert record_call["actor_id"] == "trusted-operator"

    revision = client.post(
        "/missions/mission-a/orchestration/tasks/task-a/revision/request",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_key": "revision-request-api-1",
            "correlation_id": "correlation-api-review",
        },
    )
    assert revision.status_code == 200, revision.text
    revision_payload = revision.json()
    assert revision_payload["task_status"] == "review_required"
    assert revision_payload["revision_rounds_used"] == 1
    assert revision_payload["revision_executed"] is True
    assert revision_payload["adapter_invoked"] is True
    assert revision_payload["review_execution_complete"] is True
    assert revision_payload["review_verdict_recorded"] is True
    assert revision_payload["re_review"]["status"] == "passed"
    assert revision_payload["execution_authority_changed"] is False
    revision_call = next(kwargs for name, kwargs in runtime.calls if name == "execute_task_revision")
    assert revision_call["operator_id"] == "trusted-operator"
    assert revision_call["estimated_tokens"] == 1800
