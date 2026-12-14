"""Independent verification of KDO System Testing Engine evidence.

The runner writes evidence; this module does not trust the runner's summary.
It re-reads the persisted chain, recomputes every digest, checks the binding
fields (run, test, component, environment, identity, version, time), checks
coverage, and only then returns an outcome.

Outcomes are exactly: ``PASS``, ``FAIL``, ``UNCERTAIN``, ``NOT_TESTED``,
``INSUFFICIENT_EVIDENCE``, ``BLOCKED``. Certification fails closed unless the
outcome is ``PASS``.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from services.kdo_system_testing_engine import (
    CATALOG_VERSION,
    CERTIFICATION_DIGEST_EXCLUDED,
    ENGINE_VERSION,
    KdoSystemTestingEngine,
    TestingPrincipal,
)
from services.kdo_system_testing_registry import (
    BLOCKED,
    FAILED,
    INSUFFICIENT_EVIDENCE,
    NOT_TESTED,
    PASSED,
    UNCERTAIN,
    VALID_OUTCOMES,
)

DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 3600
CERTIFICATION_MAX_AGE_SECONDS = 24 * 3600
REQUIRED_BINDING_FIELDS = (
    "component",
    "environment",
    "actor_id",
    "engine_version",
    "catalog_version",
    "recorded_at",
)


class EvidenceVerificationError(RuntimeError):
    """The verifier could not complete its own work."""


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _max_age_from_env() -> int:
    raw = os.getenv("KDO_SYSTEM_TESTING_EVIDENCE_MAX_AGE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_MAX_AGE_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_AGE_SECONDS
    return value if value > 0 else DEFAULT_MAX_AGE_SECONDS


class EvidenceVerifier:
    """Independent verifier over the engine's immutable evidence chain."""

    def __init__(self, engine: KdoSystemTestingEngine) -> None:
        if engine is None:
            raise EvidenceVerificationError("engine_required")
        self.engine = engine

    # ------------------------------------------------------------------
    # Run verification
    # ------------------------------------------------------------------

    def verify_run(
        self,
        principal: TestingPrincipal,
        run_id: str,
        *,
        max_age_seconds: int | None = None,
        required_tests: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        principal = self.engine._require_scope(principal, "kdo.testing.read")
        max_age = max_age_seconds if max_age_seconds is not None else _max_age_from_env()
        reasons: list[str] = []
        checks: dict[str, Any] = {}

        run_found = True
        try:
            run = self.engine.get_run(principal, run_id)
        except Exception as exc:
            from services.kdo_system_testing_engine import SystemTestingNotFound

            if not isinstance(exc, SystemTestingNotFound):
                raise
            # Certification manifests append evidence directly and do not
            # create a queue row. Verify the evidence without trusting a run row.
            run_found = False
            run = {"run_id": run_id, "status": "succeeded", "request": {}}
        chain = self.engine.evidence.verify_chain(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        records = self.engine.list_evidence(principal, run_id=run_id, limit=1000)
        checks["chain"] = chain
        if not chain["valid"]:
            return self._result(
                FAILED,
                ["evidence_chain_invalid"],
                run=run,
                checks=checks,
                records=records,
            )

        results: dict[str, dict[str, Any]] = {}
        duplicates: list[str] = []
        event_types: list[str] = []
        for record in records:
            event_types.append(str(record["event_type"]))
            if record["event_type"] != "test_result":
                continue
            payload = record.get("payload") or {}
            test_id = str(payload.get("test_id") or "")
            if not test_id:
                reasons.append("test_result_missing_test_id")
                continue
            if test_id in results:
                duplicates.append(test_id)
            results[test_id] = {"record": record, "payload": payload}
        checks["event_types"] = event_types
        checks["duplicate_results"] = sorted(set(duplicates))
        if duplicates:
            reasons.append("duplicate_test_result_evidence")

        if not records:
            return self._result(
                NOT_TESTED,
                ["no_evidence_for_run"],
                run=run,
                checks=checks,
                records=records,
            )

        checks["evidence_only_run"] = not run_found
        expected = (
            self._expected_tests(run, required_tests)
            if run_found
            else sorted(results)
        )
        missing = sorted(test_id for test_id in expected if test_id not in results)
        unexpected = sorted(test_id for test_id in results if expected and test_id not in expected)
        checks["expected_tests"] = expected
        checks["missing_tests"] = missing
        checks["unexpected_tests"] = unexpected
        if missing:
            reasons.append("required_test_evidence_missing")
        if unexpected:
            reasons.append("unexpected_test_evidence")

        binding_errors: list[str] = []
        failed_tests: list[str] = []
        non_pass_tests: list[dict[str, str]] = []
        for test_id, item in sorted(results.items()):
            payload = item["payload"]
            for field in REQUIRED_BINDING_FIELDS:
                if not payload.get(field):
                    binding_errors.append(f"{test_id}:{field}_missing")
            if payload.get("environment") != self.engine.environment:
                binding_errors.append(f"{test_id}:environment_mismatch")
            if payload.get("engine_version") != ENGINE_VERSION:
                reasons.append("engine_version_mismatch")
            if payload.get("catalog_version") != CATALOG_VERSION:
                reasons.append("catalog_version_mismatch")
            status = str(payload.get("status") or "")
            if status not in VALID_OUTCOMES:
                binding_errors.append(f"{test_id}:invalid_status")
            if status == FAILED:
                failed_tests.append(test_id)
            elif status != PASSED:
                non_pass_tests.append({"test_id": test_id, "status": status})
        checks["binding_errors"] = sorted(set(binding_errors))
        checks["failed_tests"] = failed_tests
        checks["non_pass_tests"] = non_pass_tests
        if binding_errors:
            reasons.append("evidence_binding_incomplete")

        if "run_enqueued" not in event_types and "certification_started" not in event_types:
            reasons.append("run_start_evidence_missing")
        if "run_completed" not in event_types and "certification_completed" not in event_types:
            reasons.append("run_completion_evidence_missing")

        actor = str((run.get("request") or {}).get("actor_id") or "")
        if not actor and not run_found and results:
            actor = str(
                next(iter(results.values()))["payload"].get("actor_id") or ""
            )
        if not actor:
            reasons.append("run_actor_missing")
        else:
            mismatched_actors = [
                test_id
                for test_id, item in results.items()
                if str(item["payload"].get("actor_id") or "") != actor
            ]
            checks["actor_mismatches"] = sorted(mismatched_actors)
            if mismatched_actors:
                reasons.append("evidence_identity_mismatch")

        status = str(run.get("status") or "")
        all_passed = bool(results) and not failed_tests and not non_pass_tests
        checks["run_status"] = status
        if run_found and status == "succeeded" and not all_passed:
            reasons.append("runner_verifier_disagreement")
        if status in {"failed", "dead_letter"} and all_passed:
            reasons.append("runner_verifier_disagreement")
        if status in {"pending", "retry_due"}:
            return self._result(
                NOT_TESTED,
                reasons + ["run_not_terminal"],
                run=run,
                checks=checks,
                records=records,
            )
        if status == "running":
            return self._result(
                UNCERTAIN,
                reasons + ["run_in_progress"],
                run=run,
                checks=checks,
                records=records,
            )

        freshness = self._freshness(records, max_age)
        checks["freshness"] = freshness
        if not freshness["fresh"]:
            reasons.append("evidence_stale")

        outcome = self._decide(
            failed=bool(failed_tests),
            insufficient=bool(missing or binding_errors or not results),
            uncertain=any(
                reason in reasons
                for reason in (
                    "engine_version_mismatch",
                    "catalog_version_mismatch",
                    "runner_verifier_disagreement",
                )
            ),
            not_tested=not results,
            reasons=reasons,
        )
        return self._result(
            outcome,
            reasons,
            run=run,
            checks=checks,
            records=records,
            binding={
                "tenant_id": principal.tenant_id,
                "workspace_id": principal.workspace_id,
                "run_id": run_id,
                "actor_id": actor,
                "environment": self.engine.environment,
                "engine_version": ENGINE_VERSION,
                "catalog_version": CATALOG_VERSION,
            },
        )

    # ------------------------------------------------------------------
    # Certification verification
    # ------------------------------------------------------------------

    def verify_certification(
        self,
        principal: TestingPrincipal,
        manifest: Mapping[str, Any],
        *,
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        principal = self.engine._require_scope(principal, "kdo.testing.read")
        max_age = (
            max_age_seconds
            if max_age_seconds is not None
            else min(_max_age_from_env(), CERTIFICATION_MAX_AGE_SECONDS)
        )
        reasons: list[str] = []
        checks: dict[str, Any] = {}

        if not isinstance(manifest, Mapping):
            return self._result(FAILED, ["manifest_not_an_object"], checks=checks)

        digest = str(manifest.get("certification_digest") or "")
        recomputed = KdoSystemTestingEngine.digest(
            {
                key: value
                for key, value in manifest.items()
                if key not in CERTIFICATION_DIGEST_EXCLUDED
            }
        )
        checks["digest"] = {"provided": digest, "recomputed": recomputed}
        if not digest or digest != recomputed:
            reasons.append("certification_digest_mismatch")

        if manifest.get("authority") != "none":
            reasons.append("certification_claims_execution_authority")
        if manifest.get("can_execute") or manifest.get("can_authorize"):
            reasons.append("certification_claims_execution_authority")
        if manifest.get("production_mutations"):
            reasons.append("certification_claims_production_mutation")

        if manifest.get("engine_version") != ENGINE_VERSION:
            reasons.append("engine_version_mismatch")
        if manifest.get("catalog_version") != CATALOG_VERSION:
            reasons.append("catalog_version_mismatch")

        evidence = manifest.get("evidence_record") or {}
        evidence_id = str(evidence.get("evidence_id") or "")
        record_hash = str(evidence.get("record_hash") or "")
        checks["evidence_record"] = {"evidence_id": evidence_id, "record_hash": record_hash}
        if not evidence_id or not record_hash:
            reasons.append("certification_evidence_record_missing")
        else:
            try:
                record = self.engine.get_evidence(principal, evidence_id)
            except Exception:
                reasons.append("certification_evidence_record_absent")
                record = None
            if record is not None:
                checks["evidence_record"]["persisted_hash"] = record["record_hash"]
                if record["record_hash"] != record_hash:
                    reasons.append("certification_evidence_record_hash_mismatch")
                if record["event_type"] != "certification_completed":
                    reasons.append("certification_evidence_type_mismatch")
                payload = record.get("payload") or {}
                if bool(payload.get("certified")) != bool(manifest.get("certified")):
                    reasons.append("runner_verifier_disagreement")

        chain = self.engine.evidence.verify_chain(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )
        checks["chain"] = chain
        if not chain["valid"]:
            reasons.append("evidence_chain_invalid")

        results = manifest.get("results") or []
        if not isinstance(results, list) or not results:
            reasons.append("certification_results_missing")
            results = []
        non_pass = [
            str(result.get("test_id"))
            for result in results
            if str(result.get("status")) != PASSED
        ]
        checks["non_pass_results"] = non_pass
        if non_pass:
            reasons.append("certification_contains_non_pass_results")

        coverage = manifest.get("coverage") or {}
        checks["coverage"] = coverage
        if coverage.get("complete") is not True:
            reasons.append("certification_coverage_incomplete")
        if coverage.get("skipped_required"):
            reasons.append("certification_skipped_required_tests")

        outcomes = manifest.get("outcomes") or {}
        for outcome in (NOT_TESTED, INSUFFICIENT_EVIDENCE, BLOCKED, UNCERTAIN, FAILED):
            if int(outcomes.get(outcome, 0) or 0) > 0:
                reasons.append(f"certification_contains_{outcome}")

        if manifest.get("certified") is not True:
            reasons.append("manifest_not_certified")

        records = self.engine.list_evidence(
            principal,
            run_id=str((manifest.get("evidence") or {}).get("run_id") or "") or None,
            limit=1000,
        )
        freshness = self._freshness(records or [manifest], max_age, field="generated_at")
        checks["freshness"] = freshness
        if not freshness["fresh"]:
            reasons.append("certification_stale")

        if "certification_digest_mismatch" in reasons or "evidence_chain_invalid" in reasons:
            outcome = FAILED
        elif reasons:
            outcome = INSUFFICIENT_EVIDENCE
        else:
            outcome = PASSED
        return self._result(
            outcome,
            sorted(set(reasons)),
            checks=checks,
            binding={
                "tenant_id": principal.tenant_id,
                "workspace_id": principal.workspace_id,
                "environment": self.engine.environment,
                "engine_version": ENGINE_VERSION,
                "catalog_version": CATALOG_VERSION,
            },
        )

    def certification_gate(
        self,
        principal: TestingPrincipal,
        manifest: Mapping[str, Any],
        *,
        max_age_seconds: int | None = None,
    ) -> dict[str, Any]:
        verification = self.verify_certification(
            principal, manifest, max_age_seconds=max_age_seconds
        )
        return {
            "allowed": verification["outcome"] == PASSED,
            "outcome": verification["outcome"],
            "fail_closed": True,
            "reasons": verification["reasons"],
            "verification": verification,
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _expected_tests(
        run: Mapping[str, Any], required_tests: Iterable[str] | None
    ) -> list[str]:
        if required_tests is not None:
            return sorted({str(item) for item in required_tests if str(item).strip()})
        request = run.get("request") or {}
        return sorted({str(item) for item in (request.get("test_ids") or []) if str(item)})

    @staticmethod
    def _freshness(
        records: Iterable[Mapping[str, Any]],
        max_age_seconds: int,
        *,
        field: str = "created_at",
    ) -> dict[str, Any]:
        timestamps = []
        for record in records:
            parsed = _parse_time(record.get(field) or record.get("created_at"))
            if parsed is not None:
                timestamps.append(parsed)
        if not timestamps:
            return {
                "fresh": False,
                "reason": "no_timestamp",
                "max_age_seconds": max_age_seconds,
            }
        newest = max(timestamps)
        age = (datetime.now(timezone.utc) - newest).total_seconds()
        return {
            "fresh": age <= max_age_seconds,
            "age_seconds": int(age),
            "max_age_seconds": max_age_seconds,
            "newest": newest.isoformat(),
        }

    @staticmethod
    def _decide(
        *,
        failed: bool,
        insufficient: bool,
        uncertain: bool,
        not_tested: bool,
        reasons: list[str],
    ) -> str:
        if failed:
            return FAILED
        if insufficient:
            return INSUFFICIENT_EVIDENCE
        if uncertain:
            return UNCERTAIN
        if not_tested:
            return NOT_TESTED
        if reasons:
            return UNCERTAIN
        return PASSED

    @staticmethod
    def _result(
        outcome: str,
        reasons: Iterable[str],
        *,
        run: Mapping[str, Any] | None = None,
        checks: Mapping[str, Any] | None = None,
        records: Iterable[Mapping[str, Any]] | None = None,
        binding: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if outcome not in VALID_OUTCOMES:
            raise EvidenceVerificationError(f"invalid_outcome:{outcome}")
        record_list = list(records or [])
        return {
            "outcome": outcome,
            "passed": outcome == PASSED,
            "reasons": sorted(set(str(reason) for reason in reasons)),
            "run": dict(run) if run is not None else None,
            "checks": dict(checks or {}),
            "binding": dict(binding or {}),
            "evidence": {
                "records": len(record_list),
                "head": (
                    record_list[-1].get("record_hash") if record_list else None
                ),
            },
            "verifier": "independent_evidence_verifier",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


def verify_manifest_without_engine(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Offline digest/authority check usable before an engine is available."""
    digest = str(manifest.get("certification_digest") or "")
    recomputed = KdoSystemTestingEngine.digest(
        {
            key: value
            for key, value in manifest.items()
            if key not in CERTIFICATION_DIGEST_EXCLUDED
        }
    )
    reasons = []
    if not digest or digest != recomputed:
        reasons.append("certification_digest_mismatch")
    if manifest.get("authority") != "none":
        reasons.append("certification_claims_execution_authority")
    return {
        "outcome": FAILED if reasons else PASSED,
        "reasons": reasons,
        "digest_matches": digest == recomputed,
    }
