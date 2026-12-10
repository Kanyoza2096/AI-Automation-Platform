"""Workspace-scoped task hydration must fail closed at the storage boundary."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest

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


if __name__ == "__main__":
    unittest.main()
