from types import SimpleNamespace

import pytest

from services.director.core import Director
from services.director.supervision.contracts import ScopeType


class _FakeMissionStore:
    def __init__(self, director_store):
        self.director_store = director_store


class _FakeSupervisorStore:
    def __init__(self, director_store):
        self.director_store = director_store


class _FakeMissionAdapter:
    def __init__(self, mission_store, *, workspace_id, timeout_seconds):
        self.mission_store = mission_store
        self.workspace_id = workspace_id
        self.timeout_seconds = timeout_seconds


class _FakeRunner:
    identities = []
    adapters = []

    def __init__(self, *, store, workspace_missions, **kwargs):
        self.store = store
        self.adapter = workspace_missions
        self.kwargs = kwargs
        type(self).adapters.append(workspace_missions)

    async def run_cycle(self, identity):
        type(self).identities.append(identity)
        return {
            "status": "committed",
            "cycle_id": "cycle-" + identity.scope.scope_id,
        }


@pytest.mark.asyncio
async def test_workspace_supervision_is_off_by_default(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", raising=False)
    director = Director()

    result = await director._run_workspace_supervision_if_enabled()

    assert result is None
    assert director._workspace_supervision_failures == 0
    assert director._workspace_supervision_circuit_open is False


@pytest.mark.asyncio
async def test_workspace_supervision_uses_exact_workspace_scope_and_bounded_batch(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_POLICY_VERSION", "workspace-supervision/test-v1")
    director = Director()
    director.WORKSPACE_SUPERVISION_BATCH_SIZE = 2
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        director,
        "_read_active_workspace_ids_for_supervision",
        lambda: ["ws-a", "ws-b", "ws-c", "ws-d"],
    )
    monkeypatch.setattr(
        "services.director.orchestration.store.MissionRuntimeStore",
        _FakeMissionStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        _FakeSupervisorStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.observation_adapters.WorkspaceMissionObservationAdapter",
        _FakeMissionAdapter,
    )
    _FakeRunner.identities = []
    _FakeRunner.adapters = []
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )

    first = await director._run_workspace_supervision_if_enabled()
    second = await director._run_workspace_supervision_if_enabled()

    assert first["cycles_attempted"] == 2
    assert first["cycles_committed"] == 2
    assert [item.scope.scope_id for item in _FakeRunner.identities] == [
        "ws-a", "ws-b", "ws-c", "ws-d",
    ]
    assert all(item.scope.scope_type is ScopeType.WORKSPACE for item in _FakeRunner.identities)
    assert all(item.supervisor_id.startswith("director-workspace-supervisor-") for item in _FakeRunner.identities)
    assert [adapter.workspace_id for adapter in _FakeRunner.adapters] == [
        "ws-a", "ws-b", "ws-c", "ws-d",
    ]
    assert all(adapter.timeout_seconds == 8.0 for adapter in _FakeRunner.adapters)
    assert second["workspace_results"][0]["workspace_id"] == "ws-c"


@pytest.mark.asyncio
async def test_workspace_supervision_keeps_processing_other_workspaces_after_one_failure(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", "true")
    director = Director()
    director.WORKSPACE_SUPERVISION_BATCH_SIZE = 2
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        director,
        "_read_active_workspace_ids_for_supervision",
        lambda: ["ws-a", "ws-b"],
    )
    monkeypatch.setattr(
        "services.director.orchestration.store.MissionRuntimeStore",
        _FakeMissionStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        _FakeSupervisorStore,
    )
    monkeypatch.setattr(
        "services.director.supervision.observation_adapters.WorkspaceMissionObservationAdapter",
        _FakeMissionAdapter,
    )

    class OneFailureRunner(_FakeRunner):
        async def run_cycle(self, identity):
            if identity.scope.scope_id == "ws-a":
                raise RuntimeError("synthetic workspace read failure")
            return {"status": "committed", "cycle_id": "cycle-ws-b"}

    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        OneFailureRunner,
    )

    result = await director._run_workspace_supervision_if_enabled()

    assert result["status"] == "partial"
    assert result["failed_workspace_count"] == 1
    assert result["cycles_committed"] == 1
    assert result["workspace_results"][0]["workspace_id"] == "ws-b"
    assert director._workspace_supervision_failures == 0
