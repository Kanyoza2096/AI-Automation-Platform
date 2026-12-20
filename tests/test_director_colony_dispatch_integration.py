"""Single-route integration: Phase 4 context guard before colony claims."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


PATH = "/missions/mission-a/orchestration/worker-wave"
HEADERS = {"Authorization": "Bearer valid-user-session"}
BODY = {
    "agent_ids": ["agent-a"],
    "idempotency_prefix": "wave-test-0001",
    "correlation_id": "corr-test-0001",
    "timeout_seconds": 120,
}


class RecordingColonyStore:
    """Durable colony contract that records the order of every step."""

    def __init__(self):
        self.events = []
        self.claims = []
        self.releases = []
        self.artifacts = []
        self.signals = []
        self.wave_lookup = None

    async def get_workspace_task(self, **kwargs):
        self.events.append(("task", kwargs))
        return {
            "id": "task-a",
            "payload": {
                "description": "Canonical persisted task brief",
                "title": "Canonical persisted title",
                "success_criteria": ["cite sources"],
                "depends_on": [],
                "capability": "research",
                "brand_id": "brand-a",
            },
        }

    async def find_worker_wave_by_idempotency_key(self, **kwargs):
        return self.wave_lookup

    async def get_worker_wave(self, **kwargs):
        return None

    async def read_colony_board(self, **kwargs):
        return {"artifacts": [], "signals": [], "claims": []}

    async def read_colony_artifact_stream(
        self, *, workspace_id, mission_id, kind, author_role, task_id
    ):
        versions = [
            row["version"]
            for row in self.artifacts
            if row.get("kind") == kind
            and row.get("author_role") == author_role
            and row.get("task_id") == task_id
        ]
        return {"max_version": max(versions) if versions else 0}

    async def read_colony_artifact(self, *, workspace_id, mission_id, entry_id):
        for row in self.artifacts:
            if row.get("entry_id") == entry_id:
                return {**row, "workspace_id": workspace_id, "mission_id": mission_id}
        return None

    async def claim_colony_work(self, **kwargs):
        self.events.append(("claim", kwargs))
        self.claims.append(kwargs)
        return {
            "claimed": True,
            "claim_id": "claim-1",
            "lease_expires_at": "2026-12-20T12:05:00+00:00",
        }

    async def release_colony_work(self, **kwargs):
        self.events.append(("release", kwargs))
        self.releases.append(kwargs)
        return {"released": True}

    async def publish_colony_artifact(self, **kwargs):
        self.artifacts.append(kwargs)
        return {"entry_id": kwargs["entry_id"], "replayed": False}

    async def publish_colony_signal(self, **kwargs):
        self.signals.append(kwargs)
        return {"signal_id": kwargs["signal_id"], "replayed": False}


class RecordingRuntime:
    def __init__(self, store, *, context_result=None, context_error=None):
        self.store = store
        self.context_result = context_result
        self.context_error = context_error
        self.context_calls = []
        self.snapshot = SimpleNamespace(
            mission_id="mission-a",
            workspace_id="workspace-a",
            version=7,
            state_snapshot={
                "agents": {
                    "agent-a": {
                        "task_id": "task-a",
                        "capability": "research",
                        "engine_id": "engine-a",
                        "status": "spawned",
                    }
                },
                "task_status": {"task-a": "approved"},
            },
        )

    async def load_snapshot(self, **kwargs):
        return self.snapshot

    async def mission_context(self, **kwargs):
        self.store.events.append(("context", kwargs))
        self.context_calls.append(kwargs)
        if self.context_error is not None:
            raise self.context_error
        return self.context_result


class RuntimeWithoutMissionContext(RecordingRuntime):
    mission_context = None


@pytest.fixture
def wave_spy(monkeypatch):
    calls = []

    async def fake_wave(runtime, **kwargs):
        runtime.store.events.append(("wave", kwargs))
        calls.append(kwargs)
        return {
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "wave_id": "wave-1",
            "status": "completed",
            "results": [
                {"agent_id": "agent-a", "status": "completed", "summary": "done"}
            ],
            "replayed": False,
        }

    import services.director.orchestration.colony as colony

    monkeypatch.setattr(colony, "run_spawned_wave", fake_wave)
    return calls


def _app(monkeypatch, runtime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a",
            principal_id="trusted-operator",
            role="operator",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        request.state.workload_principal = None
        return await call_next(request)

    return app


def _event_order(store):
    return [name for name, _ in store.events]


def test_context_blocker_prevents_claims_and_dispatch(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(
            dispatch_permitted=False,
            dispatch_blockers=("route_chain_exceeds_budget", "role_plan_invalid"),
        ),
    )
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail.startswith("worker_wave_context_blocked:")
    assert "route_chain_exceeds_budget" in detail
    assert store.claims == []
    assert wave_spy == []
    assert "claim" not in _event_order(store)
    assert "wave" not in _event_order(store)


def test_context_builder_failure_prevents_claims_and_dispatch(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RecordingRuntime(store, context_error=RuntimeError("assembly down"))
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 503
    assert response.json()["detail"] == "worker_wave_context_unavailable:assembly_failed"
    assert store.claims == []
    assert wave_spy == []
    assert "claim" not in _event_order(store)
    assert "wave" not in _event_order(store)


def test_missing_context_builder_fails_closed(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RuntimeWithoutMissionContext(store)
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 503
    assert response.json()["detail"] == "worker_wave_context_unavailable:phase4_not_deployed"
    assert store.claims == []
    assert wave_spy == []


def test_none_context_is_an_explicit_unavailable_state(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RecordingRuntime(store, context_result=None)
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 503
    assert response.json()["detail"] == "worker_wave_context_unavailable:no_derivable_route"
    assert store.claims == []
    assert wave_spy == []


def test_permitted_context_proceeds_into_colony_after_guard(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] is True
    assert body["wave_id"] == "wave-1"
    assert len(store.claims) == 1
    assert len(wave_spy) == 1
    order = _event_order(store)
    assert order.index("context") < order.index("claim") < order.index("wave")
    assert store.claims[0]["work_key"] == "task-a:research"
    context_call = runtime.context_calls[0]
    assert context_call["mission_id"] == "mission-a"
    assert context_call["workspace_id"] == "workspace-a"
    assert context_call["agent_ids"] == ["agent-a"]
    assert context_call["wave_budget_seconds"] == 120
    assert "Canonical persisted task brief" in context_call["brief"]


def test_publication_failure_is_surfaced_without_relabeling_execution(monkeypatch, wave_spy):
    store = RecordingColonyStore()

    async def board_write_down(**kwargs):
        raise RuntimeError("board write down")

    store.publish_colony_artifact = board_write_down
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(PATH, headers=HEADERS, json=BODY)

    assert response.status_code == 200
    body = response.json()
    # The durable executor's terminal status is authoritative and must not be
    # rewritten because an advisory coordination write failed.
    assert body["status"] == "completed"
    assert body["coordination_degraded"] is True
    assert body["requires_operator_attention"] is True
    assert body["colony"]["persistence_degraded"] is True
    assert any(
        "artifact_publish_failed" in error
        for error in body["colony"]["publication_errors"]
    )


def test_caller_supplied_objectives_and_inputs_are_never_trusted(monkeypatch, wave_spy):
    store = RecordingColonyStore()
    runtime = RecordingRuntime(
        store,
        context_result=SimpleNamespace(dispatch_permitted=True, dispatch_blockers=()),
    )
    client = TestClient(_app(monkeypatch, runtime))
    hostile = {
        **BODY,
        "objectives": {"agent-a": "CALLER HACK OBJECTIVE"},
        "inputs_by_agent": {
            "agent-a": {
                "source_material": "CALLER HACK INPUT",
                "capability": "admin",
            }
        },
    }

    response = client.post(PATH, headers=HEADERS, json=hostile)

    assert response.status_code == 200
    context_call = runtime.context_calls[0]
    assert "Canonical persisted task brief" in context_call["brief"]
    assert "CALLER HACK" not in context_call["brief"]
    wave_call = wave_spy[0]
    assert "Canonical persisted task brief" in wave_call["objectives"]["agent-a"]
    assert "CALLER HACK" not in wave_call["objectives"]["agent-a"]
    assert wave_call["inputs_by_agent"]["agent-a"]["capability"] == "research"
    assert "CALLER HACK" not in str(wave_call["inputs_by_agent"])
    assert store.claims[0]["work_key"] == "task-a:research"
