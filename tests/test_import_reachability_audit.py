"""Contracts for the import-reachability audit, and the modules it protects.

``scripts/audit_import_reachability.py`` exists because two retirement decisions
were made on grep evidence that only counted top-level imports. A function-local
import is still a dependency: ``core/render_queue.py``, ``services/content_engine.py``
and ``domain/publishing/canonical_pipeline.py`` all import the card renderer inside
a function body, so a top-level scan reports zero importers for live code.

These tests pin two things: that the tool resolves the import shapes this
repository actually uses, and that the live image-generation fallback stays
reachable so a future cleanup cannot delete it by mistake.
"""

from __future__ import annotations

import textwrap

import pytest

from scripts.audit_import_reachability import (
    REPO_ROOT,
    build_graph,
    entrypoints,
    path_to,
    reachable_from,
)


@pytest.fixture(scope="module")
def repo_graph():
    modules = build_graph(REPO_ROOT)
    roots = entrypoints(modules, REPO_ROOT)
    reachable, parent = reachable_from(modules, roots)
    return modules, roots, reachable, parent


def _write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")


def test_function_local_import_is_an_edge(tmp_path):
    """The shape that hid the live renderer: an import inside a function body."""
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(
        tmp_path / "pkg" / "caller.py",
        """
        def render():
            from pkg import heavy
            return heavy.VALUE
        """,
    )
    _write(tmp_path / "pkg" / "heavy.py", "VALUE = 1\n")

    modules = build_graph(tmp_path)
    reachable, _ = reachable_from(modules, ["pkg.caller"])
    assert "pkg.heavy" in reachable


def test_relative_import_resolves_to_sibling(tmp_path):
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "a.py", "from . import b\n")
    _write(tmp_path / "pkg" / "b.py", "VALUE = 1\n")

    modules = build_graph(tmp_path)
    reachable, _ = reachable_from(modules, ["pkg.a"])
    assert "pkg.b" in reachable


def test_dynamic_route_mount_table_counts_as_entrypoints(repo_graph):
    """main.py mounts routers from string literals, which have no import edge."""
    modules, roots, _, _ = repo_graph
    assert "main" in roots
    assert "api.timeline_routes" in roots


def test_every_source_module_is_parsed(repo_graph):
    """A walker that silently skips files would under-report reachability."""
    modules, _, _, _ = repo_graph
    on_disk = {
        p.relative_to(REPO_ROOT).with_suffix("").as_posix().replace("/", ".")
        for p in (REPO_ROOT / "services").rglob("*.py")
        if "__pycache__" not in p.parts and p.name != "__init__.py"
    }
    assert on_disk - set(modules) == set()


def test_card_renderer_cluster_is_reachable(repo_graph):
    """The renderer is a live publishing fallback, not dead code.

    ``domain/publishing/canonical_pipeline.py`` renders a card when the LLM
    image engine returns nothing, and ``core/render_queue.py`` renders through
    ``services/card_renderer.py``. Both are reachable from ``lifecycle``, so
    deleting the cluster would silently drop the deterministic image fallback
    from publishing.
    """
    modules, _, reachable, parent = repo_graph
    for name in (
        "services.card_renderer",
        "services.rendering.engine",
        "core.render_queue",
        "services.content_engine",
        "domain.publishing.canonical_pipeline",
    ):
        assert name in modules, f"{name} is missing from the graph"
        assert name in reachable, f"{name} is unreachable but still imported"
        assert path_to(name, parent), f"{name} has no entrypoint path"


def test_whole_rendering_package_is_reachable(repo_graph):
    _, _, reachable, _ = repo_graph
    rendering = {n for n in reachable if n.startswith("services.rendering.")}
    assert "services.rendering.layout_quote" in rendering
    assert len(rendering) >= 10


def test_retired_legacy_publisher_is_gone(repo_graph):
    modules, _, reachable, _ = repo_graph
    assert "services.publish_worker" not in modules
    assert "services.publish_worker" not in reachable


def test_unresolved_decisions_are_still_present(repo_graph):
    """Gmail cleanup and the Reliability Engine await an operator decision.

    Their presence is asserted so no later cleanup removes them by accident
    while the decision is open.
    """
    modules, _, reachable, _ = repo_graph
    assert "services.email_cleanup_scheduler" in modules
    assert "services.reliability.engine" in modules
    assert "services.email_cleanup_scheduler" not in reachable
    assert "services.reliability.engine" not in reachable
