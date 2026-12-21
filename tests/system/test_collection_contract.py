"""Meta-contracts for the organism suite itself.

These tests keep the proof honest:

- the suite contains no skip or xfail escape hatches;
- its module basenames cannot collide with the rest of ``tests/`` (the cause of
  the three pre-existing ``tests/reliability`` collection errors);
- the stage ledger refuses a reordered or incomplete spine, so a passing
  end-to-end test cannot be a false pass.
"""
from __future__ import annotations

import pathlib

import pytest

from tests.system.organism_harness import SPINE_STAGES, StageLedger


SYSTEM_DIR = pathlib.Path(__file__).resolve().parent
TESTS_DIR = SYSTEM_DIR.parent


def _system_test_files() -> list[pathlib.Path]:
    return sorted(SYSTEM_DIR.glob("test_*.py"))


def test_system_suite_has_no_skip_or_xfail_escape_hatches():
    # Build the tokens by concatenation so this guard does not match itself.
    forbidden = (
        "pytest." + "skip(",
        "pytest." + "importorskip(",
        "pytest.mark." + "skip",
        "pytest.mark." + "xfail",
    )
    offenders: list[str] = []
    for path in _system_test_files():
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                offenders.append(f"{path.name}:{token}")
    assert offenders == [], f"skip/xfail escape hatches are forbidden: {offenders}"


def test_system_suite_basenames_do_not_collide_with_the_rest_of_tests():
    system_names = {path.name for path in _system_test_files()}
    collisions: dict[str, list[str]] = {}
    for path in TESTS_DIR.rglob("test_*.py"):
        if path.parent == SYSTEM_DIR:
            continue
        if path.name in system_names:
            collisions.setdefault(path.name, []).append(str(path.relative_to(TESTS_DIR)))
    assert collisions == {}, f"duplicate test module basenames: {collisions}"


def test_stage_ledger_rejects_a_reordered_spine():
    ledger = StageLedger()
    ledger.record("request")
    ledger.record("admission")
    with pytest.raises(AssertionError, match="organism_stage_out_of_order"):
        ledger.record("request")


def test_stage_ledger_rejects_an_incomplete_spine():
    ledger = StageLedger()
    ledger.record("request")
    ledger.record("admission")
    with pytest.raises(AssertionError, match="organism_spine_incomplete"):
        ledger.require_complete()


def test_stage_ledger_accepts_a_complete_ordered_spine():
    ledger = StageLedger()
    for stage in SPINE_STAGES:
        ledger.record(stage)
    ledger.require_complete()
    assert ledger.names == list(SPINE_STAGES)
