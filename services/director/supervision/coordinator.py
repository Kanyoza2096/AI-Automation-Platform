"""Bounded, advisory-only supervision cycle orchestration.

Receives an already-collected evidence batch. It does not fetch providers,
schedule tasks, admit missions, or dispatch workers.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Sequence

from .contracts import (
    AssessmentStatus, CycleStatus, ObservationReceipt, SupervisoryAssessment,
    SupervisoryCheckpoint, SupervisoryCycle, SupervisorIdentity,
    evidence_set_digest,
)
from .store import PersistentSupervisorStore


class PersistentSupervisionCoordinator:
    def __init__(self, store: PersistentSupervisorStore) -> None:
        self._store = store

    @staticmethod
    def _fingerprint(
        identity: SupervisorIdentity,
        receipts: Sequence[ObservationReceipt],
        status: AssessmentStatus,
        reason_codes: Sequence[str],
        unknowns: Sequence[str],
        disagreements: Sequence[str],
        recommendation_refs: Sequence[str],
        source_cursors: dict[str, str] | None,
    ) -> str:
        receipt_facts = [
            {
                "observation_id": receipt.observation_id,
                "cycle_id": receipt.cycle_id,
                "scope_type": receipt.scope.scope_type.value,
                "scope_id": receipt.scope.scope_id,
                "source_scope_type": receipt.source_scope.scope_type.value,
                "source_scope_id": receipt.source_scope.scope_id,
                "producer_id": receipt.producer_id,
                "contract_name": receipt.contract_name,
                "source_version": receipt.source_version,
                "observed_at": receipt.observed_at.isoformat(),
                "disposition": receipt.disposition.value,
                "evidence_ref": receipt.evidence_ref,
                "correlation_id": receipt.correlation_id,
                "reason_code": receipt.reason_code,
            }
            for receipt in receipts
        ]
        material = {
            "supervisor": identity.supervisor_id,
            "scope_type": identity.scope.scope_type.value,
            "scope_id": identity.scope.scope_id,
            "policy": identity.policy_version,
            "receipts": sorted(receipt_facts, key=lambda item: item["observation_id"]),
            "status": status.value,
            "reason_codes": list(reason_codes),
            "unknowns": list(unknowns),
            "disagreements": list(disagreements),
            "recommendation_refs": list(recommendation_refs),
            "source_cursors": dict(sorted((source_cursors or {}).items())),
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    async def commit_observation_batch(
        self, *, identity: SupervisorIdentity, expected_version: int,
        cycle_id: str, idempotency_key: str, receipts: Sequence[ObservationReceipt],
        status: AssessmentStatus, reason_codes: Sequence[str] = (),
        unknowns: Sequence[str] = (), disagreements: Sequence[str] = (),
        recommendation_refs: Sequence[str] = (), source_cursors: dict[str, str] | None = None,
    ) -> dict:
        receipt_tuple = tuple(receipts)
        if any(r.scope != identity.scope for r in receipt_tuple):
            raise ValueError("coordinator_receipt_supervisor_scope_mismatch")
        if any(r.cycle_id != cycle_id for r in receipt_tuple):
            raise ValueError("coordinator_receipt_cycle_mismatch")
        ids = tuple(sorted(r.observation_id for r in receipt_tuple))
        digest = evidence_set_digest(ids)
        fingerprint = self._fingerprint(
            identity, receipt_tuple, status, reason_codes, unknowns, disagreements,
            recommendation_refs, source_cursors,
        )
        now = datetime.now(timezone.utc)
        reservation = await self._store.reserve_cycle(SupervisoryCycle(
            cycle_id, identity, idempotency_key, fingerprint, CycleStatus.RUNNING,
            expected_version, now,
        ))
        if reservation.get("status") != "running" or reservation.get("cycle_id") != cycle_id:
            return {"status": reservation.get("status", "reservation_unconfirmed"),
                    "cycle_id": reservation.get("cycle_id"), "reservation": reservation}
        checkpoint = SupervisoryCheckpoint(
            f"checkpoint:{cycle_id}", identity, cycle_id, expected_version + 1, ids, digest, now,
        )
        assessment = SupervisoryAssessment(
            f"assessment:{cycle_id}", identity, cycle_id, status, digest,
            tuple(reason_codes), tuple(unknowns), tuple(disagreements), tuple(recommendation_refs),
        )
        return await self._store.commit_cycle(
            identity=identity, cycle_id=cycle_id, expected_version=expected_version,
            checkpoint=checkpoint, assessment=assessment, receipts=receipt_tuple,
            source_cursors=source_cursors,
        )
