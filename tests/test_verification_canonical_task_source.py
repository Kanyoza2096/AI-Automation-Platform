import pytest

from services.verification.canonical_task_source import (
    CanonicalTaskSourceError,
    DirectorCanonicalTaskSource,
    MISSION_QUERY,
    PostgresMissionTaskReader,
    TASK_QUERY,
)


class FakeReader:
    def __init__(self, *, task=None, mission=None):
        self.task = task
        self.mission = mission

    async def read_task(self, *, workspace_id, mission_id, task_id):
        return self.task

    async def read_mission(self, *, workspace_id, mission_id):
        return self.mission


def task_row(
    *,
    workspace="ws-1",
    mission="m-1",
    task="t-1",
    status="completed",
    description="Publish the approved brief.",
):
    return {
        "id": task,
        "workspace_id": workspace,
        "scope_type": "workspace",
        "status": status,
        "payload": {
            "id": task,
            "mission_id": mission,
            "workspace_id": workspace,
            "scope_type": "workspace",
            "status": status,
            "description": description,
        },
    }


def mission_row(
    *,
    workspace="ws-1",
    mission="m-1",
    task="t-1",
    producer="engine-a",
    task_status="completed",
):
    return {
        "mission_id": mission,
        "scope_type": "workspace",
        "workspace_id": workspace,
        "status": "running",
        "task_ids": [task],
        "state_snapshot": {
            "task_status": {task: task_status},
            "task_results": {task: {"engine_id": producer, "status": "completed"}},
        },
    }


async def load(task_row_value, mission_row_value, **overrides):
    source = DirectorCanonicalTaskSource(
        FakeReader(task=task_row_value, mission=mission_row_value)
    )
    scope = {
        "workspace_id": "ws-1",
        "mission_id": "m-1",
        "task_id": "t-1",
        **overrides,
    }
    return await source.load_task(**scope)


async def test_canonical_task_uses_director_committed_task_and_producer():
    result = await load(task_row(), mission_row())

    assert result.workspace_id == "ws-1"
    assert result.mission_id == "m-1"
    assert result.task_id == "t-1"
    assert result.producer_id == "engine-a"
    assert result.objective == "Publish the approved brief."


async def test_canonical_task_accepts_json_encoded_snapshot_and_task_ids():
    mission = mission_row()
    import json

    mission["state_snapshot"] = json.dumps(mission["state_snapshot"])
    mission["task_ids"] = json.dumps(mission["task_ids"])

    result = await load(task_row(), mission)

    assert result.producer_id == "engine-a"


async def test_canonical_task_missing_rows_fails_closed():
    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_not_found"):
        await load(None, mission_row())
    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_not_found"):
        await load(task_row(), None)


async def test_canonical_task_requires_completed_status():
    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_not_completed"):
        await load(task_row(status="running"), mission_row(task_status="running"))


async def test_canonical_task_rejects_already_verified_task_for_reverification():
    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_not_completed"):
        await load(task_row(status="verified"), mission_row(task_status="verified"))


async def test_canonical_task_rejects_payload_id_mismatch():
    row = task_row()
    row["payload"]["id"] = "t-other"

    with pytest.raises(
        CanonicalTaskSourceError, match="canonical_task_payload_scope_mismatch"
    ):
        await load(row, mission_row())


async def test_canonical_task_rejects_payload_scope_mismatch():
    row = task_row()
    row["payload"]["workspace_id"] = "ws-other"

    with pytest.raises(
        CanonicalTaskSourceError, match="canonical_task_payload_scope_mismatch"
    ):
        await load(row, mission_row())


async def test_canonical_task_rejects_mission_scope_mismatch():
    with pytest.raises(CanonicalTaskSourceError, match="canonical_mission_scope_mismatch"):
        await load(task_row(), mission_row(workspace="ws-other"))


async def test_canonical_task_rejects_task_outside_mission():
    mission = mission_row()
    mission["task_ids"] = ["t-other"]

    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_not_in_mission"):
        await load(task_row(), mission)


async def test_canonical_task_rejects_missing_producer():
    mission = mission_row()
    mission["state_snapshot"]["task_results"] = {}

    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_producer_required"):
        await load(task_row(), mission)


async def test_canonical_task_rejects_missing_objective():
    with pytest.raises(
        CanonicalTaskSourceError, match="canonical_task_objective_required"
    ):
        await load(task_row(description=" "), mission_row())


async def test_canonical_task_rejects_oversized_objective():
    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_objective_too_long"):
        await load(task_row(description="x" * 2001), mission_row())


async def test_canonical_task_rejects_missing_scope():
    source = DirectorCanonicalTaskSource(FakeReader(task=task_row(), mission=mission_row()))

    with pytest.raises(CanonicalTaskSourceError, match="canonical_task_scope_required"):
        await source.load_task(workspace_id=" ", mission_id="m-1", task_id="t-1")


async def test_canonical_task_source_wraps_reader_failure():
    class BrokenReader:
        async def read_task(self, **kwargs):
            raise RuntimeError("database down")

        async def read_mission(self, **kwargs):
            raise RuntimeError("database down")

    source = DirectorCanonicalTaskSource(BrokenReader())

    with pytest.raises(
        CanonicalTaskSourceError, match="canonical_task_source_unavailable"
    ):
        await source.load_task(workspace_id="ws-1", mission_id="m-1", task_id="t-1")


def test_postgres_task_reader_requires_dedicated_dsn(monkeypatch):
    monkeypatch.delenv("KDO_VERIFICATION_DATABASE_URL", raising=False)

    with pytest.raises(CanonicalTaskSourceError, match="KDO_VERIFICATION_DATABASE_URL"):
        PostgresMissionTaskReader()


class FakeCursor:
    def __init__(self, *, role_state=(False, True, False, True, True), binding=("ws-1", True), row=None):
        self.calls = []
        self.role_state = role_state
        self.binding = binding
        self.row = row

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        if len(self.calls) == 2:
            return self.role_state
        if len(self.calls) == 3:
            return self.binding
        return self.row

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True


async def test_postgres_task_reader_runs_read_only_and_workspace_bound():
    cursor = FakeCursor(row=("t-1", "ws-1", "workspace", "completed", {}))
    connection = FakeConnection(cursor)
    reader = PostgresMissionTaskReader(connection_factory=lambda: connection)

    await reader.read_task(workspace_id="ws-1", mission_id="m-1", task_id="t-1")

    queries = [query for query, _ in cursor.calls]
    assert queries[0] == "SET TRANSACTION READ ONLY"
    assert "pg_roles" in queries[1]
    assert "kdo_verification_workspace_bindings" in queries[2]
    assert cursor.calls[3] == (
        "SELECT set_config('app.workspace_id', %s, true)",
        ("ws-1",),
    )
    assert queries[4] == TASK_QUERY
    assert cursor.calls[4][1] == ("t-1", "ws-1")
    assert connection.closed is True


async def test_postgres_task_reader_returns_none_without_row():
    cursor = FakeCursor(row=None)
    reader = PostgresMissionTaskReader(connection_factory=lambda: FakeConnection(cursor))

    assert await reader.read_mission(workspace_id="ws-1", mission_id="m-1") is None
    assert cursor.calls[-1][0] == MISSION_QUERY


async def test_postgres_task_reader_rejects_login_bound_to_other_workspace():
    cursor = FakeCursor(binding=("ws-other", True))
    reader = PostgresMissionTaskReader(
        connection_factory=lambda: FakeConnection(cursor)
    )

    with pytest.raises(CanonicalTaskSourceError, match="not bound"):
        await reader.read_task(workspace_id="ws-1", mission_id="m-1", task_id="t-1")

    assert all("set_config" not in query for query, _ in cursor.calls)
