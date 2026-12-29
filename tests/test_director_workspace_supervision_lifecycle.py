import time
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


class _FakeFacebookAdapter:
    def __init__(self, supabase_client, *, workspace_id, provenance_verifier, max_records):
        self.supabase_client = supabase_client
        self.workspace_id = workspace_id
        self.provenance_verifier = provenance_verifier
        self.max_records = max_records


class _FakeRunner:
    identities = []
    adapters = []
    facebook_adapters = []

    def __init__(self, *, store, workspace_missions, facebook_health=None, **kwargs):
        self.store = store
        self.adapter = workspace_missions
        self.facebook_adapter = facebook_health
        self.kwargs = kwargs
        type(self).adapters.append(workspace_missions)
        type(self).facebook_adapters.append(facebook_health)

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
    monkeypatch.setattr(
        "services.director.supervision.observation_adapters.TenantFacebookHealthObservationAdapter",
        _FakeFacebookAdapter,
    )
    monkeypatch.setattr(
        "core.event_provenance_runtime.build_durable_event_provenance_verifier",
        lambda: object(),
    )
    _FakeRunner.identities = []
    _FakeRunner.adapters = []
    _FakeRunner.facebook_adapters = []
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )
    clock = {"now": 100.0}
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock["now"])

    first = await director._run_workspace_supervision_if_enabled()
    clock["now"] += director.PERSISTENT_SUPERVISION_CYCLE_WINDOW_SECONDS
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
    assert [adapter.workspace_id for adapter in _FakeRunner.facebook_adapters] == [
        "ws-a", "ws-b", "ws-c", "ws-d",
    ]
    assert all(adapter.max_records == 25 for adapter in _FakeRunner.facebook_adapters)
    assert all(adapter.provenance_verifier is not None for adapter in _FakeRunner.facebook_adapters)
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



@pytest.mark.asyncio
async def test_workspace_supervision_hook_runs_in_existing_director_loop(monkeypatch):
    from services.director.utils import now

    director = Director()
    director.running = True
    director.last_plan = now()
    director._last_detector_run = now()
    calls = []
    # Dispatch is fenced on a live leadership lease; grant one so the hook
    # ordering assertions below still exercise the dispatch call site.
    director._leader_holder_id = "test-holder"
    director._leader_last_acquired_monotonic = time.monotonic()

    async def observe():
        calls.append("observe")

    async def refresh_mode():
        calls.append("refresh_mode")

    async def platform_supervision():
        calls.append("platform_supervision")

    async def workspace_supervision():
        calls.append("workspace_supervision")

    async def workspace_cognition():
        calls.append("workspace_cognition")

    async def execute_due():
        calls.append("execute_due")

    async def check_briefings():
        calls.append("briefings")

    async def stop_after_iteration(_interval):
        director.running = False

    monkeypatch.setattr(director, "_observe_async", observe)
    monkeypatch.setattr(director, "_refresh_cognition_mode", refresh_mode)
    monkeypatch.setattr(director, "_run_persistent_supervision_if_enabled", platform_supervision)
    monkeypatch.setattr(director, "_run_workspace_supervision_if_enabled", workspace_supervision)
    monkeypatch.setattr(director, "_run_workspace_cognition_if_enabled", workspace_cognition)
    monkeypatch.setattr(director, "_execute_due_async", execute_due)
    monkeypatch.setattr(director, "_check_briefings", check_briefings)
    monkeypatch.setattr("services.director.core.asyncio.sleep", stop_after_iteration)

    await director._main_loop()

    assert calls[:6] == [
        "observe",
        "refresh_mode",
        "platform_supervision",
        "workspace_supervision",
        "workspace_cognition",
        "execute_due",
    ]



@pytest.mark.asyncio
async def test_workspace_supervision_batches_are_rate_limited(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", "true")
    director = Director()
    director.WORKSPACE_SUPERVISION_BATCH_SIZE = 1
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
    _FakeRunner.identities = []
    _FakeRunner.adapters = []
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )
    clock = {"now": 100.0}
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock["now"])

    first = await director._run_workspace_supervision_if_enabled()
    repeated = await director._run_workspace_supervision_if_enabled()
    assert first["cycles_attempted"] == 1
    assert repeated is None
    assert len(_FakeRunner.identities) == 1

    clock["now"] += director.PERSISTENT_SUPERVISION_CYCLE_WINDOW_SECONDS
    next_window = await director._run_workspace_supervision_if_enabled()
    assert next_window["cycles_attempted"] == 1
    assert len(_FakeRunner.identities) == 2
    assert [item.scope.scope_id for item in _FakeRunner.identities] == ["ws-a", "ws-b"]



@pytest.mark.asyncio
async def test_workspace_supervision_releases_only_inactive_idle_cognition_engines(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", "true")
    director = Director()
    director.WORKSPACE_SUPERVISION_BATCH_SIZE = 1
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    director.workspace_cognition.get_or_create("ws-archived")
    director.workspace_cognition.get_or_create("ws-active")
    director._workspace_cognition_hydrated["ws-archived"] = 123
    director._workspace_cognition_assessment_times["ws-archived"] = 99.0
    monkeypatch.setattr(
        director,
        "_read_active_workspace_ids_for_supervision",
        lambda: ["ws-active"],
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
    monkeypatch.setattr(
        "services.director.supervision.observation_adapters.TenantFacebookHealthObservationAdapter",
        _FakeFacebookAdapter,
    )
    monkeypatch.setattr(
        "core.event_provenance_runtime.build_durable_event_provenance_verifier",
        lambda: object(),
    )
    monkeypatch.setattr(
        "services.director.supervision.runner.PersistentSupervisionCycleRunner",
        _FakeRunner,
    )

    result = await director._run_workspace_supervision_if_enabled()

    assert result["cycles_attempted"] == 1
    assert director.workspace_cognition.workspace_ids() == ("ws-active",)
    assert "ws-archived" not in director._workspace_cognition_hydrated
    assert "ws-archived" not in director._workspace_cognition_assessment_times


@pytest.mark.asyncio
async def test_workspace_supervision_never_releases_from_truncated_inventory(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKSPACE_SUPERVISION_ENABLED", "true")
    director = Director()
    director.WORKSPACE_SUPERVISION_BATCH_SIZE = 1
    director.store = SimpleNamespace(
        supabase=object(),
        _execute_with_retry=lambda *_args, **_kwargs: None,
    )
    director.workspace_cognition.get_or_create("ws-beyond-inventory")
    inventory = [f"ws-{index}" for index in range(director.WORKSPACE_SUPERVISION_MAX_WORKSPACES)]
    monkeypatch.setattr(director, "_read_active_workspace_ids_for_supervision", lambda: inventory)
    monkeypatch.setattr("services.director.orchestration.store.MissionRuntimeStore", _FakeMissionStore)
    monkeypatch.setattr("services.director.supervision.store.PersistentSupervisorStore", _FakeSupervisorStore)
    monkeypatch.setattr("services.director.supervision.observation_adapters.WorkspaceMissionObservationAdapter", _FakeMissionAdapter)
    monkeypatch.setattr("services.director.supervision.observation_adapters.TenantFacebookHealthObservationAdapter", _FakeFacebookAdapter)
    monkeypatch.setattr("core.event_provenance_runtime.build_durable_event_provenance_verifier", lambda: object())
    monkeypatch.setattr("services.director.supervision.runner.PersistentSupervisionCycleRunner", _FakeRunner)

    result = await director._run_workspace_supervision_if_enabled()

    assert result["workspace_inventory_capped"] is True
    assert "ws-beyond-inventory" in director.workspace_cognition.workspace_ids()
