"""Phase 4: API wiring for the mission context and OODA learning read surface.

These prove the HTTP endpoints are bound to the runtime join rather than being
standalone modules: ``/orchestration/context`` reads ``runtime.mission_context``
and ``/orchestration/learning-signals`` reads ``runtime.ooda_learner``. Both are
read-only and never grant publish authority.
"""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.orchestration.context_assembly import MissionContext


class _Signal:
    def __init__(self, value=1.0):
        self._value = value

    def to_dict(self):
        return {
            "signal_id": "signal:1",
            "value": self._value,
            "execution_authority_granted": False,
        }


class _Learner:
    def __init__(self):
        self.calls = []

    def signals_for(self, workspace_id):
        self.calls.append(workspace_id)
        return (_Signal(),)


class FakeRuntime:
    def __init__(self):
        self.ooda_learner = _Learner()
        self.context_calls = []

    async def mission_context(self, *, mission_id, workspace_id, agent_ids=None,
                              wave_budget_seconds=None, brief=""):
        self.context_calls.append((mission_id, workspace_id, wave_budget_seconds))
        return MissionContext(
            mission_id=mission_id,
            workspace_id=workspace_id,
            publish_blockers=("publish_requires_action_kernel_and_approval",),
        )


def _build_app(monkeypatch, runtime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-1",
            principal_id="trusted-user-123",
            principal_type="human",
            auth_method="supabase_jwt",
            role="owner",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


def test_context_endpoint_returns_operator_view_and_never_permits_publish(monkeypatch):
    runtime = FakeRuntime()
    app = _build_app(monkeypatch, runtime)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/context",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_id"] == "mission-1"
    assert payload["workspace_id"] == "workspace-1"
    assert payload["dispatch_permitted"] is True
    assert payload["publish_permitted"] is False
    assert payload["authority"] == "advisory_only"
    assert runtime.context_calls == [("mission-1", "workspace-1", None)]


def test_context_endpoint_reports_unavailable_without_the_join(monkeypatch):
    app = _build_app(monkeypatch, SimpleNamespace())
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/context",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 503


def test_learning_signals_endpoint_reports_advisory_signals(monkeypatch):
    runtime = FakeRuntime()
    app = _build_app(monkeypatch, runtime)
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/learning-signals",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["configured"] is True
    assert payload["authority"] == "advisory_only"
    assert payload["execution_authority_granted"] is False
    assert payload["publish_authority_granted"] is False
    assert payload["signals"][0]["value"] == 1.0
    assert runtime.ooda_learner.calls == ["workspace-1"]


def test_learning_signals_endpoint_reports_unconfigured_learner(monkeypatch):
    app = _build_app(monkeypatch, SimpleNamespace())
    response = TestClient(app).get(
        "/missions/mission-1/orchestration/learning-signals",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["configured"] is False
    assert payload["signals"] == []


class _WaveRuntime:
    """Runtime fake for the worker-wave dispatch gate."""

    def __init__(self, *, fail_closed: bool):
        self.ooda_learner = _Learner()
        self._fail_closed = fail_closed
        self._snapshot = SimpleNamespace(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            version=1,
            status="running",
            phase="collaboration",
            task_ids=("task-1",),
            state_snapshot={
                "agents": {
                    "agent-1": {
                        "task_id": "task-1",
                        "capability": "research.analyze",
                        "engine_id": "engine-x",
                    }
                }
            },
        )
        self.store = SimpleNamespace(get_workspace_task=self._get_task)

    async def _get_task(self, **kwargs):
        return {
            "id": "task-1",
            "status": "approval_required",
            "payload": {
                "id": "task-1",
                "description": "Research the admitted topic.",
                "capability": "research.analyze",
                "success_criteria": ["be right"],
                "depends_on": [],
            },
        }

    async def load_snapshot(self, **kwargs):
        return self._snapshot

    async def mission_context(self, **kwargs):
        blockers = ("agent_route_unavailable",) if self._fail_closed else ()
        return MissionContext(
            mission_id="mission-1",
            workspace_id="workspace-1",
            dispatch_blockers=blockers,
            publish_blockers=("publish_requires_action_kernel_and_approval",),
        )


def _wave_body():
    return {
        "agent_ids": ["agent-1"],
        "idempotency_prefix": "wave-12345678",
        "correlation_id": "corr-12345678",
        "timeout_seconds": 60.0,
    }


def test_worker_wave_dispatch_gate_blocks_on_fail_closed_context(monkeypatch):
    app = _build_app(monkeypatch, _WaveRuntime(fail_closed=True))
    response = TestClient(app).post(
        "/missions/mission-1/orchestration/worker-wave",
        json=_wave_body(),
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "worker_wave_context_blocked:agent_route_unavailable"
    )


class _NoneContextWaveRuntime(_WaveRuntime):
    async def mission_context(self, **kwargs):
        return None


class _RaisingContextWaveRuntime(_WaveRuntime):
    async def mission_context(self, **kwargs):
        raise RuntimeError("route registry unavailable")


class _AbsentContextWaveRuntime(_WaveRuntime):
    mission_context = None


def _post_wave(monkeypatch, runtime):
    app = _build_app(monkeypatch, runtime)
    return TestClient(app).post(
        "/missions/mission-1/orchestration/worker-wave",
        json=_wave_body(),
        headers={"Authorization": "Bearer valid-user-session"},
    )


def test_worker_wave_gate_fails_closed_when_context_is_none(monkeypatch):
    response = _post_wave(monkeypatch, _NoneContextWaveRuntime(fail_closed=False))
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "worker_wave_context_blocked:context_unavailable_no_agent_route"
    )


def test_worker_wave_gate_fails_closed_when_context_raises(monkeypatch):
    response = _post_wave(monkeypatch, _RaisingContextWaveRuntime(fail_closed=False))
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "worker_wave_context_blocked:context_builder_failed"
    )


def test_worker_wave_gate_fails_closed_when_context_builder_absent(monkeypatch):
    response = _post_wave(monkeypatch, _AbsentContextWaveRuntime(fail_closed=False))
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "worker_wave_context_blocked:context_builder_unavailable"
    )
