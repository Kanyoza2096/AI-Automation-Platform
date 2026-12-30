"""The Council package is gone and nothing reintroduces a second authority.

These tests replaced the Council convergence suite. They pin the post-retirement
shape: one Director governance plane, no ``council`` import anywhere in runtime
code, and the legacy plugin facades stay deleted.
"""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

RUNTIME_DIRS = ("services", "core", "organism", "routes", "scheduler", "workflows", "domain")


def test_council_package_is_removed():
    assert not (ROOT / "council").exists()


def test_legacy_council_facades_stay_removed():
    assert not (ROOT / "plugins" / "council").exists()
    assert not (ROOT / "organism" / "council").exists()


def test_no_runtime_module_imports_council():
    offenders = []
    for directory in RUNTIME_DIRS:
        for path in (ROOT / directory).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(errors="ignore")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith(("import council", "from council")):
                    offenders.append(f"{path.relative_to(ROOT)}: {stripped}")
    assert offenders == []


def test_director_governance_is_the_only_deliberation_authority():
    spec = importlib.util.find_spec("services.director.deliberation")
    assert spec is not None
    from services.director.deliberation import (
        DirectorGovernance,
        get_director_governance,
    )

    governance = get_director_governance()
    assert isinstance(governance, DirectorGovernance)
    assert governance.get_status()["execution_authority_granted"] is False


def test_condition_engine_binds_director_governance():
    source = (ROOT / "lifecycle.py").read_text()
    assert "bind_condition_engine_with_director_governance" in source
    assert "bind_condition_engine_with_council" not in source
