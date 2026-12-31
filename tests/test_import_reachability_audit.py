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

import subprocess
import sys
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


RENDERER_DECLARATION_FILES = (
    "core/service_definitions.py",
    "core/engine_topology.py",
    "services/engine_health_handlers.py",
    "services/director/analysis.py",
    "services/director/cognition/world_model.py",
    "services/pipeline/pipeline.py",
    "domain/publishing/canonical_pipeline.py",
)


def test_card_renderer_cluster_is_retired(repo_graph):
    """The deterministic card renderer is retired; only LLM image generation remains."""
    for rel in (
        "services/card_renderer.py",
        "services/rendering",
        "core/render_queue.py",
    ):
        assert not (REPO_ROOT / rel).exists(), f"{rel} should be deleted"
    modules, _, reachable, _parent = repo_graph
    for name in ("services.card_renderer", "services.rendering.engine", "core.render_queue"):
        assert name not in modules, f"{name} still resolves"
    assert "services.image_engine" in reachable


def test_card_renderer_is_absent_from_runtime_declarations():
    """Deleting the modules is not enough: the declarations must be gone too.

    A service definition, an engine topology entry or a pipeline stage that still
    names the renderer would either fail at boot or silently re-register a dead
    capability. This reads the files rather than the import graph, because a
    string in a registry is not an import.
    """
    offenders = []
    for rel in RENDERER_DECLARATION_FILES:
        path = REPO_ROOT / rel
        if not path.exists():
            offenders.append(f"{rel} (missing)")
            continue
        text = path.read_text().lower()
        for needle in ("card_renderer", "svg_renderer", "render_queue", "services.rendering"):
            if needle in text:
                offenders.append(f"{rel}: {needle}")
    assert offenders == [], offenders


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


def test_director_package_import_does_not_load_the_api():
    """Importing one Director submodule must not build the whole Director.

    ``services/director/__init__.py`` used to re-export the API surface eagerly,
    so ``from services.director.deliberation import ...`` executed the FastAPI
    route table and the orchestration tree. That is how ``organism`` started
    needing PyYAML in a test job that installs only pytest, fastapi and httpx.

    A fresh interpreter is the only honest check: any earlier import in the
    pytest process would hide the cost.
    """
    probe = textwrap.dedent(
        """
        import sys
        import services.director.deliberation  # noqa: F401

        leaked = [
            name
            for name in ("services.director.api", "domain.content.topic_selector", "yaml")
            if name in sys.modules
        ]
        print(",".join(leaked))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", (
        "importing services.director.deliberation pulled in the Director API: "
        + result.stdout.strip()
    )


def test_director_api_exports_resolve_lazily():
    """The public names stay importable from the package root."""
    probe = textwrap.dedent(
        """
        from services.director import (
            create_app,
            get_director,
            init_director,
            shutdown_director,
        )

        assert all(
            callable(fn) for fn in (create_app, get_director, init_director, shutdown_director)
        )
        print("ok")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"



def test_explain_distinguishes_an_absent_module_from_an_unreachable_one():
    """A deleted module must not read like a live module with no callers.

    The two answers mean different things to a reviewer: "unreachable" invites a
    retirement decision, "absent" says the decision is already made. The audit
    reported both as unreachable before this check.
    """
    absent = subprocess.run(
        [sys.executable, "scripts/audit_import_reachability.py", "--explain", "services.card_renderer"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "services.card_renderer: NOT IN THE MODULE GRAPH" in absent
    assert "UNREACHABLE from every entrypoint" not in absent

    live_but_orphaned = subprocess.run(
        [
            sys.executable,
            "scripts/audit_import_reachability.py",
            "--explain",
            "services.director.orchestration.attribution",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "services.director.orchestration.attribution: UNREACHABLE from every entrypoint" in live_but_orphaned
