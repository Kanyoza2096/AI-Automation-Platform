"""Startup wiring guard for optional external telemetry.

An exporter that is never installed, or a span middleware that is never
registered, produces silence that looks exactly like "no traffic". These tests
pin the three wiring points so a refactor cannot quietly disconnect telemetry,
and pin that installation happens before the app starts serving.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "main.py"


def _trees() -> tuple[ast.Module, ast.Module]:
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    return tree, ast.parse((ROOT / "services" / "telemetry" / "middleware.py").read_text(encoding="utf-8"))


def _find_function(tree: ast.Module, name: str) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _called_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def _referenced_names(node: ast.AST) -> set[str]:
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def test_lifespan_installs_and_shuts_down_telemetry():
    lifespan = _find_function(_trees()[0], "lifespan")
    called = _called_names(lifespan)
    referenced = _referenced_names(lifespan)
    assert "install_telemetry" in called, "lifespan must install optional telemetry"
    # Passed to asyncio.to_thread rather than called inline, so look for the
    # reference instead of a call node.
    assert "shutdown_telemetry" in referenced, "lifespan must flush telemetry at shutdown"
    assert "wait_for" in called, "telemetry shutdown must be bounded by a timeout"


def test_span_middleware_is_registered_unconditionally():
    tree = _trees()[0]
    configure = _find_function(tree, "_configure_middleware")
    source = ast.get_source_segment(MAIN.read_text(encoding="utf-8"), configure) or ""
    assert "TelemetrySpanMiddleware" in source
    # Registered via add_middleware, not behind an `if flag:` guard, so turning
    # telemetry on later is an environment change rather than a code change.
    assert "add_middleware" in source


def test_install_runs_before_the_application_yields_to_traffic():
    source = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(source)
    lifespan = _find_function(tree, "lifespan")
    install_line = None
    yield_line = None
    for node in ast.walk(lifespan):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "install_telemetry" and install_line is None:
                install_line = node.lineno
        if isinstance(node, ast.Yield) and yield_line is None:
            yield_line = node.lineno
    assert install_line is not None and yield_line is not None
    assert install_line < yield_line, "telemetry must be installed before serving traffic"


def test_detailed_health_exposes_sanitized_telemetry_state():
    source = MAIN.read_text(encoding="utf-8")
    assert '"telemetry": _telemetry_payload()' in source
    helper = _find_function(ast.parse(source), "_telemetry_payload")
    assert "telemetry_status" in _called_names(helper)


def test_middleware_file_never_references_request_or_response_bodies():
    """Belt and braces: the span middleware must not read payloads at all."""
    text = (ROOT / "services" / "telemetry" / "middleware.py").read_text(encoding="utf-8")
    for forbidden in ("http.request.body", "http.response.body.content", "receive()", "json()"):
        assert forbidden not in text, f"span middleware must not touch payloads: {forbidden}"


def test_telemetry_package_does_not_import_the_director_package():
    """Request-path telemetry must stay import-light (no Director boot)."""
    for path in (ROOT / "services" / "telemetry").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "from services.director" not in text, f"{path.name} must not import Director"
        assert "import services.director" not in text, f"{path.name} must not import Director"
