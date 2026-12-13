"""Static no-bypass checks for the WP-03 workspace authorization gate."""
from __future__ import annotations

import ast
from pathlib import Path


RUNTIME = Path("services/director/orchestration/runtime.py")
CONTRACTS = Path("services/director/orchestration/contracts.py")
GUARDED_RUNTIME_METHODS = {
    "spawn_agent",
    "spawn_swarm",
    "assign_task",
    "execute_agent",
    "execute_approved_task",
}


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def _calls(node: ast.AST, attribute: str) -> list[ast.Call]:
    found = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Attribute) and func.attr == attribute:
            found.append(child)
    return found


def test_every_spawn_assign_and_execute_method_calls_the_gate():
    tree = _tree(RUNTIME)
    methods = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
    }
    missing = []
    for name in sorted(GUARDED_RUNTIME_METHODS):
        method = methods.get(name)
        if method is None or not _calls(method, "require"):
            missing.append(name)
    assert missing == []


def test_runtime_installs_the_registry_workspace_guard():
    source = RUNTIME.read_text(encoding="utf-8")
    assert "set_workspace_authorization" in source
    assert "self.workspace_authorization.require_context" in source


def test_registry_invoke_calls_the_workspace_guard():
    tree = _tree(CONTRACTS)
    registry = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == "AdapterRegistry"
    )
    invoke = next(
        node
        for node in ast.walk(registry)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "invoke"
    )
    guarded = [
        call
        for call in _calls(invoke, "_workspace_authorization")
        if call.args
    ]
    assert guarded
