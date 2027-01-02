"""Migration ordering: one rule, no drift, no hang.

The migration chain does not build from zero (it stops at 022, see
``deploy/local/README.md``), so this suite does not try to repair history. It
pins three things that were actually broken:

1. ``bootstrap_migrations.py`` and ``verify_migrations.py`` each carried their own
   structure check and they disagreed - bootstrap sorted by filename, verify by
   numeric prefix. With mixed ``NNN_`` and ``YYYYMMDDHHMMSS_`` names those orders
   differ, so verification could bless an order the bootstrapper never used.
   Both now delegate to ``scripts/migration_order.py``.
2. The gap check built ``range(min, max+1)`` across the whole prefix space with
   list membership. ``max`` is a timestamp (~2.0e12), so the structure gate took
   effectively forever. It is now bounded and set-based.
3. Duplicate prefixes must not grow past the measured baseline.

Measured 2027-01-01: 311 files, 50 duplicate prefixes, 0 unnumbered, 0 empty.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = REPO_ROOT / "migrations"
SCRIPTS = REPO_ROOT / "scripts"

#: Legacy duplicate-prefix count. Lower it only by renaming a migration proven
#: unapplied; never raise it.
BASELINE_DUPLICATE_PREFIXES = 50


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


order = _load_module("kdo_migration_order", "migration_order.py")


def _migrations() -> list[Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


# --- the files themselves ---------------------------------------------------


def test_migrations_exist():
    assert _migrations(), "expected migration files under migrations/"


def test_every_migration_starts_with_a_numeric_underscore_prefix():
    offenders = [path.name for path in _migrations() if order.prefix_of(path) is None]
    assert offenders == [], f"migrations without an NNN_ ordering prefix: {offenders[:10]}"


def test_no_migration_is_empty():
    offenders = [
        path.name for path in _migrations() if not path.read_text(encoding="utf-8").strip()
    ]
    assert offenders == [], f"empty migration files: {offenders[:10]}"


def test_duplicate_prefixes_do_not_grow():
    counts = Counter(order.prefix_of(path) for path in _migrations())
    duplicates = sorted(prefix for prefix, count in counts.items() if count > 1)
    assert len(duplicates) <= BASELINE_DUPLICATE_PREFIXES, (
        f"{len(duplicates)} duplicate migration prefixes, baseline is "
        f"{BASELINE_DUPLICATE_PREFIXES}. Give the new migration a prefix nothing "
        f"else uses. Duplicates: {duplicates}"
    )


# --- the ordering rule ------------------------------------------------------


def test_ordered_migrations_is_filename_order():
    """The rule, stated once: filename order is authoritative."""
    files = order.ordered_migrations(MIGRATIONS)
    assert [path.name for path in files] == sorted(path.name for path in _migrations())


def test_ordering_is_stable_across_calls():
    assert order.ordered_migrations(MIGRATIONS) == order.ordered_migrations(MIGRATIONS)


def test_structure_report_completes_over_the_real_directory():
    """Regression: the old gap check ranged over ~2e12 values and never finished."""
    report = order.structure_report(MIGRATIONS)
    assert report.files
    assert len(report.files) == len(_migrations())


def test_duplicate_prefixes_are_reported_not_fatal():
    report = order.structure_report(MIGRATIONS)
    assert report.ok, f"real directory must be structurally valid: {report.errors}"
    assert any("duplicate migration prefixes" in warning for warning in report.warnings)


def test_gaps_are_fatal_only_when_the_caller_says_so(tmp_path):
    (tmp_path / "001_a.sql").write_text("select 1;", encoding="utf-8")
    (tmp_path / "003_c.sql").write_text("select 3;", encoding="utf-8")

    lenient = order.structure_report(tmp_path, strict_gaps=False)
    assert lenient.ok
    assert any("prefix gaps" in warning for warning in lenient.warnings)

    strict = order.structure_report(tmp_path, strict_gaps=True)
    assert not strict.ok
    assert any("prefix gaps" in error for error in strict.errors)


def test_timestamp_prefixes_do_not_trigger_a_contiguity_scan(tmp_path):
    """A timestamp prefix must not make the gap window span trillions of values."""
    (tmp_path / "001_a.sql").write_text("select 1;", encoding="utf-8")
    (tmp_path / "20261222090000_b.sql").write_text("select 2;", encoding="utf-8")
    report = order.structure_report(tmp_path, strict_gaps=True)
    assert report.ok, "a timestamp prefix is not part of the contiguous NNN_ sequence"


def test_unnumbered_migrations_are_an_error(tmp_path):
    (tmp_path / "no_prefix.sql").write_text("select 1;", encoding="utf-8")
    report = order.structure_report(tmp_path)
    assert not report.ok
    assert any("Unnumbered" in error for error in report.errors)


# --- drift guard ------------------------------------------------------------


def _imports_migration_order(script: str) -> bool:
    tree = ast.parse((SCRIPTS / script).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "migration_order":
            return True
    return False


def test_both_migration_scripts_use_the_shared_ordering_rule():
    """Guards against the two copies drifting apart again."""
    for script in ("bootstrap_migrations.py", "verify_migrations.py"):
        assert _imports_migration_order(script), (
            f"{script} does not import migration_order; it must not carry its own sort"
        )
