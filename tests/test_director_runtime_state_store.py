import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from services.director.stores import AsyncSupabaseStore


class FakeQuery:
    def __init__(self, client):
        self.client = client
        self.operation = None
        self.filters = {}

    def upsert(self, row):
        self.operation = "upsert"
        self.row = row
        return self

    def select(self, *_columns):
        self.operation = "select"
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, _limit):
        return self

    def execute(self):
        if self.operation == "upsert":
            self.client.rows[self.row["key"]] = dict(self.row)
            return SimpleNamespace(data=[dict(self.row)])
        row = self.client.rows.get(self.filters.get("key"))
        if row is None:
            return SimpleNamespace(data=[])
        return SimpleNamespace(data=[{
            "value": row["value"],
            "updated_by": row.get("updated_by", ""),
        }])


class FakeSupabase:
    def __init__(self):
        self.rows = {}

    def table(self, _name):
        return FakeQuery(self)


def test_runtime_state_roundtrip_preserves_json_object():
    client = FakeSupabase()
    store = AsyncSupabaseStore(client)
    state = {"mode": "adaptive", "reason": "operator approved"}

    saved = asyncio.run(store.save_runtime_state(
        "cognition_mode", state, updated_by="operator-1",
    ))

    assert saved is True
    assert client.rows["cognition_mode"]["value"] == state
    assert client.rows["cognition_mode"]["updated_by"] == "operator-1"
    loaded = asyncio.run(store.get_runtime_state("cognition_mode"))
    assert loaded["mode"] == state["mode"]
    assert loaded["reason"] == state["reason"]
    assert loaded["updated_by"] == "operator-1"


def test_runtime_state_reader_accepts_legacy_json_string():
    client = FakeSupabase()
    client.rows["cognition_mode"] = {
        "key": "cognition_mode",
        "value": json.dumps({"mode": "enforce"}),
    }
    store = AsyncSupabaseStore(client)

    assert asyncio.run(store.get_runtime_state("cognition_mode")) == {"mode": "enforce"}


def test_runtime_state_write_rejects_invalid_input():
    store = AsyncSupabaseStore(FakeSupabase())

    assert asyncio.run(store.save_runtime_state("", {"mode": "adaptive"})) is False
    assert asyncio.run(store.save_runtime_state("cognition_mode", "adaptive")) is False


def test_runtime_state_migration_is_service_role_only():
    migration = Path("migrations/200_director_runtime_state.sql").read_text()

    assert "director_runtime_state" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "REVOKE ALL ON TABLE public.director_runtime_state" in migration
    assert "GRANT ALL ON TABLE public.director_runtime_state TO service_role" in migration
