#!/usr/bin/env python3
"""Validate the machine-readable UDO readiness baseline without external dependencies."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ALLOWED_STATUSES = {
    "VERIFIED IMPLEMENTED",
    "PARTIAL",
    "DESIGN ONLY",
    "MISSING",
    "UNVERIFIED",
}


def _safe_repo_file(root: Path, relative: str, errors: list[str], label: str) -> Path | None:
    if not isinstance(relative, str) or not relative.strip():
        errors.append(f"{label}: path must be a non-empty repository-relative string")
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        errors.append(f"{label}: unsafe repository path {relative!r}")
        return None
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        errors.append(f"{label}: path escapes repository root: {relative!r}")
        return None
    if not resolved.is_file():
        errors.append(f"{label}: referenced file does not exist: {relative}")
        return None
    return resolved


def _validate_test_id(root: Path, test_id: str, errors: list[str], label: str) -> None:
    if not isinstance(test_id, str) or "::" not in test_id:
        errors.append(f"{label}: test id must use path::test_name format")
        return
    path, test_name = test_id.split("::", 1)
    test_file = _safe_repo_file(root, path, errors, label)
    if test_file is not None:
        try:
            source = test_file.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{label}: cannot read {path}: {exc}")
            return
        if test_name not in source:
            errors.append(f"{label}: test name {test_name!r} not found in {path}")


def validate_baseline(root: Path, baseline_path: Path) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot read baseline JSON: {exc}"], {}

    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return ["baseline must be an object with schema_version=1"], {}

    for key in ("audit", "status_definitions", "rollup", "areas", "sub_capabilities", "regressions", "validation_runs"):
        if key not in data:
            errors.append(f"missing required top-level field: {key}")

    definitions = data.get("status_definitions", {})
    if not isinstance(definitions, dict):
        errors.append("status_definitions must be an object")
        definitions = {}
    for status in sorted(ALLOWED_STATUSES):
        if not isinstance(definitions.get(status), str) or not definitions[status].strip():
            errors.append(f"missing definition for status: {status}")
    unknown_definitions = set(definitions) - ALLOWED_STATUSES
    if unknown_definitions:
        errors.append(f"unknown status definitions: {sorted(unknown_definitions)}")

    audit = data.get("audit", {})
    if not isinstance(audit, dict):
        errors.append("audit must be an object")
        audit = {}
    for path in audit.get("source_documents", []):
        _safe_repo_file(root, path, errors, "source document")

    areas = data.get("areas", [])
    if not isinstance(areas, list) or not areas:
        errors.append("areas must be a non-empty list")
        areas = []
    area_ids: set[str] = set()
    area_counts: Counter[str] = Counter()
    for index, area in enumerate(areas):
        label = f"area[{index}]"
        if not isinstance(area, dict):
            errors.append(f"{label}: must be an object")
            continue
        area_id = area.get("id")
        if not isinstance(area_id, str) or not area_id:
            errors.append(f"{label}: missing id")
        elif area_id in area_ids:
            errors.append(f"{label}: duplicate id {area_id}")
        else:
            area_ids.add(area_id)
        status = area.get("status")
        if status not in ALLOWED_STATUSES:
            errors.append(f"{label}: unknown status {status!r}")
        else:
            area_counts[status] += 1

    rollup = data.get("rollup", {})
    if not isinstance(rollup, dict) or rollup.get("unit") != "area":
        errors.append("rollup.unit must be 'area'")
    else:
        expected = rollup.get("expected_counts", {})
        actual = {status: area_counts.get(status, 0) for status in sorted(ALLOWED_STATUSES)}
        normalized_expected = {status: expected.get(status, 0) for status in sorted(ALLOWED_STATUSES)}
        if normalized_expected != actual:
            errors.append(f"area roll-up mismatch: expected {normalized_expected}, actual {actual}")

    capabilities = data.get("sub_capabilities", [])
    if not isinstance(capabilities, list) or not capabilities:
        errors.append("sub_capabilities must be a non-empty list")
        capabilities = []
    capability_ids: set[str] = set()
    for index, item in enumerate(capabilities):
        label = f"sub_capability[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label}: must be an object")
            continue
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            errors.append(f"{label}: missing id")
        elif item_id in capability_ids:
            errors.append(f"{label}: duplicate id {item_id}")
        else:
            capability_ids.add(item_id)
        if item.get("area_id") not in area_ids:
            errors.append(f"{label}: unknown area_id {item.get('area_id')!r}")
        if item.get("status") not in ALLOWED_STATUSES:
            errors.append(f"{label}: unknown status {item.get('status')!r}")
        if not isinstance(item.get("evidence_class"), str) or not item["evidence_class"].strip():
            errors.append(f"{label}: evidence_class is required")
        evidence_paths = item.get("evidence_paths", [])
        if not isinstance(evidence_paths, list):
            errors.append(f"{label}: evidence_paths must be a list")
            evidence_paths = []
        for path in evidence_paths:
            _safe_repo_file(root, path, errors, label)
        missing_note = item.get("missing_evidence_note")
        if not evidence_paths and not (isinstance(missing_note, str) and missing_note.strip()):
            errors.append(f"{label}: requires evidence_paths or an explicit missing_evidence_note")
        for test_id in item.get("test_ids", []):
            _validate_test_id(root, test_id, errors, label)

    regressions = data.get("regressions", [])
    if not isinstance(regressions, list):
        errors.append("regressions must be a list")
        regressions = []
    regression_ids: set[str] = set()
    for index, regression in enumerate(regressions):
        label = f"regression[{index}]"
        if not isinstance(regression, dict):
            errors.append(f"{label}: must be an object")
            continue
        regression_id = regression.get("id")
        if not isinstance(regression_id, str) or not regression_id:
            errors.append(f"{label}: missing id")
        elif regression_id in regression_ids:
            errors.append(f"{label}: duplicate id {regression_id}")
        else:
            regression_ids.add(regression_id)
        if regression.get("status") not in {"FAILING", "FLAKY", "RESOLVED", "BLOCKED"}:
            errors.append(f"{label}: invalid regression status {regression.get('status')!r}")
        if regression.get("area_id") not in area_ids:
            errors.append(f"{label}: unknown area_id {regression.get('area_id')!r}")
        if not isinstance(regression.get("owner_team"), str) or not regression["owner_team"].strip():
            errors.append(f"{label}: owner_team is required")
        _validate_test_id(root, regression.get("test_id"), errors, label)

    validation_runs = data.get("validation_runs", [])
    if not isinstance(validation_runs, list):
        errors.append("validation_runs must be a list")
        validation_runs = []
    run_ids: set[str] = set()
    for index, run in enumerate(validation_runs):
        label = f"validation_run[{index}]"
        if not isinstance(run, dict):
            errors.append(f"{label}: must be an object")
            continue
        run_id = run.get("id")
        if not isinstance(run_id, str) or not run_id:
            errors.append(f"{label}: missing id")
        elif run_id in run_ids:
            errors.append(f"{label}: duplicate id {run_id}")
        else:
            run_ids.add(run_id)
        if not run.get("result") or not run.get("scope"):
            errors.append(f"{label}: result and scope are required")

    summary = {
        "areas": len(areas),
        "area_status_counts": {status: area_counts.get(status, 0) for status in sorted(ALLOWED_STATUSES)},
        "sub_capabilities": len(capabilities),
        "sub_capability_status_counts": dict(Counter(
            item.get("status") for item in capabilities if isinstance(item, dict)
        )),
        "regressions": len(regressions),
        "validation_runs": len(validation_runs),
    }
    return errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--baseline",
        type=Path,
        default=Path("docs/architecture/udo_readiness_baseline.json"),
        help="baseline path relative to --root unless absolute",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    baseline_path = args.baseline if args.baseline.is_absolute() else root / args.baseline
    errors, summary = validate_baseline(root, baseline_path)
    if errors:
        print("UDO readiness baseline: FAILED")
        for error in errors:
            print(f"- {error}")
        return 1
    print("UDO readiness baseline: PASS")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
