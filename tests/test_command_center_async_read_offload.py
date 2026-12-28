from __future__ import annotations

import ast
from pathlib import Path


def _command_center_module():
    path = Path(__file__).resolve().parents[1] / "routes" / "command_center_routes.py"
    return ast.parse(path.read_text(encoding="utf-8"))


def _function(module, name):
    return next(
        node for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _awaited_calls(function):
    return {
        node.value.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    }


def test_sync_source_composition_is_offloaded_to_starlette_threadpool():
    module = _command_center_module()
    helper = _function(module, "_sources_async")

    assert "run_in_threadpool" in _awaited_calls(helper)
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_in_threadpool"
        and any(isinstance(arg, ast.Name) and arg.id == "_sources" for arg in node.args)
        for node in ast.walk(helper)
    )


def test_both_command_center_read_routes_use_offloaded_sources():
    module = _command_center_module()

    for route_name in ("command_center_read_model", "command_center_situation"):
        route = _function(module, route_name)
        assert "_sources_async" in _awaited_calls(route)
