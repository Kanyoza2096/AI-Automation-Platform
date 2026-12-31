"""Layer boundaries: Scheduler -> Director -> Swarm -> governed execution.

The architecture only stays safe while the direction of these edges holds:

* the automation worker consumes authorized work; it holds no Director,
  mission-admission or publishing authority;
* the scheduler admits and delegates; it never executes a publish itself;
* the Director plans, admits and hands off by writing a durable outbox row; it
  never executes publishing through the Action Kernel itself;
* exactly one small, named set of modules may call ``execute_governed_publish``.

These are static import assertions, so they cost nothing at runtime and fail on
the commit that erodes a boundary rather than in production.
"""

from __future__ import annotations

import pytest

from scripts.audit_import_reachability import REPO_ROOT, build_graph

# Modules allowed to reach the governed publish executor. Each is a deliberate
# entry, not an accident: the outbox drainer executes claimed work, the two
# workflows publish from a governed workflow step, e2e_routes is a test-only
# surface, and director_bindings is an explicit-caller binding that refuses
# autonomous (source-less) invocations. Adding a name here is a governance
# decision and should be reviewed as one.
GOVERNED_PUBLISH_CALLERS = frozenset(
    {
        "api.e2e_routes",
        "core.publish_outbox",
        "services.director_bindings",
        "workflows.article_workflow",
        "workflows.post_workflow",
    }
)

# Director modules allowed to import the Action Kernel, with the reason. The
# Director reads kernel contracts for capability discovery; it must never
# execute through it.
DIRECTOR_KERNEL_READERS = frozenset({"services.director.core"})


@pytest.fixture(scope="module")
def graph():
    return build_graph(REPO_ROOT)


def _importers(graph, needle: str) -> set[str]:
    return {name for name, module in graph.items() if any(needle in i for i in module.imports)}


def _package_modules(graph, prefix: str) -> set[str]:
    return {name for name in graph if name == prefix or name.startswith(prefix + ".")}


def test_automation_worker_holds_no_director_authority(graph):
    """The worker consumes authorized work; it must not import Director code."""
    worker = _package_modules(graph, "workers.automation_worker")
    assert worker, "workers.automation_worker is missing from the graph"
    offenders = {
        name
        for name in worker
        for imported in graph[name].imports
        if imported == "services.director" or imported.startswith("services.director.")
    }
    assert offenders == set()


def test_scheduler_admits_but_never_executes_publishing(graph):
    scheduler = _package_modules(graph, "scheduler")
    assert scheduler, "scheduler package is missing from the graph"
    forbidden = (
        "execute_governed_publish",
        "services.action_kernel",
        "services.publish_orchestration",
        "domain.publishing.canonical_pipeline",
        "core.publish_outbox",
    )
    offenders = {
        (name, imported)
        for name in scheduler
        for imported in graph[name].imports
        if any(token in imported for token in forbidden)
    }
    assert offenders == set()


def test_director_never_executes_through_the_kernel(graph):
    """The Director hands off by writing an outbox row; it does not publish."""
    director = _package_modules(graph, "services.director")
    assert director, "services.director package is missing from the graph"
    assert {name for name in director if "execute_governed_publish" in " ".join(graph[name].imports)} == set()


def test_only_declared_modules_reach_the_governed_publish_executor(graph):
    assert _importers(graph, "execute_governed_publish") == set(GOVERNED_PUBLISH_CALLERS)


def test_director_kernel_access_is_read_only_and_declared(graph):
    director = _package_modules(graph, "services.director")
    readers = {
        name
        for name in director
        if any("services.action_kernel" in imported for imported in graph[name].imports)
    }
    assert readers <= DIRECTOR_KERNEL_READERS
