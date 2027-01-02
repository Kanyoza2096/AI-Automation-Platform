"""The health surface contract, asserted statically.

There are four health routes on the platform app and one more on the engineering
worker. That is more than ideal, but removing one is a deployment change (load
balancers and probes are configured outside this repository), so this test pins
the *semantics* instead of shrinking the surface:

* liveness answers "is this process alive" and must not touch any dependency;
* readiness answers "should traffic reach me" and must be built from cached
  evidence, failing closed with a retry hint;
* both are served for GET and HEAD, because probes use HEAD.

Importing ``main`` needs the full runtime dependency tree, so this reads the
source instead. That is a deliberate trade: a static contract still catches an
accidental removal or a liveness handler that starts calling the database.
"""
from __future__ import annotations

import ast
from pathlib import Path

MAIN = Path(__file__).resolve().parent.parent / "main.py"

CANONICAL_ROUTES = ("/health", "/health/live", "/health/ready", "/health/detailed")


def _tree() -> ast.Module:
    return ast.parse(MAIN.read_text(encoding="utf-8"))


def _registered_routes(tree: ast.Module) -> set[tuple[str, str]]:
    """(method, path) pairs from ``@app.<method>("<path>")`` decorators."""
    routes: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            if not isinstance(func, ast.Attribute):
                continue
            if not isinstance(func.value, ast.Name) or func.value.id != "app":
                continue
            if not decorator.args or not isinstance(decorator.args[0], ast.Constant):
                continue
            path = decorator.args[0].value
            if isinstance(path, str):
                routes.add((func.attr.lower(), path))
    return routes


def _function_source(tree: ast.Module, name: str) -> str:
    source = MAIN.read_text(encoding="utf-8")
    lines = source.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"{name} not found in main.py")


def test_every_canonical_health_route_is_registered():
    routes = _registered_routes(_tree())
    paths = {path for _, path in routes}
    missing = [path for path in CANONICAL_ROUTES if path not in paths]
    assert missing == [], f"health routes disappeared: {missing}"


def test_readiness_is_served_for_head_as_well_as_get():
    """Probes commonly use HEAD; a GET-only readiness route 405s them."""
    routes = _registered_routes(_tree())
    assert ("get", "/health/ready") in routes
    assert ("head", "/health/ready") in routes


def test_liveness_does_not_touch_a_dependency():
    """Liveness must answer while every dependency is down, so it may not probe."""
    body = _function_source(_tree(), "_liveness_payload")
    for forbidden in ("health_registry", "_read_health_snapshot", "_build_readiness", "check_all"):
        assert forbidden not in body, (
            f"_liveness_payload references {forbidden!r}. Liveness must not depend on "
            "downstream health or a restart loop becomes a crash loop."
        )


def test_readiness_is_built_from_cached_evidence():
    body = _function_source(_tree(), "_build_readiness")
    assert "_read_health_snapshot" in body or "read_snapshot" in body
    assert "build_operational_readiness" in body


def test_readiness_fails_closed_with_a_retry_hint():
    source = MAIN.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = _tree()
    ready_handlers = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.args
            and isinstance(dec.args[0], ast.Constant)
            and dec.args[0].value == "/health/ready"
            for dec in node.decorator_list
        )
    ]
    assert ready_handlers, "no /health/ready handler found"
    body = "\n".join(
        "\n".join(lines[handler.lineno - 1 : handler.end_lineno]) for handler in ready_handlers
    )
    assert "not_ready" in body
    assert "Retry-After" in body
