from types import SimpleNamespace

import pytest

from services.director.orchestration.store import MissionRuntimeStore


class FakeQuery:
    def __init__(self, data):
        self.data = list(data)
        self.filters = []
        self.fields = None
        self.range_value = None
        self.limit_value = None

    def select(self, fields):
        self.fields = fields
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def order(self, field, desc=False):
        return self

    def range(self, start, end):
        self.range_value = (start, end)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    async def execute(self):
        rows = list(self.data)
        for field, value in self.filters:
            rows = [row for row in rows if row.get(field) == value]
        if self.range_value is not None:
            start, end = self.range_value
            rows = rows[start:end + 1]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.queries = []

    def table(self, name):
        query = FakeQuery(self.tables.get(name, []))
        self.queries.append((name, query))
        return query


class FakeDirectorStore:
    def __init__(self, tables):
        self.supabase = FakeSupabase(tables)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_recent_worker_waves_are_workspace_scoped_and_bounded():
    rows = [
        {"wave_id": "a", "workspace_id": "ws-a", "mission_id": "m-a", "status": "completed"},
        {"wave_id": "b", "workspace_id": "ws-b", "mission_id": "m-a", "status": "completed"},
        {"wave_id": "c", "workspace_id": "ws-a", "mission_id": "m-b", "status": "running"},
    ]
    store = MissionRuntimeStore(FakeDirectorStore({"director_worker_waves": rows}))
    result = await store.list_recent_worker_waves(workspace_id="ws-a", limit=10)
    assert [row["wave_id"] for row in result["waves"]] == ["a", "c"]
    assert result["has_more"] is False
    assert result["limit"] == 10


@pytest.mark.asyncio
async def test_recent_worker_waves_report_more_without_overshooting_limit():
    rows = [
        {"wave_id": str(index), "workspace_id": "ws-a", "mission_id": "m-a", "status": "completed"}
        for index in range(4)
    ]
    director_store = FakeDirectorStore({"director_worker_waves": rows})
    store = MissionRuntimeStore(director_store)
    result = await store.list_recent_worker_waves(workspace_id="ws-a", limit=2)
    assert len(result["waves"]) == 2
    assert result["has_more"] is True
    # One extra row is requested to detect truncation (inclusive range end).
    wave_query = director_store.supabase.queries[-1][1]
    assert wave_query.range_value == (0, 2)


@pytest.mark.asyncio
async def test_recent_worker_waves_select_excludes_private_fields():
    director_store = FakeDirectorStore({"director_worker_waves": []})
    store = MissionRuntimeStore(director_store)
    await store.list_recent_worker_waves(workspace_id="ws-a", limit=5)
    selected = director_store.supabase.queries[-1][1].fields
    for forbidden in ("request_fingerprint", "idempotency_key", "result_summary", "correlation_id"):
        assert forbidden not in selected


@pytest.mark.asyncio
async def test_recent_worker_waves_require_workspace_and_valid_limit():
    store = MissionRuntimeStore(FakeDirectorStore({"director_worker_waves": []}))
    with pytest.raises(ValueError):
        await store.list_recent_worker_waves(workspace_id="", limit=5)
    with pytest.raises(ValueError):
        await store.list_recent_worker_waves(workspace_id="ws-a", limit=0)
    with pytest.raises(ValueError):
        await store.list_recent_worker_waves(workspace_id="ws-a", limit=101)
