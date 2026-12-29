"""The scheduler registry must describe the code, and the manifest must be honest.

Two contracts:

1. Every registry entry names a start symbol that really appears in the module it
   claims starts it. A refactor that moves or renames a loop breaks this test
   instead of silently orphaning the loop.
2. The deployment manifest's declared processes are compared with the owners the
   registry requires. The known gap (the automation loops live in a process the
   Procfile does not start) is pinned to an exact set, so fixing it - or breaking
   it further - is a deliberate, visible change.
"""
import pathlib

import pytest

from services import scheduler_registry as registry

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROCFILE = ROOT / "Procfile"

# Deployment reality as of 2026-12-29: the honcho manifest launches only `web`
# (512 MiB budget, asserted by tests/test_verification_in_process_integration.py).
# Every other loop must be listed in scheduler_registry.EXTERNAL_HOSTS with the
# host that really runs it, so nothing is silently assumed to be running.
KNOWN_UNDECLARED = {
    "workers_heartbeat",
    "engineering_worker",
    "action_outbox",
    "business_automation",
    "automation_heartbeat",
}


def test_every_loop_declares_a_real_start_symbol():
    missing = []
    for loop in registry.SCHEDULER_LOOPS:
        source = ROOT / loop.started_by
        if not source.exists():
            missing.append(f"{loop.name}: {loop.started_by} does not exist")
            continue
        if loop.start_symbol not in source.read_text(errors="ignore"):
            missing.append(f"{loop.name}: {loop.start_symbol!r} not found in {loop.started_by}")
    assert missing == []


def test_loop_names_are_unique():
    names = [loop.name for loop in registry.SCHEDULER_LOOPS]
    assert len(names) == len(set(names))


def test_every_loop_has_a_known_owner():
    owners = {loop.owner for loop in registry.SCHEDULER_LOOPS}
    assert owners == {
        registry.OWNER_WEB,
        registry.OWNER_AUTOMATION,
        registry.OWNER_WORKERS,
        registry.OWNER_ENGINEERING,
    }


def test_procfile_owner_mapping_matches_real_process_names():
    owners = registry.declared_owners(PROCFILE.read_text())
    assert owners == frozenset({registry.OWNER_WEB})


def test_manifest_launches_exactly_one_process():
    """The honcho manifest is web-only; see the RAM guard in the verifier suite."""
    process_lines = [
        line for line in PROCFILE.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(process_lines) == 1, process_lines
    assert process_lines[0].startswith("web:")


def test_undeclared_loops_match_the_recorded_deployment_gap():
    undeclared = {loop.name for loop in registry.undeclared_loops(PROCFILE.read_text())}
    assert undeclared == KNOWN_UNDECLARED, (
        "The Procfile/registry topology changed. A new undeclared loop means a "
        "capability lost its process; a vanished one means the expectation above "
        "is stale."
    )


def test_every_loop_outside_the_manifest_names_a_real_host():
    """No loop may be assumed to run just because it exists in code."""
    unhosted = [loop.name for loop in registry.unhosted_loops(PROCFILE.read_text())]
    assert unhosted == [], unhosted


def test_external_hosts_only_describe_existing_loops():
    names = {loop.name for loop in registry.SCHEDULER_LOOPS}
    assert set(registry.EXTERNAL_HOSTS) <= names
    assert all(reason.strip() for reason in registry.EXTERNAL_HOSTS.values())


def test_describe_reports_counts_without_side_effects():
    report = registry.describe(PROCFILE.read_text())
    assert report["total_loops"] == len(registry.SCHEDULER_LOOPS)
    assert report["undeclared"] == sorted(KNOWN_UNDECLARED) or set(report["undeclared"]) == KNOWN_UNDECLARED
    assert sum(report["by_owner"].values()) == report["total_loops"]


@pytest.mark.parametrize("loop", registry.loops_for_owner(registry.OWNER_WEB))
def test_web_loops_are_started_from_a_web_boot_module(loop):
    assert loop.started_by in {"main.py", "lifecycle.py", "services/director/core.py"}
