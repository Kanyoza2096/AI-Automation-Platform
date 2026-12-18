"""Workspace-scoped task hydration must fail closed at the storage boundary."""
from __future__ import annotations

import ast
import copy
from pathlib import Path
import unittest
from types import SimpleNamespace

from services.director.core import Director
from services.director.stores import AsyncSupabaseStore

ROOT = Path(__file__).resolve().parents[2]
CORE = ast.parse((ROOT / "services/director/core.py").read_text(encoding="utf-8"))
STORES = ast.parse((ROOT / "services/director/stores.py").read_text(encoding="utf-8"))
API = ast.parse((ROOT / "services/director/api.py").read_text(encoding="utf-8"))


def function(tree, name):
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def string_constants(node):
    return {
        item.value for item in ast.walk(node)
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    }


class WorkspaceScopedHydrationContractTests(unittest.TestCase):
    def test_production_reader_filters_by_task_scope_and_workspace_in_database(self):
        reader = function(STORES, "get_workspace_task")
        filters = {
            node.args[0].value: node.args[1]
            for node in ast.walk(reader)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "eq"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
        }
        self.assertEqual(set(filters), {"id", "scope_type", "workspace_id"})
        self.assertEqual(filters["scope_type"].value, "workspace")

    def test_hydration_reads_only_through_the_scoped_reader(self):
        hydrate = function(CORE, "hydrate_task")
        self.assertIn("get_workspace_task", string_constants(hydrate))
        self.assertNotIn("get_task", string_constants(hydrate))
        self.assertNotIn(
            "get_task",
            {node.attr for node in ast.walk(hydrate) if isinstance(node, ast.Attribute)},
        )

    def test_hydration_validates_row_and_payload_scope_before_trusting_a_record(self):
        hydrate = function(CORE, "hydrate_task")
        checked_keys = {
            node.args[0].value
            for node in ast.walk(hydrate)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        }
        self.assertLessEqual(
            {"id", "scope_type", "workspace_id", "mission_id", "capability"}, checked_keys
        )

    def test_hydration_fails_closed_on_unavailable_reader_or_malformed_record(self):
        hydrate = function(CORE, "hydrate_task")
        raised = {
            node.exc.args[0].value
            for node in ast.walk(hydrate)
            if isinstance(node, ast.Raise)
            and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
            and node.exc.func.id == "RuntimeError"
            and node.exc.args
            and isinstance(node.exc.args[0], ast.Constant)
        }
        self.assertIn("workspace_task_read_unavailable", raised)
        self.assertIn("workspace_task_record_invalid", raised)

    def test_workspace_storage_failure_maps_to_service_unavailable(self):
        helper = function(API, "_load_visible_task")
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "HTTPException"
            and any(isinstance(arg, ast.Constant) and arg.value == 503 for arg in node.args)
            for node in ast.walk(helper)
        ))


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self.selected = None
        self.limit_value = None

    def select(self, columns):
        self.selected = columns
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class _FakeSupabase:
    def __init__(self, rows):
        self.query = _FakeQuery(rows)
        self.table_name = None

    def table(self, name):
        self.table_name = name
        return self.query


class WorkspaceScopedStorageReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_reader_applies_exact_workspace_scope_filters(self):
        row = {
            "id": "task-a",
            "scope_type": "workspace",
            "workspace_id": "workspace-a",
            "payload": {"id": "task-a", "scope_type": "workspace", "workspace_id": "workspace-a"},
        }
        client = _FakeSupabase([row])
        store = AsyncSupabaseStore(client)

        result = await store.get_workspace_task(task_id="task-a", workspace_id="workspace-a")

        self.assertEqual(result, row)
        self.assertEqual(client.table_name, "director_tasks")
        self.assertEqual(client.query.selected, "*")
        self.assertEqual(
            client.query.filters,
            [
                ("id", "task-a"),
                ("scope_type", "workspace"),
                ("workspace_id", "workspace-a"),
            ],
        )
        self.assertEqual(client.query.limit_value, 1)

    async def test_reader_returns_not_found_for_other_workspace_without_global_fallback(self):
        client = _FakeSupabase([])
        store = AsyncSupabaseStore(client)

        result = await store.get_workspace_task(task_id="task-a", workspace_id="workspace-b")

        self.assertIsNone(result)
        self.assertEqual(client.table_name, "director_tasks")
        self.assertEqual(
            client.query.filters,
            [
                ("id", "task-a"),
                ("scope_type", "workspace"),
                ("workspace_id", "workspace-b"),
            ],
        )

    async def test_reader_rejects_missing_scope_before_database_access(self):
        client = _FakeSupabase([])
        store = AsyncSupabaseStore(client)

        with self.assertRaisesRegex(ValueError, "task_id and workspace_id are required"):
            await store.get_workspace_task(task_id=" ", workspace_id="workspace-a")

        self.assertIsNone(client.table_name)


class _HydrationStore:
    def __init__(self, record=None, *, raises=None):
        self.record = record
        self.raises = raises
        self.calls = []

    async def get_workspace_task(self, *, task_id, workspace_id):
        self.calls.append((task_id, workspace_id))
        if self.raises is not None:
            raise self.raises
        return copy.deepcopy(self.record)


class _LegacyStoreWithoutScopedReader:
    """Simulates a store that predates the workspace-scoped task reader."""

    async def list_tasks(self):
        return []


def _payload(**overrides):
    payload = {
        "id": "task-a",
        "sector": "self_improvement",
        "description": "Scoped mission task",
        "capability": "research.analyze",
        "authority": "suggest",
        "risk": "medium",
        "params": {},
        "status": "planned",
        "created_at": "2026-01-01T00:00:00+00:00",
        "workspace_id": "workspace-a",
        "mission_id": "mission-a",
        "scope_type": "workspace",
    }
    payload.update(overrides)
    return payload


def _record(payload=None, **row_overrides):
    row = {
        "id": "task-a",
        "scope_type": "workspace",
        "workspace_id": "workspace-a",
        "payload": _payload() if payload is None else payload,
    }
    row.update(row_overrides)
    return row


class WorkspaceScopedHydrationFailClosedTests(unittest.IsolatedAsyncioTestCase):
    async def _hydrate(self, store):
        director = Director(supabase_client=None)
        director.store = store
        return await director.hydrate_task(
            "task-a", workspace_id="workspace-a", mission_id="mission-a"
        )

    async def test_hydrates_only_the_exact_scoped_record(self):
        store = _HydrationStore(_record())
        task = await self._hydrate(store)

        self.assertIsNotNone(task)
        self.assertEqual(task.id, "task-a")
        self.assertEqual(task.workspace_id, "workspace-a")
        self.assertEqual(task.mission_id, "mission-a")
        self.assertEqual(store.calls, [("task-a", "workspace-a")])

    async def test_payload_workspace_mismatch_is_rejected(self):
        store = _HydrationStore(_record(payload=_payload(workspace_id="workspace-b")))
        self.assertIsNone(await self._hydrate(store))

    async def test_payload_scope_mismatch_is_rejected(self):
        store = _HydrationStore(_record(payload=_payload(scope_type="platform")))
        self.assertIsNone(await self._hydrate(store))

    async def test_payload_task_identity_mismatch_is_rejected(self):
        store = _HydrationStore(_record(payload=_payload(id="task-b")))
        self.assertIsNone(await self._hydrate(store))

    async def test_payload_mission_mismatch_is_rejected(self):
        store = _HydrationStore(_record(payload=_payload(mission_id="mission-b")))
        self.assertIsNone(await self._hydrate(store))

    async def test_row_workspace_mismatch_is_rejected(self):
        store = _HydrationStore(_record(workspace_id="workspace-b"))
        self.assertIsNone(await self._hydrate(store))

    async def test_row_scope_mismatch_is_rejected(self):
        store = _HydrationStore(_record(scope_type="platform"))
        self.assertIsNone(await self._hydrate(store))

    async def test_missing_payload_capability_is_rejected(self):
        store = _HydrationStore(_record(payload=_payload(capability="")))
        self.assertIsNone(await self._hydrate(store))

    async def test_reader_failure_is_not_reported_as_a_missing_task(self):
        store = _HydrationStore(raises=RuntimeError("database_unavailable"))
        with self.assertRaisesRegex(RuntimeError, "workspace_task_read_unavailable"):
            await self._hydrate(store)

    async def test_absent_scoped_reader_fails_closed(self):
        store = _LegacyStoreWithoutScopedReader()
        with self.assertRaisesRegex(RuntimeError, "workspace_task_read_unavailable"):
            await self._hydrate(store)


if __name__ == "__main__":
    unittest.main()
