from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = REPO_ROOT / "scripts" / "validate_udo_readiness_baseline.py"


def _minimal_baseline() -> dict:
    return {
        "schema_version": 1,
        "audit": {"source_documents": ["docs/source.md"]},
        "status_definitions": {
            "VERIFIED IMPLEMENTED": "verified",
            "PARTIAL": "partial",
            "DESIGN ONLY": "design",
            "MISSING": "missing",
            "UNVERIFIED": "unverified",
        },
        "rollup": {
            "unit": "area",
            "expected_counts": {
                "VERIFIED IMPLEMENTED": 0,
                "PARTIAL": 1,
                "DESIGN ONLY": 0,
                "MISSING": 0,
                "UNVERIFIED": 0,
            },
        },
        "areas": [{"id": "A", "name": "Example", "status": "PARTIAL"}],
        "sub_capabilities": [{
            "id": "A-01",
            "area_id": "A",
            "name": "Example capability",
            "status": "MISSING",
            "evidence_class": "repository_source_review",
            "evidence_paths": ["src/example.py"],
            "missing_evidence_note": "No implementation found in this fixture.",
        }],
        "regressions": [],
        "validation_runs": [],
    }


def _run(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(VALIDATOR), "--root", str(root)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_checked_in_udo_readiness_baseline_passes() -> None:
    result = _run(REPO_ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "UDO readiness baseline: PASS" in result.stdout
    assert '"areas": 10' in result.stdout
    assert '"sub_capabilities": 15' in result.stdout


def test_validator_rejects_unknown_sub_capability_status(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "docs" / "source.md").write_text("# Source\n", encoding="utf-8")
    (tmp_path / "src" / "example.py").write_text("VALUE = 1\n", encoding="utf-8")
    baseline = _minimal_baseline()
    baseline["sub_capabilities"][0]["status"] = "ALMOST_READY"
    target = tmp_path / "docs" / "architecture"
    target.mkdir()
    (target / "udo_readiness_baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "unknown status 'ALMOST_READY'" in result.stdout


def test_validator_rejects_broken_repository_path(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "source.md").write_text("# Source\n", encoding="utf-8")
    baseline = _minimal_baseline()
    baseline["sub_capabilities"][0]["evidence_paths"] = ["src/does_not_exist.py"]
    target = tmp_path / "docs" / "architecture"
    target.mkdir()
    (target / "udo_readiness_baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "referenced file does not exist: src/does_not_exist.py" in result.stdout


def test_validator_rejects_regression_without_existing_test_id(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "docs" / "source.md").write_text("# Source\n", encoding="utf-8")
    (tmp_path / "src" / "example.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_example.py").write_text("def test_actual_name():\n    assert True\n", encoding="utf-8")
    baseline = _minimal_baseline()
    baseline["regressions"] = [{
        "id": "REG-001",
        "test_id": "tests/test_example.py::test_missing_name",
        "area_id": "A",
        "status": "FAILING",
        "owner_team": "Example maintainers",
    }]
    target = tmp_path / "docs" / "architecture"
    target.mkdir()
    (target / "udo_readiness_baseline.json").write_text(json.dumps(baseline), encoding="utf-8")
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "test name 'test_missing_name' not found" in result.stdout
