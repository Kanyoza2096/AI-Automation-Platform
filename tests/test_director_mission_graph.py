import pytest

from dataclasses import asdict

from services.director import Director
from services.director.admission import AdmissionDenied
from services.director.models import Authority, Risk, Sector, Status, Task


class _FailingTaskStore:
    """In-memory store with explicit false-ack and exception injection."""

    def __init__(self, *, false_ids=(), raise_ids=(), raise_once_ids=()):
        self.false_ids = set(false_ids)
        self.raise_ids = set(raise_ids)
        self.raise_once_ids = set(raise_once_ids)
        self.saved = {}
        self.attempts = []

    async def save_task(self, task):
        self.attempts.append(task.id)
        if task.id in self.raise_ids:
            raise RuntimeError("database unavailable")
        if task.id in self.raise_once_ids:
            self.raise_once_ids.discard(task.id)
            raise RuntimeError("transient database failure")
        if task.id in self.false_ids:
            return False
        self.saved[task.id] = asdict(task)
        return True

    async def get_task(self, task_id):
        return self.saved.get(task_id)


def _task(task_id, status=Status.PLANNED):
    return Task(
        id=task_id, sector=Sector.SELF, description=task_id,
        capability="self_diagnostic", authority=Authority.SUGGEST,
        risk=Risk.LOW, status=status,
    )


@pytest.mark.asyncio
async def test_mission_dependency_is_persisted_and_graph_exposes_edge():
    director = Director(supabase_client=None)
    director.tasks = {"a": _task("a"), "b": _task("b")}

    result = await director.add_task_dependency("b", "a")
    graph = director.mission_graph()

    assert result["changed"] is True
    assert director.tasks["b"].depends_on == ["a"]
    assert director.tasks["a"].mission_id == director.tasks["b"].mission_id
    assert graph["edges"] == [{"prerequisite": "a", "dependent": "b", "resolved": True}]
    assert await director.store.get_task("b") is not None


@pytest.mark.asyncio
async def test_dependency_write_failure_fails_closed_and_restores_memory():
    from dataclasses import asdict
    import copy

    director = Director(supabase_client=None)
    dependent, prerequisite = _task("dependent"), _task("prerequisite")

    class FailingStore:
        def __init__(self, fail_on):
            self.fail_on = fail_on
            self.calls = 0
            self.rows = {}

        async def save_task(self, task):
            self.calls += 1
            if self.calls == self.fail_on:
                return False
            self.rows[task.id] = copy.deepcopy(asdict(task))
            return True

    store = FailingStore(fail_on=1)
    director.store = store
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None
    assert store.rows == {}


@pytest.mark.asyncio
async def test_second_dependency_write_failure_compensates_persisted_prerequisite():
    from dataclasses import asdict
    import copy

    director = Director(supabase_client=None)
    dependent, prerequisite = _task("dependent"), _task("prerequisite")

    class FailingSecondWriteStore:
        def __init__(self):
            self.calls = 0
            self.rows = {}

        async def save_task(self, task):
            self.calls += 1
            if self.calls == 2:
                return False
            self.rows[task.id] = copy.deepcopy(asdict(task))
            return True

    store = FailingSecondWriteStore()
    director.store = store
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None
    assert "dependent" not in store.rows
    assert store.rows["prerequisite"]["depends_on"] == []
    assert store.rows["prerequisite"]["mission_id"] is None


@pytest.mark.asyncio
async def test_dependency_write_exception_is_compensated_and_reported():
    from dataclasses import asdict
    import copy

    director = Director(supabase_client=None)
    dependent, prerequisite = _task("dependent"), _task("prerequisite")

    class RaisingSecondWriteStore:
        def __init__(self):
            self.calls = 0
            self.rows = {}

        async def save_task(self, task):
            self.calls += 1
            if self.calls == 2:
                raise TimeoutError("write acknowledgement lost")
            self.rows[task.id] = copy.deepcopy(asdict(task))
            return True

    store = RaisingSecondWriteStore()
    director.store = store
    director.tasks = {dependent.id: dependent, prerequisite.id: prerequisite}

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("dependent", "prerequisite")

    assert dependent.depends_on == []
    assert dependent.mission_id is None
    assert prerequisite.mission_id is None
    assert store.rows["dependent"]["depends_on"] == []
    assert store.rows["prerequisite"]["mission_id"] is None


@pytest.mark.asyncio
async def test_scheduler_does_not_publish_blocked_when_persistence_is_unconfirmed(monkeypatch):
    director = Director(supabase_client=None)
    prerequisite = _task("failed-prerequisite", Status.FAILED)
    dependent = _task("dependent")
    dependent.depends_on = [prerequisite.id]
    director.tasks = {prerequisite.id: prerequisite, dependent.id: dependent}
    published = []

    class RejectingStore:
        async def save_task(self, task):
            return False

    director.store = RejectingStore()
    monkeypatch.setattr("services.director.core._publish_event", lambda *args, **kwargs: published.append(args))

    await director._execute_due_async()

    assert dependent.status == Status.PLANNED
    assert dependent.error is None
    assert dependent.result is None
    assert published == []


@pytest.mark.asyncio
async def test_workspace_task_is_excluded_from_global_startup_restore_and_hydrated_on_demand():
    director = Director(supabase_client=None)

    class MemoryTaskStore:
        def __init__(self):
            self.rows = []

        async def save_task(self, task):
            self.rows = [row for row in self.rows if row["id"] != task.id]
            self.rows.append({
                "id": task.id,
                "scope_type": task.scope_type,
                "workspace_id": task.workspace_id,
                "payload": asdict(task),
            })
            return True

        async def list_tasks(self, limit=200, **kwargs):
            return list(self.rows)

        async def get_task(self, task_id):
            return next((row for row in self.rows if row["id"] == task_id), None)

    director.store = MemoryTaskStore()
    task = Task(
        id="workspace-task", sector=Sector.SELF, description="workspace-task",
        capability="self_diagnostic", authority=Authority.SUGGEST, risk=Risk.LOW,
        workspace_id="workspace-alpha", mission_id="mission-alpha",
    )
    await director.store.save_task(task)

    restarted = Director(supabase_client=None)
    restarted.store = director.store
    result = await restarted._restore_tasks()

    # Tenant-owned records must never be put into the global Director
    # scheduler projection during process startup.
    assert result["restored"] == 0
    assert "workspace-task" not in restarted.tasks

    # The same canonical row remains available through exact-scope,
    # request-triggered hydration for its owning workspace.
    restored = await restarted.hydrate_task(
        "workspace-task",
        workspace_id="workspace-alpha",
        mission_id="mission-alpha",
    )
    assert restored is not None
    assert restored.workspace_id == "workspace-alpha"
    assert restored.scope_type == "workspace"
    assert restored.mission_id == "mission-alpha"
    # Request hydration must not pollute the shared Director scheduler map.
    assert "workspace-task" not in restarted.tasks


def test_workspace_task_can_be_approved_and_rejected_without_global_scheduler_registration():
    director = Director(supabase_client=None)
    approved = _task("workspace-approval", Status.APPROVAL)
    approved.workspace_id = "ws-alpha"
    approved.scope_type = "workspace"

    result = director.approve(approved.id, "workspace-operator", task=approved)
    assert result.status == Status.APPROVED
    assert result.approved_by == "workspace-operator"
    assert approved.id not in director.tasks

    rejected = _task("workspace-rejection", Status.APPROVAL)
    rejected.workspace_id = "ws-alpha"
    rejected.scope_type = "workspace"
    result = director.reject(rejected.id, "workspace-operator", "not appropriate", task=rejected)
    assert result.status == Status.CANCELLED
    assert "not appropriate" in result.error
    assert rejected.id not in director.tasks


@pytest.mark.asyncio
async def test_workspace_dependency_fails_closed_without_atomic_store():
    director = Director(supabase_client=None)
    dependent = _task("workspace-dependent")
    prerequisite = _task("workspace-prerequisite")
    for task in (dependent, prerequisite):
        task.workspace_id = "ws-alpha"
        task.scope_type = "workspace"
        task.mission_id = "mission-alpha"

    with pytest.raises(RuntimeError, match="requires_atomic_store"):
        await director.add_task_dependency(
            dependent.id, prerequisite.id,
            task=dependent, dependency=prerequisite,
        )


@pytest.mark.asyncio
async def test_mission_dependency_rejects_cycles_and_self_edges():
    director = Director(supabase_client=None)
    director.tasks = {"a": _task("a"), "b": _task("b"), "c": _task("c")}
    await director.add_task_dependency("b", "a")
    await director.add_task_dependency("c", "b")

    with pytest.raises(ValueError, match="cycle"):
        await director.add_task_dependency("a", "c")
    with pytest.raises(ValueError, match="itself"):
        await director.add_task_dependency("a", "a")



@pytest.mark.asyncio
async def test_concurrent_opposite_dependency_edges_cannot_create_cycle():
    import asyncio
    from dataclasses import asdict
    import copy

    director = Director(supabase_client=None)

    class YieldingStore:
        def __init__(self):
            self.rows = {}

        async def save_task(self, task):
            await asyncio.sleep(0)
            self.rows[task.id] = copy.deepcopy(asdict(task))
            return True

    director.store = YieldingStore()
    director.tasks = {"a": _task("a"), "b": _task("b")}
    results = await asyncio.gather(
        director.add_task_dependency("a", "b"),
        director.add_task_dependency("b", "a"),
        return_exceptions=True,
    )

    assert sum(isinstance(item, dict) and item.get("changed") for item in results) == 1
    assert sum(isinstance(item, ValueError) and "cycle" in str(item) for item in results) == 1
    graph = director.mission_graph()
    assert len(graph["edges"]) == 1


@pytest.mark.asyncio
async def test_scheduler_does_not_run_dependent_before_prerequisite_succeeds(monkeypatch):
    director = Director(supabase_client=None)
    prerequisite = _task("a")
    dependent = _task("b")
    dependent.depends_on = ["a"]
    director.tasks = {"a": prerequisite, "b": dependent}
    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(director, "_execute_with_semaphore", record)
    await director._execute_due_async()
    assert executed == ["a"]

    prerequisite.status = Status.COMPLETED
    await director._execute_due_async()
    assert executed == ["a", "b"]


@pytest.mark.asyncio
async def test_scheduler_blocks_dependent_when_prerequisite_fails(monkeypatch):
    director = Director(supabase_client=None)
    prerequisite = _task("a", Status.FAILED)
    dependent = _task("b")
    dependent.depends_on = ["a"]
    director.tasks = {"a": prerequisite, "b": dependent}
    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(director, "_execute_with_semaphore", record)
    await director._execute_due_async()

    assert executed == []
    assert dependent.status == Status.BLOCKED
    assert dependent.error == "mission_dependency_unavailable:a"


@pytest.mark.asyncio
async def test_mission_dependency_rejects_cross_mission_edge():
    director = Director(supabase_client=None)
    a, b = _task("a"), _task("b")
    a.mission_id, b.mission_id = "mission-a", "mission-b"
    director.tasks = {"a": a, "b": b}

    with pytest.raises(ValueError, match="different missions"):
        await director.add_task_dependency("b", "a")


@pytest.mark.asyncio
async def test_dependency_false_ack_on_prerequisite_rolls_back_memory():
    director = Director(supabase_client=None)
    a, b = _task("a"), _task("b")
    director.tasks = {"a": a, "b": b}
    director.store = _FailingTaskStore(false_ids={"a"})

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("b", "a")

    assert b.depends_on == []
    assert a.mission_id is None
    assert b.mission_id is None
    assert director.store.saved == {}


@pytest.mark.asyncio
async def test_dependency_false_ack_on_dependent_compensates_prerequisite():
    director = Director(supabase_client=None)
    a, b = _task("a"), _task("b")
    director.tasks = {"a": a, "b": b}
    director.store = _FailingTaskStore(false_ids={"b"})

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("b", "a")

    assert b.depends_on == []
    assert a.mission_id is None
    assert b.mission_id is None
    assert director.store.saved["a"]["mission_id"] is None
    assert director.store.saved["a"]["depends_on"] == []


@pytest.mark.asyncio
async def test_dependency_exception_compensates_and_rolls_back_memory():
    director = Director(supabase_client=None)
    a, b = _task("a"), _task("b")
    director.tasks = {"a": a, "b": b}
    director.store = _FailingTaskStore(raise_once_ids={"b"})

    with pytest.raises(RuntimeError, match="persistence_failed"):
        await director.add_task_dependency("b", "a")

    assert b.depends_on == []
    assert a.mission_id is None
    assert b.mission_id is None
    assert director.store.saved["a"]["mission_id"] is None
    assert director.store.saved["b"]["mission_id"] is None


@pytest.mark.asyncio
async def test_dependency_unrecoverable_write_reports_uncertain_state():
    director = Director(supabase_client=None)
    a, b = _task("a"), _task("b")
    director.tasks = {"a": a, "b": b}
    director.store = _FailingTaskStore(raise_ids={"a"})

    with pytest.raises(RuntimeError, match="persistence_uncertain"):
        await director.add_task_dependency("b", "a")

    assert b.depends_on == []
    assert a.mission_id is None
    assert b.mission_id is None


@pytest.mark.asyncio
async def test_scheduler_does_not_publish_blocked_state_without_durable_ack(monkeypatch):
    director = Director(supabase_client=None)
    prerequisite = _task("a", Status.FAILED)
    dependent = _task("b")
    dependent.depends_on = ["a"]
    director.tasks = {"a": prerequisite, "b": dependent}
    director.store = _FailingTaskStore(false_ids={"b"})
    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(director, "_execute_with_semaphore", record)
    await director._execute_due_async()

    assert executed == []
    assert dependent.status == Status.PLANNED
    assert dependent.error is None
    assert dependent.result is None


@pytest.mark.asyncio
async def test_hydrate_task_enforces_workspace_and_mission_scope():
    source = Director(supabase_client=None)
    task = _task("scoped-task")
    task.workspace_id = "ws-a"
    task.mission_id = "mission-a"
    await source.store.save_task(task)

    restarted = Director(supabase_client=None)
    restarted.store = source.store

    assert await restarted.hydrate_task("scoped-task", workspace_id="ws-b") is None
    assert "scoped-task" not in restarted.tasks
    assert await restarted.hydrate_task(
        "scoped-task", workspace_id="ws-a", mission_id="mission-b"
    ) is None
    assert "scoped-task" not in restarted.tasks

    hydrated = await restarted.hydrate_task(
        "scoped-task", workspace_id="ws-a", mission_id="mission-a"
    )
    assert hydrated is not None
    assert hydrated.workspace_id == "ws-a"
    assert hydrated.scope_type == "workspace"
    assert hydrated.mission_id == "mission-a"
    assert "scoped-task" not in restarted.tasks


@pytest.mark.parametrize(
    "row_scope,row_workspace,payload_scope,payload_workspace",
    [
        ("platform", "ws-a", "workspace", "ws-a"),
        ("legacy_unclassified", "ws-a", "workspace", "ws-a"),
        ("workspace", "ws-b", "workspace", "ws-a"),
        ("workspace", "ws-a", "platform", "ws-a"),
        ("workspace", "ws-a", "workspace", "ws-b"),
        ("workspace", None, "workspace", "ws-a"),
    ],
)
@pytest.mark.asyncio
async def test_hydrate_task_rejects_conflicting_row_or_payload_ownership(
    row_scope, row_workspace, payload_scope, payload_workspace,
):
    task = _task("conflicting-scope")
    task.workspace_id = "ws-a"
    task.mission_id = "mission-a"
    payload = asdict(task)
    payload["scope_type"] = payload_scope
    payload["workspace_id"] = payload_workspace

    class ConflictingTaskStore:
        async def get_task(self, task_id):
            return {
                "id": task_id,
                "scope_type": row_scope,
                "workspace_id": row_workspace,
                "payload": payload,
            }

    restarted = Director(supabase_client=None)
    restarted.store = ConflictingTaskStore()

    assert await restarted.hydrate_task(
        "conflicting-scope", workspace_id="ws-a", mission_id="mission-a",
    ) is None
    assert "conflicting-scope" not in restarted.tasks


@pytest.mark.asyncio
async def test_hydrate_task_rejects_payload_identity_that_differs_from_canonical_row():
    task = _task("different-payload-id")
    task.workspace_id = "ws-a"
    task.mission_id = "mission-a"
    payload = asdict(task)
    payload["id"] = "different-payload-id"

    class MismatchedIdentityStore:
        async def get_task(self, task_id):
            assert task_id == "canonical-task-id"
            return {
                "id": "canonical-task-id",
                "scope_type": "workspace",
                "workspace_id": "ws-a",
                "payload": payload,
            }

    restarted = Director(supabase_client=None)
    restarted.store = MismatchedIdentityStore()

    assert await restarted.hydrate_task(
        "canonical-task-id", workspace_id="ws-a", mission_id="mission-a",
    ) is None
    assert "canonical-task-id" not in restarted.tasks
    assert "different-payload-id" not in restarted.tasks


@pytest.mark.asyncio
async def test_hydrate_task_uses_canonical_row_ownership_for_legacy_payload():
    task = _task("legacy-payload-task")
    task.mission_id = "mission-a"
    payload = asdict(task)
    payload.pop("workspace_id", None)
    payload.pop("scope_type", None)

    class LegacyPayloadStore:
        async def get_task(self, task_id):
            return {
                "id": task_id,
                "scope_type": "workspace",
                "workspace_id": "ws-a",
                "payload": payload,
            }

    restarted = Director(supabase_client=None)
    restarted.store = LegacyPayloadStore()

    hydrated = await restarted.hydrate_task(
        "legacy-payload-task", workspace_id="ws-a", mission_id="mission-a",
    )

    assert hydrated is not None
    assert hydrated.workspace_id == "ws-a"
    assert hydrated.scope_type == "workspace"


@pytest.mark.asyncio
async def test_hydrate_task_surfaces_store_unavailability_instead_of_missing_task():
    class UnavailableTaskStore:
        async def get_task(self, task_id):
            raise RuntimeError("database unavailable")

    restarted = Director(supabase_client=None)
    restarted.store = UnavailableTaskStore()

    with pytest.raises(RuntimeError, match="director_task_hydration_unavailable"):
        await restarted.hydrate_task("task-a", workspace_id="ws-a")
    assert "task-a" not in restarted.tasks


@pytest.mark.asyncio
async def test_startup_restore_rebuilds_persisted_mission_graph():
    director = Director(supabase_client=None)
    prerequisite = _task("persisted-a", Status.COMPLETED)
    dependent = _task("persisted-b")
    dependent.depends_on = ["persisted-a"]
    prerequisite.mission_id = dependent.mission_id = "mission-persisted"
    await director.store.save_task(prerequisite)
    await director.store.save_task(dependent)

    restarted = Director(supabase_client=None)
    restarted.store = director.store
    result = await restarted._restore_tasks()

    assert result == {"restored": 2, "flagged_for_reconciliation": 0, "errors": 0}
    graph = restarted.mission_graph("mission-persisted")
    assert {node["task_id"] for node in graph["nodes"]} == {"persisted-a", "persisted-b"}
    assert graph["edges"] == [{"prerequisite": "persisted-a", "dependent": "persisted-b", "resolved": True}]


@pytest.mark.asyncio
async def test_startup_restore_rejects_workspace_and_legacy_rows_from_platform_projection():
    platform_task = _task("platform-task")
    workspace_task = _task("workspace-task")
    workspace_task.workspace_id = "ws-a"
    legacy_task = _task("legacy-task")
    legacy_task.scope_type = "legacy_unclassified"
    conflicting_payload = _task("conflicting-payload")
    conflicting_payload.workspace_id = "ws-a"

    class MixedScopeStore:
        async def list_tasks(self, limit=200, **kwargs):
            return [
                {
                    "id": platform_task.id,
                    "scope_type": "platform",
                    "workspace_id": None,
                    "payload": asdict(platform_task),
                },
                {
                    "id": workspace_task.id,
                    "scope_type": "workspace",
                    "workspace_id": "ws-a",
                    "payload": asdict(workspace_task),
                },
                {
                    "id": legacy_task.id,
                    "scope_type": "legacy_unclassified",
                    "workspace_id": None,
                    "payload": asdict(legacy_task),
                },
                {
                    "id": conflicting_payload.id,
                    "scope_type": "platform",
                    "workspace_id": None,
                    "payload": asdict(conflicting_payload),
                },
            ]

    restarted = Director(supabase_client=None)
    restarted.store = MixedScopeStore()

    result = await restarted._restore_tasks()

    assert result == {"restored": 1, "flagged_for_reconciliation": 0, "errors": 3}
    assert set(restarted.tasks) == {"platform-task"}
    assert restarted.tasks["platform-task"].scope_type == "platform"


@pytest.mark.asyncio
async def test_restore_holds_legacy_task_without_capability_without_rewriting_record(monkeypatch):
    director = Director(supabase_client=None)
    legacy = _task("legacy-missing-capability")
    await director.store.save_task(legacy)
    stored = director.store.tasks[legacy.id]
    stored.pop("capability")

    restarted = Director(supabase_client=None)
    restarted.store = director.store
    result = await restarted._restore_tasks()

    restored = restarted.tasks[legacy.id]
    assert result == {"restored": 1, "flagged_for_reconciliation": 1, "errors": 0}
    assert restored.capability == "legacy_unclassified"
    assert restored.status == Status.FLAGGED
    assert "manual reconciliation required" in restored.error
    assert restored.result["status"] == "reconciliation_required"

    executed = []
    async def record(task_id):
        executed.append(task_id)
    monkeypatch.setattr(restarted, "_execute_with_semaphore", record)
    await restarted._execute_due_async()
    assert executed == []

    # The original record is left untouched; the in-memory hold is not a
    # schema repair or a production-record rewrite.
    assert "capability" not in stored
    assert stored["status"] == Status.PLANNED.value


@pytest.mark.asyncio
async def test_restore_keeps_in_flight_task_held_when_durable_hold_is_not_acknowledged(monkeypatch):
    task = _task("ambiguous-unacked", Status.EXECUTING)

    class UnacknowledgedRestoreStore:
        async def list_tasks(self, limit=200, **kwargs):
            return [{
                **asdict(task),
                "scope_type": "platform",
                "workspace_id": None,
            }]

        async def save_task(self, updated):
            return False

    restarted = Director(supabase_client=None)
    restarted.store = UnacknowledgedRestoreStore()
    result = await restarted._restore_tasks()

    restored = restarted.tasks["ambiguous-unacked"]
    assert result == {"restored": 1, "flagged_for_reconciliation": 1, "errors": 1}
    assert restored.status == Status.FLAGGED
    assert restored.result["status"] == "reconciliation_required"

    executed = []

    async def record(task_id):
        executed.append(task_id)

    monkeypatch.setattr(restarted, "_execute_with_semaphore", record)
    await restarted._execute_due_async()
    assert executed == []


@pytest.mark.asyncio
async def test_restore_flags_in_flight_task_to_prevent_duplicate_side_effect():
    director = Director(supabase_client=None)
    in_flight = _task("ambiguous", Status.EXECUTING)
    await director.store.save_task(in_flight)

    restarted = Director(supabase_client=None)
    restarted.store = director.store
    result = await restarted._restore_tasks()

    restored = restarted.tasks["ambiguous"]
    assert result["flagged_for_reconciliation"] == 1
    assert restored.status == Status.FLAGGED
    assert restored.result["status"] == "reconciliation_required"
    persisted = await restarted.store.get_task("ambiguous")
    assert persisted["status"] == Status.FLAGGED.value


class _MissionAdmissionStore:
    durable = False

    def __init__(self):
        self.receipts = {}
        self.brand_checks = []

    async def stage_mission_admission(self, **kwargs):
        key = (kwargs["workspace_id"], kwargs["idempotency_key"])
        prior = self.receipts.get(key)
        if prior:
            if prior["fingerprint"] != kwargs["request_fingerprint"]:
                raise ValueError("mission_idempotency_conflict")
            return {"mission_id": prior["mission_id"], "task_ids": prior["task_ids"], "replayed": True}
        ids = [row["id"] for row in kwargs["tasks"]]
        self.receipts[key] = {
            "fingerprint": kwargs["request_fingerprint"],
            "mission_id": kwargs["mission_id"],
            "task_ids": ids,
        }
        return {"mission_id": kwargs["mission_id"], "task_ids": ids, "replayed": False}

    async def brand_belongs_to_workspace(self, brand_id, workspace_id):
        self.brand_checks.append((brand_id, workspace_id))
        return brand_id == "brand-owned" and workspace_id == "workspace-a"



def _bind_stageable_health_capability(director, monkeypatch):
    from types import SimpleNamespace

    capability = SimpleNamespace(
        name="test_brand_health",
        sector=Sector.BRANDS,
        authority=Authority.SUGGEST,
        risk=Risk.LOW,
        parameter_schema={
            "type": "object",
            "properties": {"brand_id": {"type": "string"}},
            "required": ["brand_id"],
            "additionalProperties": False,
        },
        target_param="brand_id",
        proposal_capable=False,
        mission_staging_mode="read_only_review",
    )
    director.capabilities = {"test_brand_health": capability}
    director.capability_binding_report["test_brand_health"] = "bound"
    monkeypatch.setattr(director, "capability_catalog", lambda: {
        "test_brand_health": {
            "mission_staging_ready": True,
            "runtime_binding_confirmed": True,
            "binding_status": "bound",
        }
    })


def _stageable_health_plan():
    return {
        "plan_id": "plan-health-1",
        "objective": {"source_collaboration_run_id": "collab-run-123"},
        "source_context_fingerprint": "context-fingerprint-1",
        "source_context_generated_at": "2026-11-16T08:00:00+00:00",
        "steps": [{
            "step_id": "health",
            "capability": "test_brand_health",
            "sector": "brands",
            "objective": "Assess the selected workspace brand",
            "target": "Workspace-owned brand health",
            "rationale": "Collect current evidence",
            "depends_on": [],
            "acceptance_criteria": ["Every returned service has a reported status."],
        }],
    }


async def _grant_stage_approvals(
    director, *, workspace_id="workspace-a", plan_id="plan-health-1"
):
    for scope in ("strategic_plan_approval", "mission_admission"):
        await director.grant_admission_approval(
            scope=scope,
            workspace_id=workspace_id,
            subject_id=plan_id,
            requested_by="director",
            approved_by="operator-1",
            reason="bounded governance review",
        )


@pytest.mark.asyncio
async def test_strategic_mission_admission_stages_workspace_tasks_without_execution(monkeypatch):
    director = Director(supabase_client=None)
    _bind_stageable_health_capability(director, monkeypatch)
    director.store = _MissionAdmissionStore()
    async def load_plan(plan_id):
        return _stageable_health_plan()
    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    async def verified(plan, max_age_seconds=300):
        return {"verdict": "verified_for_governance_review"}
    monkeypatch.setattr(director, "verify_strategic_plan", verified)
    await _grant_stage_approvals(director)

    result = await director.stage_strategic_mission(
        plan_id="plan-health-1", workspace_id="workspace-a",
        idempotency_key="operator-request-001", step_parameters={"health": {"brand_id": "brand-owned"}}, actor="operator-1",
    )

    task = director.tasks[result["task_ids"][0]]
    assert result["status"] == "staged_for_approval"
    assert result["authority"] == "none"
    assert result["execution_permitted"] is False
    assert result["approval_required"] is True
    assert result["admission"]["strategic_plan_approval"]["allowed"] is True
    assert result["admission"]["mission_admission"]["allowed"] is True
    assert result["admission"]["mission_admission"]["execution_authority_granted"] is False
    assert task.workspace_id == "workspace-a"
    assert task.mission_id == result["mission_id"]
    assert task.status == Status.APPROVAL
    assert task.params == {"brand_id": "brand-owned"}
    assert "operator:operator-1" in task.sources
    assert "collaboration_run:collab-run-123" in task.sources
    assert result["source_collaboration_run_id"] == "collab-run-123"

    replay = await director.stage_strategic_mission(
        plan_id="plan-health-1", workspace_id="workspace-a",
        idempotency_key="operator-request-001", step_parameters={"health": {"brand_id": "brand-owned"}}, actor="operator-1",
    )
    assert replay["replayed"] is True
    assert replay["task_ids"] == result["task_ids"]


@pytest.mark.asyncio
async def test_strategic_mission_admission_rejects_unlisted_params_and_unowned_brand(monkeypatch):
    director = Director(supabase_client=None)
    _bind_stageable_health_capability(director, monkeypatch)
    director.store = _MissionAdmissionStore()
    plan = _stageable_health_plan()
    async def load_plan(plan_id):
        return plan
    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    async def verified(plan, max_age_seconds=300):
        return {"verdict": "verified_for_governance_review"}
    monkeypatch.setattr(director, "verify_strategic_plan", verified)
    await _grant_stage_approvals(director)

    with pytest.raises(ValueError, match="invalid_step_parameters"):
        await director.stage_strategic_mission(
            plan_id="plan-health-1", workspace_id="workspace-a",
            idempotency_key="operator-request-002", step_parameters={"health": {"brand_id": "brand-owned", "extra": 1}}, actor="operator-1",
        )
    with pytest.raises(ValueError, match="brand_not_found_in_workspace"):
        await director.stage_strategic_mission(
            plan_id="plan-health-1", workspace_id="workspace-a",
            idempotency_key="operator-request-003", step_parameters={"health": {"brand_id": "other-brand"}}, actor="operator-1",
        )

@pytest.mark.asyncio
async def test_strategic_mission_admission_requires_active_scoped_approvals(monkeypatch):
    director = Director(supabase_client=None)
    _bind_stageable_health_capability(director, monkeypatch)
    director.store = _MissionAdmissionStore()
    async def load_plan(plan_id):
        return _stageable_health_plan()
    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    async def verified(plan, max_age_seconds=300):
        return {"verdict": "verified_for_governance_review"}
    monkeypatch.setattr(director, "verify_strategic_plan", verified)

    def stage(idempotency_key):
        return director.stage_strategic_mission(
            plan_id="plan-health-1",
            workspace_id="workspace-a",
            idempotency_key=idempotency_key,
            step_parameters={"health": {"brand_id": "brand-owned"}},
            actor="operator-1",
        )

    with pytest.raises(AdmissionDenied, match="strategic_plan_approval_required:approval_missing"):
        await stage("operator-request-no-approval")

    await director.grant_admission_approval(
        scope="strategic_plan_approval",
        workspace_id="workspace-a",
        subject_id="plan-health-1",
        requested_by="director",
        approved_by="operator-1",
        reason="plan reviewed",
    )
    with pytest.raises(AdmissionDenied, match="mission_admission_approval_required:approval_missing"):
        await stage("operator-request-plan-approved")

    mission_approval = await director.grant_admission_approval(
        scope="mission_admission",
        workspace_id="workspace-a",
        subject_id="plan-health-1",
        requested_by="director",
        approved_by="operator-1",
        reason="bounded mission admitted",
    )
    result = await stage("operator-request-admitted")
    assert result["status"] == "staged_for_approval"

    await director.revoke_admission_approval(
        approval_id=mission_approval["approval_id"],
        workspace_id="workspace-a",
        revoked_by="operator-2",
        reason="scope changed",
    )
    with pytest.raises(AdmissionDenied, match="mission_admission_approval_required:approval_revoked"):
        await stage("operator-request-after-revocation")

    events = await director.admission_audit_events(workspace_id="workspace-a")
    assert any(
        event["event"] == "admission.checked"
        and event["scope"] == "mission_admission"
        and event["allowed"] is False
        and event["reason"] == "approval_revoked"
        for event in events
    )


@pytest.mark.asyncio
async def test_strategic_mission_admission_is_workspace_scoped(monkeypatch):
    director = Director(supabase_client=None)
    _bind_stageable_health_capability(director, monkeypatch)
    director.store = _MissionAdmissionStore()
    async def load_plan(plan_id):
        return _stageable_health_plan()
    monkeypatch.setattr(director, "load_strategic_plan", load_plan)
    async def verified(plan, max_age_seconds=300):
        return {"verdict": "verified_for_governance_review"}
    monkeypatch.setattr(director, "verify_strategic_plan", verified)
    await _grant_stage_approvals(director, workspace_id="workspace-a")

    with pytest.raises(AdmissionDenied, match="strategic_plan_approval_required:approval_missing"):
        await director.stage_strategic_mission(
            plan_id="plan-health-1",
            workspace_id="workspace-b",
            idempotency_key="operator-request-other-workspace",
            step_parameters={"health": {"brand_id": "brand-owned"}},
            actor="operator-1",
        )


def test_global_diagnostic_capabilities_cannot_be_staged_as_workspace_missions():
    director = Director(supabase_client=None)
    def bound_handler(params):
        return {"ok": True}
    for name in ("run_health_scan", "run_guardian_scan", "self_diagnostic"):
        director.bind_capability(name, bound_handler)
        director.capability_binding_report[name] = "bound"
    catalog = director.capability_catalog()
    for name in ("run_health_scan", "run_guardian_scan", "self_diagnostic"):
        assert catalog[name]["runtime_binding_confirmed"] is True
        assert catalog[name]["workspace_target_bound"] is False
        assert catalog[name]["mission_staging_ready"] is False



@pytest.mark.asyncio
async def test_strategic_mission_admission_can_use_v2_runtime_atomically(monkeypatch):
    from services.director.orchestration import store as runtime_store_module

    director = Director(supabase_client=None)
    _bind_stageable_health_capability(director, monkeypatch)

    class LegacyStoreMustNotBeUsed(_MissionAdmissionStore):
        async def stage_mission_admission(self, **kwargs):
            raise AssertionError("v2 admission must not call the legacy RPC")

    class FakeMissionRuntimeStore:
        def __init__(self, director_store):
            self.director_store = director_store
            self.admission = None

        async def admit_workspace_mission(self, **kwargs):
            self.admission = kwargs
            return {
                "mission_id": kwargs["mission_id"],
                "task_ids": [row["id"] for row in kwargs["tasks"]],
                "replayed": False,
                "mission_version": 1,
                "mission_status": "admitted",
            }

    runtime_instances = []

    def runtime_factory(director_store):
        instance = FakeMissionRuntimeStore(director_store)
        runtime_instances.append(instance)
        return instance

    monkeypatch.setattr(runtime_store_module, "MissionRuntimeStore", runtime_factory)
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_V2", "true")
    director.store = LegacyStoreMustNotBeUsed()
    async def load_plan(plan_id):
        return _stageable_health_plan()
    monkeypatch.setattr(director, "load_strategic_plan", load_plan)

    async def verified(plan, max_age_seconds=300):
        return {"verdict": "verified_for_governance_review"}

    monkeypatch.setattr(director, "verify_strategic_plan", verified)
    await _grant_stage_approvals(director)

    result = await director.stage_strategic_mission(
        plan_id="plan-health-1",
        workspace_id="workspace-a",
        idempotency_key="operator-request-v2",
        step_parameters={"health": {"brand_id": "brand-owned"}},
        actor="operator-1",
    )

    assert result["durable_runtime"] == "v2"
    assert result["approval_required"] is True
    assert result["execution_permitted"] is False
    assert runtime_instances[0].admission["workspace_id"] == "workspace-a"
    assert runtime_instances[0].admission["tasks"][0]["payload"]["scope_type"] == "workspace"
    assert "collaboration_run:collab-run-123" in runtime_instances[0].admission["tasks"][0]["payload"]["sources"]
    assert result["source_collaboration_run_id"] == "collab-run-123"


def _workspace_task(task_id, workspace_id="ws-a", mission_id="mission-a"):
    task = _task(task_id)
    task.workspace_id = workspace_id
    task.mission_id = mission_id
    return task


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_mission_graph_reads_persisted_workspace_tasks_after_restart():
    seed = Director(supabase_client=None)
    prerequisite = _workspace_task("ws-a")
    dependent = _workspace_task("ws-b")
    dependent.depends_on = ["ws-a"]
    await seed.store.save_task(prerequisite)
    await seed.store.save_task(dependent)

    restarted = Director(supabase_client=None)
    restarted.store = seed.store

    graph = await restarted.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a"
    )

    assert graph["storage_scope"] == "canonical_workspace_tasks"
    assert graph["workspace_id"] == "ws-a"
    assert graph["mission_id"] == "mission-a"
    assert graph["task_count"] == 2
    assert {node["task_id"] for node in graph["nodes"]} == {"ws-a", "ws-b"}
    assert graph["edges"] == [
        {"prerequisite": "ws-a", "dependent": "ws-b", "resolved": True}
    ]
    # The legacy in-memory scheduling map must stay empty: projecting persisted
    # workspace state must not make those tasks dispatchable by the legacy loop.
    assert restarted.tasks == {}


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_mission_graph_is_scoped_to_workspace_and_mission():
    director = Director(supabase_client=None)
    await director.store.save_task(_workspace_task("own-task", "ws-a", "mission-a"))
    await director.store.save_task(_workspace_task("other-workspace", "ws-b", "mission-a"))
    await director.store.save_task(_workspace_task("other-mission", "ws-a", "mission-b"))
    await director.store.save_task(_task("platform-task"))

    graph = await director.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a"
    )
    assert [node["task_id"] for node in graph["nodes"]] == ["own-task"]

    workspace_graph = await director.canonical_mission_graph(workspace_id="ws-a")
    assert {node["task_id"] for node in workspace_graph["nodes"]} == {
        "own-task",
        "other-mission",
    }


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_mission_graph_uses_row_ownership_when_payload_predates_scope_fields():
    class RowScopedStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            assert workspace_id == "ws-a"
            return [
                {
                    "id": "legacy-task",
                    "scope_type": "workspace",
                    "workspace_id": "ws-a",
                    "status": Status.COMPLETED.value,
                    # Legacy payload: no scope_type/workspace_id in the JSON body.
                    "payload": {
                        "id": "legacy-task",
                        "capability": "self_diagnostic",
                        "status": Status.COMPLETED.value,
                        "mission_id": "mission-a",
                    },
                }
            ]

    director = Director(supabase_client=None)
    director.store = RowScopedStore()

    graph = await director.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a"
    )

    assert graph["task_count"] == 1
    assert [node["task_id"] for node in graph["nodes"]] == ["legacy-task"]


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_mission_graph_rejects_payload_that_contradicts_row_ownership():
    class ContradictoryStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            assert workspace_id == "ws-a"
            return [
                {
                    "id": "foreign-task",
                    "scope_type": "workspace",
                    "workspace_id": "ws-a",
                    "status": Status.COMPLETED.value,
                    "payload": {
                        "id": "foreign-task",
                        "scope_type": "workspace",
                        "workspace_id": "ws-b",
                        "capability": "self_diagnostic",
                        "status": Status.COMPLETED.value,
                        "mission_id": "mission-a",
                    },
                }
            ]

    director = Director(supabase_client=None)
    director.store = ContradictoryStore()

    graph = await director.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a"
    )

    assert graph["task_count"] == 0
    assert graph["nodes"] == []


@pytest.mark.asyncio
async def test_canonical_mission_graph_rejects_row_payload_task_id_mismatch():
    class MismatchedIdentityStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            return [{
                "id": "canonical-task-id",
                "scope_type": "workspace",
                "workspace_id": "ws-a",
                "payload": {
                    "id": "different-payload-id",
                    "scope_type": "workspace",
                    "workspace_id": "ws-a",
                    "mission_id": "mission-a",
                    "capability": "self_diagnostic",
                },
            }]

    director = Director(supabase_client=None)
    director.store = MismatchedIdentityStore()
    graph = await director.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a",
    )
    assert graph["task_count"] == 0
    assert graph["nodes"] == []
    assert graph["edges"] == []


@pytest.mark.asyncio
async def test_canonical_mission_graph_fails_closed_when_store_is_unavailable():
    class UnavailableStore:
        async def list_workspace_tasks(self, *, workspace_id, limit=2000):
            raise ConnectionError("supabase unavailable")

    director = Director(supabase_client=None)
    director.store = UnavailableStore()

    with pytest.raises(RuntimeError, match="mission_graph_unavailable"):
        await director.canonical_mission_graph(workspace_id="ws-a")


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_mission_graph_requires_workspace_identity():
    director = Director(supabase_client=None)
    with pytest.raises(ValueError, match="workspace_id"):
        await director.canonical_mission_graph(workspace_id="  ")



@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_canonical_workspace_graph_marks_limit_truncation_explicitly():
    director = Director(supabase_client=None)

    class Store:
        async def list_workspace_tasks(self, *, workspace_id, limit):
            assert workspace_id == "ws-a"
            assert limit == 2001
            return [
                {
                    "id": f"task-{index:04d}",
                    "scope_type": "workspace",
                    "workspace_id": "ws-a",
                    "payload": {
                        "id": f"task-{index:04d}",
                        "scope_type": "workspace",
                        "workspace_id": "ws-a",
                        "mission_id": "mission-a",
                        "depends_on": [],
                    },
                }
                for index in range(2001)
            ]

    director.store = Store()
    graph = await director.canonical_mission_graph(
        workspace_id="ws-a", mission_id="mission-a"
    )

    assert graph["task_count"] == 2000
    assert len(graph["nodes"]) == 2000
    assert graph["truncated"] is True
    assert graph["complete"] is False
    assert graph["has_more"] is True


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_workspace_task_store_uses_keyset_pages_with_unique_order():
    from types import SimpleNamespace

    from services.director.stores import AsyncSupabaseStore

    timestamp = "2026-12-03T12:00:00+00:00"
    captured = []

    class Query:
        def __init__(self):
            self.filters = []
            self.orders = []
            self.page_limit = None
            self.cursor_filter = None

        def select(self, value):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def order(self, key, desc=False):
            self.orders.append((key, desc))
            return self

        def limit(self, value):
            self.page_limit = value
            return self

        def or_(self, value):
            self.cursor_filter = value
            return self

        def execute(self):
            captured.append({
                "filters": list(self.filters),
                "orders": list(self.orders),
                "limit": self.page_limit,
                "cursor": self.cursor_filter,
            })
            if len(captured) == 1:
                data = [
                    {"id": f"task-{index:04d}", "created_at": timestamp}
                    for index in range(500, 0, -1)
                ]
            else:
                data = [{"id": "task-0000", "created_at": timestamp}]
            return SimpleNamespace(data=data)

    class Client:
        def table(self, name):
            assert name == "director_tasks"
            return Query()

    store = AsyncSupabaseStore(Client())
    rows = await store.list_workspace_tasks(workspace_id="ws-a", limit=501)

    assert len(rows) == 501
    assert len(captured) == 2
    assert captured[0]["orders"] == [("created_at", True), ("id", True)]
    assert captured[1]["orders"] == [("created_at", True), ("id", True)]
    assert "id.lt.task-0001" in captured[1]["cursor"]
    assert captured[1]["limit"] == 1


@pytest.mark.asyncio
async def test_in_memory_workspace_task_store_supports_graph_lookahead_limit():
    from services.director.stores import InMemoryStore

    store = InMemoryStore()
    store.tasks = {
        f"task-{index:04d}": {
            "id": f"task-{index:04d}",
            "scope_type": "workspace",
            "workspace_id": "ws-a",
            "status": "planned",
        }
        for index in range(2001)
    }
    store.tasks["other-workspace-task"] = {
        "id": "other-workspace-task",
        "scope_type": "workspace",
        "workspace_id": "ws-b",
        "status": "planned",
    }

    rows = await store.list_workspace_tasks(workspace_id="ws-a", limit=2001)
    capped = await store.list_workspace_tasks(workspace_id="ws-a", limit=5000)

    assert len(rows) == 2001
    assert len(capped) == 2001
    assert all(row["workspace_id"] == "ws-a" for row in rows)


@pytest.mark.asyncio
async def test_workspace_task_store_fails_closed_when_a_page_is_unavailable():
    from types import SimpleNamespace

    from services.director.stores import AsyncSupabaseStore

    class Query:
        def select(self, value): return self
        def eq(self, key, value): return self
        def order(self, key, desc=False): return self
        def limit(self, value): return self
        def execute(self): return None

    class Client:
        def table(self, name): return Query()

    store = AsyncSupabaseStore(Client())
    with pytest.raises(RuntimeError, match="workspace_task_read_unavailable"):
        await store.list_workspace_tasks(workspace_id="ws-a", limit=501)
