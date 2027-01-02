"""Contract tests for the quality gate ratchet.

The gate is the mechanism every other quality claim depends on, so its arithmetic
is tested directly rather than trusted. The failure modes that matter:

* a file with legacy findings must pass at its baseline and fail on the next one;
* a file with no baseline entry must be clean;
* an unreadable or missing baseline must degrade to "no budget", never to
  "unlimited budget".
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_gate():
    path = REPO_ROOT / "scripts" / "quality_gate.py"
    spec = importlib.util.spec_from_file_location("kdo_quality_gate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


# --- line parsing -----------------------------------------------------------


def test_ruff_concise_lines_resolve_to_a_file():
    line = "services/director/api.py:123:5: BLE001 Do not catch blind exception: `Exception`"
    assert gate._file_of(line) == "services/director/api.py"


def test_mypy_lines_resolve_to_a_file():
    line = 'services/director/api.py:499: error: Name "logger" is not defined  [name-defined]'
    assert gate._file_of(line) == "services/director/api.py"


def test_counts_are_grouped_per_file():
    lines = [
        "a.py:1:1: F401 x",
        "a.py:2:1: F401 y",
        "b.py:9:1: BLE001 z",
    ]
    assert gate._counts_by_file(lines) == {"a.py": 2, "b.py": 1}


# --- the ratchet ------------------------------------------------------------


def test_a_file_at_its_baseline_passes():
    new, absorbed = gate._apply_baseline(["a.py:1:1: F401 x"], {"a.py": 1})
    assert new == []
    assert absorbed == 1


def test_one_finding_beyond_the_baseline_fails():
    violations = ["a.py:1:1: F401 x", "a.py:2:1: F401 y"]
    new, absorbed = gate._apply_baseline(violations, {"a.py": 1})
    assert absorbed == 1
    assert new == ["a.py:2:1: F401 y"]


def test_a_file_with_no_baseline_must_be_clean():
    new, absorbed = gate._apply_baseline(["new.py:1:1: F401 x"], {})
    assert absorbed == 0
    assert new == ["new.py:1:1: F401 x"]


def test_a_zero_baseline_buys_nothing():
    new, _ = gate._apply_baseline(["a.py:1:1: F401 x"], {"a.py": 0})
    assert new == ["a.py:1:1: F401 x"]


def test_baseline_budget_is_per_file_not_global():
    violations = ["a.py:1:1: F401 x", "b.py:1:1: F401 y"]
    new, absorbed = gate._apply_baseline(violations, {"a.py": 5})
    assert absorbed == 1
    assert new == ["b.py:1:1: F401 y"]


# --- baseline loading -------------------------------------------------------


def test_a_missing_baseline_is_empty_not_unlimited(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "BASELINE_PATH", tmp_path / "absent.json")
    assert gate._load_baseline() == {}


def test_a_corrupt_baseline_is_empty_not_unlimited(tmp_path, monkeypatch):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(gate, "BASELINE_PATH", path)
    assert gate._load_baseline() == {}


def test_non_integer_baseline_entries_are_ignored(tmp_path, monkeypatch):
    path = tmp_path / "mixed.json"
    path.write_text(json.dumps({"ruff:a.py": 2, "ruff:b.py": "lots"}), encoding="utf-8")
    monkeypatch.setattr(gate, "BASELINE_PATH", path)
    assert gate._load_baseline() == {"ruff:a.py": 2}


# --- scope ------------------------------------------------------------------


def test_migrations_and_vendor_trees_are_never_scanned():
    files = gate.all_python_files()
    assert files, "expected the repository to contain Python files"
    for name in files:
        assert not name.startswith(gate.SKIP_PREFIXES)


def test_the_checked_in_baseline_is_wellformed():
    baseline = gate._load_baseline()
    assert baseline, "the repository must ship a baseline or every legacy file fails"
    for key, value in baseline.items():
        assert ":" in key, f"baseline key must be 'tool:path', got {key!r}"
        assert value > 0, f"a zero-count baseline entry is dead weight: {key}"


@pytest.mark.parametrize("tool", ["ruff", "mypy"])
def test_the_baseline_covers_both_tools(tool):
    baseline = gate._load_baseline()
    assert any(key.startswith(f"{tool}:") for key in baseline), f"no {tool} entries in baseline"
