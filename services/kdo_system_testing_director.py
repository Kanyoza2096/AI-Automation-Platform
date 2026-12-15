"""Director advisory over independently verified system-testing evidence.

The Director may read findings and recommend follow-up, but this module never
executes a repair, calls a provider, changes a flag or mutates production. The
returned payload always carries ``authority: none`` and ``can_execute: false``.
"""
from __future__ import annotations

from typing import Any, Mapping

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    SystemTestingError,
    SystemTestingNotFound,
    TestingPrincipal,
)
from services.kdo_system_testing_verifier import EvidenceVerifier

SCHEMA = "KdoSystemTestingDirectorAdvisory/v1"

_SEVERITY_BY_OUTCOME = {
    "failed": "high",
    "uncertain": "medium",
    "insufficient_evidence": "medium",
    "not_tested": "low",
    "blocked": "high",
}


def build_advisory(
    engine: KdoSystemTestingEngine,
    principal: TestingPrincipal,
    *,
    run_id: str | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    verifier = EvidenceVerifier(engine)
    if manifest is not None:
        gate = verifier.certification_gate(principal, manifest)
        verification = gate["verification"]
        outcome = gate["outcome"]
        binding = verification.get("binding") or {}
        source = "certification_manifest"
    else:
        if not run_id:
            runs = engine.list_runs(principal, limit=1)
            if not runs:
                raise SystemTestingNotFound("no_runs_available")
            run_id = runs[0]["run_id"]
        verification = verifier.verify_run(principal, run_id)
        outcome = verification["outcome"]
        binding = verification.get("binding") or {}
        source = "run_evidence"

    findings: list[dict[str, Any]] = []
    recommendations: list[str] = []
    checks = verification.get("checks") or {}
    for test_id in checks.get("failed_tests") or []:
        findings.append(
            {
                "test_id": test_id,
                "outcome": "failed",
                "severity": "high",
                "recommendation": "inspect the failed test evidence before any change",
            }
        )
    for item in checks.get("non_pass_tests") or []:
        findings.append(
            {
                "test_id": item.get("test_id"),
                "outcome": item.get("status"),
                "severity": _SEVERITY_BY_OUTCOME.get(str(item.get("status")), "medium"),
                "recommendation": "collect missing or fresh evidence; do not treat as a pass",
            }
        )
    for reason in verification.get("reasons") or []:
        if reason in {"evidence_stale", "required_test_evidence_missing"}:
            recommendations.append(f"resolve_{reason}")
        elif reason in {"evidence_chain_invalid", "duplicate_test_result_evidence"}:
            recommendations.append("quarantine_evidence_and_recollect")
        elif reason == "runner_verifier_disagreement":
            recommendations.append("do_not_trust_runner_summary")
    if outcome == "passed":
        recommendations.append("evidence_verified_no_action_required")

    return {
        "schema": SCHEMA,
        "source": source,
        "run_id": run_id,
        "outcome": outcome,
        "findings": findings,
        "recommendations": sorted(set(recommendations)),
        "evidence_binding": binding,
        "verification": verification,
        "authority": "none",
        "advisory_only": True,
        "can_authorize": False,
        "can_execute": False,
        "can_call_provider": False,
        "can_change_production_flags": False,
        "note": (
            "Intelligence is not execution authority. This advisory is derived "
            "from verified evidence only and cannot repair or mutate anything."
        ),
    }


def safe_build_advisory(
    engine: KdoSystemTestingEngine,
    principal: TestingPrincipal,
    *,
    run_id: str | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        return build_advisory(engine, principal, run_id=run_id, manifest=manifest)
    except SystemTestingError:
        raise
    except Exception as exc:  # verifier errors are never a pass
        return {
            "schema": SCHEMA,
            "source": "verification_error",
            "run_id": run_id,
            "outcome": "blocked",
            "findings": [],
            "recommendations": ["recollect_evidence"],
            "evidence_binding": {},
            "verification": {"outcome": "blocked", "reasons": ["verifier_error"]},
            "authority": "none",
            "advisory_only": True,
            "can_authorize": False,
            "can_execute": False,
            "can_call_provider": False,
            "can_change_production_flags": False,
            "error": type(exc).__name__,
        }
