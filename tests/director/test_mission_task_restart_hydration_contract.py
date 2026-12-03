"""Restart-hydration contracts for workspace-scoped Director mission routes."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


API_PATH = Path(__file__).resolve().parents[2] / "services" / "director" / "api.py"


class MissionTaskRestartHydrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(API_PATH.read_text(encoding="utf-8"))

    def function(self, name):
        return next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        )

    @staticmethod
    def has_process_local_task_lookup(route):
        return any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "director"
            and node.attr == "tasks"
            for node in ast.walk(route)
        )

    @staticmethod
    def helper_calls(route):
        return [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_get_workspace_mission_task"
        ]

    def test_canonical_task_helper_uses_exact_workspace_and_mission_scope(self):
        helper = self.function("_get_workspace_mission_task")
        reads = [
            node for node in ast.walk(helper)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_workspace_task"
        ]
        self.assertEqual(len(reads), 1)
        kwargs = {item.arg: item.value for item in reads[0].keywords}
        self.assertEqual(set(kwargs), {"task_id", "workspace_id", "mission_id"})
        self.assertEqual(kwargs["task_id"].id, "task_id")
        self.assertEqual(kwargs["workspace_id"].id, "workspace_id")
        self.assertEqual(kwargs["mission_id"].id, "mission_id")

    def test_task_assignment_delegates_to_durable_runtime_after_restart(self):
        route = self.function("assign_mission_task")
        self.assertFalse(self.has_process_local_task_lookup(route))
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assign_task"
            for node in ast.walk(route)
        ))

    def test_swarm_spawn_validates_tasks_from_canonical_workspace_store(self):
        route = self.function("spawn_mission_swarm")
        self.assertFalse(self.has_process_local_task_lookup(route))
        self.assertEqual(len(self.helper_calls(route)), 1)
        self.assertIn("HTTPException", {
            node.id for node in ast.walk(route) if isinstance(node, ast.Name)
        })

    def test_swarm_assessment_uses_persisted_task_metadata(self):
        route = self.function("assess_and_spawn_mission_swarm")
        self.assertFalse(self.has_process_local_task_lookup(route))
        self.assertEqual(len(self.helper_calls(route)), 1)
        constants = {
            node.value for node in ast.walk(route)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        for field in (
            "description", "title", "capability", "sector", "success_criteria",
            "depends_on", "impact_score", "mission_priority",
        ):
            self.assertIn(field, constants)
        self.assertIn("HTTPException", {
            node.id for node in ast.walk(route) if isinstance(node, ast.Name)
        })

    def test_worker_wave_uses_canonical_task_helper_not_process_cache(self):
        route = self.function("run_mission_worker_wave")
        self.assertFalse(self.has_process_local_task_lookup(route))
        self.assertEqual(len(self.helper_calls(route)), 1)


if __name__ == "__main__":
    unittest.main()
