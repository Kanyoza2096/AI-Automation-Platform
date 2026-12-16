"""Director adapter for the native KDO System Testing Engine.

The adapter runs only the read-only whole-KDO suite. Queue/evidence ledger writes
are internal records; the adapter cannot request staging mutation or external
actions. A trusted principal factory is mandatory and must return a workspace-
bound operator service principal.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from .contracts import EngineContribution, MissionTaskContext
from services.kdo_system_testing_engine import (
    MODE_READ_ONLY,
    MUTATE_SCOPE,
    SUITE_WHOLE,
    SystemTestingConflict,
    SystemTestingError,
    TestingPrincipal,
)


class KdoSystemTestingMissionAdapter:
    """Execute a workspace-scoped read-only KDO suite and return journalable refs."""

    engine_id = "kdo_system_testing"
    scope_type = "workspace"
    capabilities = frozenset({"system.verify.read_only"})
    max_concurrency = 1
    timeout_seconds = 300.0
    _EVIDENCE_PREFIX = "kdo.testing.evidence:"

    def __init__(
        self,
        *,
        engine: Any,
        principal_factory: Callable[[MissionTaskContext], Any],
    ) -> None:
        if engine is None:
            raise ValueError("system_testing_engine_required")
        if not callable(principal_factory):
            raise ValueError("system_testing_principal_factory_required")
        self._engine = engine
        self._principal_factory = principal_factory

    @staticmethod
    def _identity(context: MissionTaskContext) -> tuple[str, str]:
        if context.scope_type != "workspace" or not str(context.workspace_id or "").strip():
            raise ValueError("system_testing_requires_workspace_scope")
        if context.capability != "system.verify.read_only":
            raise ValueError("system_testing_capability_mismatch")
        attempt_id = str(context.attempt_id or "").strip()
        if not attempt_id:
            raise ValueError("system_testing_attempt_identity_required")
        material = "|".join(
            (context.workspace_id, context.mission_id, context.task_id, attempt_id, SUITE_WHOLE)
        )
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
        return f"director-system-testing:{digest}", f"director-system-testing-{digest[:16]}"

    def _run_sync(
        self,
        *,
        principal: TestingPrincipal,
        context: MissionTaskContext,
        idempotency_key: str,
        worker_id: str,
    ) -> Mapping[str, Any]:
        queued = self._engine.enqueue_run(
            principal,
            mode=MODE_READ_ONLY,
            suite=SUITE_WHOLE,
            idempotency_key=idempotency_key,
            max_attempts=1,
            mission_id=context.mission_id,
            task_id=context.task_id,
        )
        run = queued.get("run") if isinstance(queued, Mapping) else None
        if not isinstance(run, Mapping):
            raise SystemTestingError("system_testing_enqueue_result_invalid")
        run_id = str(run.get("run_id") or "").strip()
        if not run_id:
            raise SystemTestingError("system_testing_run_identity_missing")

        status = str(run.get("status") or "").strip().lower()
        if status in {"succeeded", "failed", "cancelled", "dead_letter"}:
            result = run.get("result")
            if not isinstance(result, Mapping):
                raise SystemTestingConflict("terminal_system_testing_run_result_missing")
            return result
        if status not in {"pending", "retry_due"}:
            # Never take over another worker's live lease or replay its execution.
            raise SystemTestingConflict("system_testing_run_not_claimable")

        result = self._engine.execute_run(
            principal,
            run_id,
            worker_id=worker_id,
        )
        if not isinstance(result, Mapping):
            raise SystemTestingError("system_testing_execution_result_invalid")
        return result

    async def invoke(self, context: MissionTaskContext) -> EngineContribution:
        started = datetime.now(timezone.utc)
        idempotency_key, worker_id = self._identity(context)
        principal = self._principal_factory(context)
        if inspect.isawaitable(principal):
            principal = await principal
        if not isinstance(principal, TestingPrincipal):
            raise ValueError("trusted_system_testing_principal_required")
        # The injected factory is the trust boundary: it must resolve the
        # workspace through the canonical tenant registry and issue a service
        # principal from that authoritative binding. Reject incomplete identity
        # rather than deriving tenant_id from workspace_id or task input.
        if not str(principal.tenant_id or "").strip() or not str(principal.actor_id or "").strip():
            raise ValueError("system_testing_principal_identity_incomplete")
        if principal.workspace_id != context.workspace_id:
            raise ValueError("system_testing_principal_workspace_mismatch")
        if principal.role != "operator" or set(principal.scopes) != {MUTATE_SCOPE}:
            raise ValueError("system_testing_internal_queue_scope_required")

        result = await asyncio.to_thread(
            self._run_sync,
            principal=principal,
            context=context,
            idempotency_key=idempotency_key,
            worker_id=worker_id,
        )
        run_status = str(result.get("run_status") or "").strip().lower()
        if run_status not in {"succeeded", "failed", "cancelled"}:
            raise SystemTestingError("system_testing_terminal_status_invalid")

        raw_refs = result.get("evidence_refs") or []
        if not isinstance(raw_refs, (list, tuple)) or len(raw_refs) > 50:
            raise SystemTestingError("system_testing_evidence_refs_invalid")
        evidence: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_refs:
            if not isinstance(item, Mapping):
                raise SystemTestingError("system_testing_evidence_ref_invalid")
            ref = str(item.get("ref") or "").strip()
            if (
                not ref.startswith(self._EVIDENCE_PREFIX)
                or not ref[len(self._EVIDENCE_PREFIX):]
                or len(ref) > 200
                or any(character.isspace() for character in ref)
                or ref in seen
            ):
                raise SystemTestingError("system_testing_evidence_ref_invalid")
            evidence.append({"ref": ref})
            seen.add(ref)

        results = result.get("results") or []
        if not isinstance(results, (list, tuple)):
            raise SystemTestingError("system_testing_results_invalid")
        failures = [
            item for item in results
            if isinstance(item, Mapping)
            and str(item.get("status") or item.get("outcome") or "").lower() != "passed"
        ]
        total = int(result.get("total") or len(results))
        failed = int(result.get("failed") or len(failures))
        passed = run_status == "succeeded" and failed == 0
        summary = (
            f"Read-only whole-KDO test suite finished: {total} checks, "
            f"{failed} unsuccessful. "
            f"Suite outcome: {'PASS' if passed else 'FAIL'}."
        )
        findings = [
            f"{str(item.get('test_id') or 'unknown_test')}: "
            f"{str(item.get('detail') or item.get('status') or 'failed')[:300]}"
            for item in failures[:12]
        ]
        if not evidence:
            raise SystemTestingError("system_testing_completed_without_evidence_refs")

        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed" if run_status in {"succeeded", "failed"} else "failed",
            summary=summary,
            findings=findings,
            evidence=evidence,
            limitations=[
                "Read-only suite only; no staging mutation or external actions were invoked."
            ],
            source_metadata={
                "suite": SUITE_WHOLE,
                "mode": MODE_READ_ONLY,
                "run_id": str(result.get("run_id") or ""),
                "run_status": run_status,
                "total": total,
                "failed": failed,
                "passed": passed,
                "idempotency_key_sha256": hashlib.sha256(
                    idempotency_key.encode("utf-8")
                ).hexdigest(),
            },
            correlation_id=context.correlation_id,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            authority="none",
            side_effect_class="internal_record",
        )
