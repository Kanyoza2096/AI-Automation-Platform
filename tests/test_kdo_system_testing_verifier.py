from __future__ import annotations

import copy

from services.kdo_system_testing_engine import KdoSystemTestingEngine, TestingPrincipal
from services.kdo_system_testing_verifier import (
    EvidenceVerifier,
    verify_manifest_without_engine,
)


def _principal() -> TestingPrincipal:
    return TestingPrincipal(
        tenant_id="verify-tenant",
        workspace_id="verify-ws",
        actor_id="verify-operator",
        role="operator",
    )


def _engine(tmp_path) -> KdoSystemTestingEngine:
    return KdoSystemTestingEngine(
        db_path=str(tmp_path / "verify.db"),
        environment="staging",
        allow_mutation=False,
        sandbox_root=str(tmp_path / "sandbox"),
    )


def test_run_evidence_verifies_independently(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.execute_run(principal, run["run_id"])
    result = EvidenceVerifier(engine).verify_run(principal, run["run_id"])
    assert result["outcome"] == "passed"
    assert result["reasons"] == []
    engine.close()


def test_missing_evidence_is_not_tested(tmp_path):
    engine = _engine(tmp_path)
    result = EvidenceVerifier(engine).verify_run(_principal(), "kdorun-missing")
    assert result["outcome"] == "not_tested"
    assert "no_evidence_for_run" in result["reasons"]
    engine.close()


def test_required_test_missing_is_insufficient_evidence(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.execute_run(principal, run["run_id"])
    result = EvidenceVerifier(engine).verify_run(
        principal,
        run["run_id"],
        required_tests=["catalog.uniqueness", "not.in.catalog"],
    )
    assert result["outcome"] == "insufficient_evidence"
    assert "required_test_evidence_missing" in result["reasons"]
    engine.close()


def test_stale_evidence_is_not_pass(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.execute_run(principal, run["run_id"])
    result = EvidenceVerifier(engine).verify_run(
        principal, run["run_id"], max_age_seconds=-1
    )
    assert result["outcome"] != "passed"
    assert "evidence_stale" in result["reasons"]
    engine.close()


def test_runner_verifier_disagreement_is_not_pass(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="forger",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    engine.queue.complete(
        run["run_id"],
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="forger",
        result={"passed": True, "forged": True},
    )
    result = EvidenceVerifier(engine).verify_run(principal, run["run_id"])
    assert result["outcome"] == "insufficient_evidence"
    assert "runner_verifier_disagreement" in result["reasons"]
    engine.close()


def test_certification_gate_accepts_real_manifest(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    manifest = engine.certify(principal)
    gate = EvidenceVerifier(engine).certification_gate(principal, manifest)
    assert gate["allowed"] is True
    assert gate["outcome"] == "passed"
    engine.close()


def test_tampered_manifest_digest_fails_closed(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    manifest = engine.certify(principal)
    tampered = copy.deepcopy(manifest)
    tampered["passed"] = tampered["passed"] + 1
    offline = verify_manifest_without_engine(tampered)
    assert offline["outcome"] == "failed"
    assert "certification_digest_mismatch" in offline["reasons"]
    gate = EvidenceVerifier(engine).certification_gate(principal, tampered)
    assert gate["allowed"] is False
    assert gate["outcome"] == "failed"
    engine.close()


def test_authority_claiming_manifest_fails_closed(tmp_path):
    engine = _engine(tmp_path)
    principal = _principal()
    manifest = engine.certify(principal)
    manifest["authority"] = "execute"
    offline = verify_manifest_without_engine(manifest)
    assert offline["outcome"] == "failed"
    assert "certification_claims_execution_authority" in offline["reasons"]
    gate = EvidenceVerifier(engine).certification_gate(principal, manifest)
    assert gate["allowed"] is False
    engine.close()


def test_director_advisory_is_verified_and_has_no_authority(tmp_path):
    from services.kdo_system_testing_director import safe_build_advisory

    engine = _engine(tmp_path)
    principal = _principal()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    engine.execute_run(principal, run["run_id"])
    advisory = safe_build_advisory(engine, principal, run_id=run["run_id"])
    assert advisory["outcome"] == "passed"
    assert advisory["source"] == "run_evidence"
    assert advisory["authority"] == "none"
    assert advisory["advisory_only"] is True
    assert advisory["can_execute"] is False
    assert advisory["can_authorize"] is False
    assert advisory["can_call_provider"] is False
    assert advisory["can_change_production_flags"] is False
    engine.close()
