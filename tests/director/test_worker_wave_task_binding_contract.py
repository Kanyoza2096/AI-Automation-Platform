"""Regression contract for persisted-task-derived Director worker-wave inputs."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


API_PATH = Path(__file__).resolve().parents[2] / "services" / "director" / "api.py"


class WorkerWaveTaskBindingContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(API_PATH.read_text(encoding="utf-8"))

    def test_worker_wave_route_does_not_trust_request_objectives_or_inputs(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        request_fields = {
            node.attr for node in ast.walk(route)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "body"
        }
        self.assertNotIn("objectives", request_fields)
        self.assertNotIn("inputs_by_agent", request_fields)

    def test_worker_wave_receives_only_task_derived_mappings(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        calls = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_spawned_wave"
        ]
        self.assertEqual(len(calls), 1)
        kwargs = {item.arg: item.value for item in calls[0].keywords}
        self.assertIsInstance(kwargs["objectives"], ast.Name)
        self.assertEqual(kwargs["objectives"].id, "derived_objectives")
        self.assertIsInstance(kwargs["inputs_by_agent"], ast.Name)
        self.assertEqual(kwargs["inputs_by_agent"].id, "derived_inputs")

    def test_objective_is_derived_from_persisted_task_description_and_criteria(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        constants = {
            node.value for node in ast.walk(route)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertIn("description", constants)
        self.assertIn("success_criteria", constants)
        self.assertIn("capability", constants)
        self.assertIn("task_id", constants)
        self.assertIn("depends_on", constants)


if __name__ == "__main__":
    unittest.main()
