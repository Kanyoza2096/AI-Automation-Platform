"""Workspace-scoped task hydration must fail closed at the storage boundary."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest
from types import SimpleNamespace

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

    def test_hydration_uses_only_scoped_reader_and_checks_both_row_and_payload(self):
        hydrate = function(CORE, "hydrate_task")
        calls = [
            node for node in ast.walk(hydrate)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertIn("get_workspace_task", {
            node.attr for node in ast.walk(hydrate)
            if isinstance(node, ast.Attribute)
        })
        self.assertNotIn("get_task", {node.attr for node in ast.walk(hydrate) if isinstance(node, ast.Attribute)})
        comparisons = {
            node.left.attr for node in ast.walk(hydrate)
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute)
        }
        self.assertIn("scope_type", comparisons)
        self.assertIn("workspace_id", comparisons)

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


if __name__ == "__main__":
    unittest.main()
