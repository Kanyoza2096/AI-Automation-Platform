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

    def test_worker_wave_hydrates_canonical_task_from_workspace_store_after_restart(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        canonical_reads = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_workspace_task"
        ]
        scoped_helpers = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_get_workspace_mission_task"
        ]
        self.assertEqual(len(canonical_reads) + len(scoped_helpers), 1)
        self.assertFalse(any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "director"
            and node.attr == "tasks"
            for node in ast.walk(route)
        ))

    def test_worker_wave_objective_uses_real_line_breaks(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        objective_strings = [
            node for node in ast.walk(route)
            if isinstance(node, ast.JoinedStr)
            and any(
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and part.value.startswith("Mission task: ")
                for part in node.values
            )
        ]
        self.assertEqual(len(objective_strings), 1)
        self.assertTrue(any(
            isinstance(part, ast.Constant) and part.value == "\n"
            for part in objective_strings[0].values
        ))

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
            and node.func.id == "run_coordinated_wave"
        ]
        self.assertEqual(len(calls), 1)
        kwargs = {item.arg: item.value for item in calls[0].keywords}
        self.assertIsInstance(kwargs["objectives"], ast.Name)
        self.assertEqual(kwargs["objectives"].id, "derived_objectives")
        self.assertIsInstance(kwargs["inputs_by_agent"], ast.Name)
        self.assertEqual(kwargs["inputs_by_agent"].id, "derived_inputs")

    def test_worker_wave_runs_phase4_context_guard_before_colony_claims(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        guard_calls = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_require_worker_wave_dispatch_context"
        ]
        colony_calls = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_coordinated_wave"
        ]
        self.assertEqual(len(guard_calls), 1)
        self.assertEqual(len(colony_calls), 1)
        self.assertLess(guard_calls[0].lineno, colony_calls[0].lineno)
        self.assertEqual(len(guard_calls[0].args), 1)
        self.assertIsInstance(guard_calls[0].args[0], ast.Name)
        self.assertEqual(guard_calls[0].args[0].id, "runtime")
        kwargs = {item.arg: item.value for item in guard_calls[0].keywords}
        self.assertEqual(set(kwargs), {
            "mission_id", "workspace_id", "agent_ids",
            "wave_budget_seconds", "brief",
        })
        self.assertIsInstance(kwargs["agent_ids"], ast.Attribute)
        self.assertEqual(kwargs["agent_ids"].attr, "agent_ids")
        self.assertIsInstance(kwargs["wave_budget_seconds"], ast.Attribute)
        self.assertEqual(kwargs["wave_budget_seconds"].attr, "timeout_seconds")
        self.assertIsInstance(kwargs["brief"], ast.Call)
        self.assertEqual(kwargs["brief"].func.id, "next")
        self.assertIsInstance(kwargs["brief"].args[0], ast.Call)
        self.assertEqual(kwargs["brief"].args[0].func.id, "iter")

    def test_worker_wave_context_guard_has_no_fail_open_branch(self):
        helper = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_require_worker_wave_dispatch_context"
        )
        raised_codes = set()
        for node in ast.walk(helper):
            if not (
                isinstance(node, ast.Raise)
                and isinstance(node.exc, ast.Call)
                and isinstance(node.exc.func, ast.Name)
                and node.exc.func.id == "HTTPException"
            ):
                continue
            for argument in node.exc.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    raised_codes.add(argument.value)
        self.assertIn("worker_wave_context_unavailable:phase4_not_deployed", raised_codes)
        self.assertIn("worker_wave_context_unavailable:assembly_failed", raised_codes)
        self.assertIn("worker_wave_context_unavailable:no_derivable_route", raised_codes)
        self.assertFalse(any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "context"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
            and node.value.value is None
            for node in ast.walk(helper)
        ))

    def test_worker_wave_hydrates_only_bounded_persisted_editorial_inputs(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run_mission_worker_wave"
        )
        constants = {
            node.value for node in ast.walk(route)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertIn("inputs_preview", constants)
        for field in ("topic", "brief", "brand_name", "brand_slug", "audience", "voice", "platform", "source_material"):
            self.assertIn(field, constants)
        self.assertIn("safe_preview", {
            node.id for node in ast.walk(route) if isinstance(node, ast.Name)
        })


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


    def test_single_agent_route_does_not_trust_request_objective_or_inputs(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "execute_mission_agent"
        )
        request_fields = {
            node.attr for node in ast.walk(route)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "body"
        }
        self.assertNotIn("objective", request_fields)
        self.assertNotIn("inputs", request_fields)

    def test_single_agent_execution_uses_canonical_task_derived_context(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "execute_mission_agent"
        )
        canonical_reads = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_workspace_task"
        ]
        self.assertEqual(len(canonical_reads), 1)
        execute_calls = [
            node for node in ast.walk(route)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute_agent"
        ]
        self.assertEqual(len(execute_calls), 1)
        kwargs = {item.arg: item.value for item in execute_calls[0].keywords}
        self.assertIsInstance(kwargs["objective"], ast.Name)
        self.assertEqual(kwargs["objective"].id, "derived_objective")
        self.assertIsInstance(kwargs["inputs"], ast.Name)
        self.assertEqual(kwargs["inputs"].id, "derived_inputs")

    def test_single_agent_follow_up_assessment_uses_canonical_task_fields(self):
        route = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "execute_mission_agent"
        )
        constants = {
            node.value for node in ast.walk(route)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        for field in (
            "description", "capability", "success_criteria", "depends_on",
            "impact_score", "mission_priority", "task_id",
        ):
            self.assertIn(field, constants)



    def test_swarm_routes_use_canonical_workspace_task_reader_not_process_cache(self):
        expected = {
            "assign_mission_task",
            "spawn_mission_swarm",
            "assess_and_spawn_mission_swarm",
            "run_mission_worker_wave",
            "ask_mission_engine",
            "answer_mission_engine",
        }
        routes = {
            node.name: node for node in ast.walk(self.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for name in expected:
            with self.subTest(route=name):
                route = routes[name]
                canonical_calls = [
                    node for node in ast.walk(route)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in {
                        "_load_canonical_workspace_task",
                        "_get_workspace_mission_task",
                        "_load_visible_task",
                    }
                ]
                self.assertGreaterEqual(len(canonical_calls), 1)
                process_cache_reads = [
                    node for node in ast.walk(route)
                    if isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Attribute)
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == "director"
                    and node.value.attr == "tasks"
                ]
                self.assertEqual(process_cache_reads, [])

    def test_canonical_workspace_task_helper_enforces_scoped_store_contract(self):
        helper = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_load_canonical_workspace_task"
        )
        calls = [
            node for node in ast.walk(helper)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_workspace_task"
        ]
        self.assertEqual(len(calls), 1)
        kwargs = {item.arg: item.value for item in calls[0].keywords}
        self.assertEqual(set(kwargs), {"task_id", "workspace_id", "mission_id"})


if __name__ == "__main__":
    unittest.main()
