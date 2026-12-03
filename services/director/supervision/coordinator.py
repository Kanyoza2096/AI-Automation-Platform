"""Bounded, advisory-only supervision cycle orchestration.

Receives an already-collected evidence batch. It does not fetch providers,
schedule tasks, admit missions, or dispatch workers.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Mapping, Sequence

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
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("coordinator_expected_version_invalid")
        receipt_tuple = tuple(receipts)
        if any(r.scope != identity.scope for r in receipt_tuple):
            raise ValueError("coordinator_receipt_supervisor_scope_mismatch")
        if any(r.cycle_id != cycle_id for r in receipt_tuple):
            raise ValueError("coordinator_receipt_cycle_mismatch")

        if source_cursors is not None and not isinstance(source_cursors, Mapping):
            raise ValueError("supervisor_source_cursors_invalid")
        cursor_payload: dict[str, str] = {}
        for key, value in (source_cursors or {}).items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("supervisor_source_cursor_type_invalid")
            normalized_key, normalized_value = key.strip(), value.strip()
            if not normalized_key or len(normalized_key) > 256:
                raise ValueError("supervisor_source_cursor_key_invalid")
            if not normalized_value or len(normalized_value) > 512:
                raise ValueError("supervisor_source_cursor_value_invalid")
            if normalized_key in cursor_payload:
                raise ValueError("supervisor_source_cursor_duplicate")
            cursor_payload[normalized_key] = normalized_value
        if len(json.dumps(cursor_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")) > 8000:
            raise ValueError("supervisor_source_cursors_too_large")

        ids = tuple(sorted(r.observation_id for r in receipt_tuple))
        digest = evidence_set_digest(ids)
        fingerprint = self._fingerprint(
            identity, receipt_tuple, status, reason_codes, unknowns, disagreements,
            recommendation_refs, cursor_payload,
        )
        now = datetime.now(timezone.utc)

        # Construct every immutable payload before reserving a durable cycle.
        # Invalid advisory output must never leave a phantom RUNNING reservation.
        checkpoint = SupervisoryCheckpoint(
            f"checkpoint:{cycle_id}", identity, cycle_id, expected_version + 2, ids, digest, now,
        )
        assessment = SupervisoryAssessment(
            f"assessment:{cycle_id}", identity, cycle_id, status, digest,
            tuple(reason_codes), tuple(unknowns), tuple(disagreements), tuple(recommendation_refs),
        )
        try:
            reservation = await self._store.reserve_cycle(SupervisoryCycle(
                cycle_id, identity, idempotency_key, fingerprint, CycleStatus.RUNNING,
                expected_version, now,
            ))
        except Exception:
            # A timed-out/lost reservation response may still have committed.
            # Fence the expected successor version as unknown; if reservation
            # did not commit, this CAS fails harmlessly. Never retry reservation
            # or continue into the checkpoint commit on an ambiguous response.
            await self._mark_reserved_cycle_unknown(
                identity=identity,
                cycle_id=cycle_id,
                reserved_version=expected_version + 1,
                reason_code="reservation_outcome_unknown",
            )
            raise
        if not isinstance(reservation, Mapping):
            raise ValueError("coordinator_reservation_response_invalid")
        if reservation.get("status") != "running" or reservation.get("cycle_id") != cycle_id:
            return {"status": reservation.get("status", "reservation_unconfirmed"),
                    "cycle_id": reservation.get("cycle_id"), "reservation": dict(reservation)}

        # Reservation is a separate durable CAS transition: it increments the
        # aggregate from expected_version to reserved_version. The commit RPC
        # must compare against that reserved version, then advance once more
        # for the immutable checkpoint/assessment write.
        reserved_version = reservation.get("version")
        if (
            isinstance(reserved_version, bool)
            or not isinstance(reserved_version, int)
            or reserved_version != expected_version + 1
        ):
            # The reservation response itself is uncertain or malformed. The
            # database contract advances exactly one version per reservation;
            # try to fence the known cycle as outcome_unknown. Never continue
            # to a commit with an untrusted reservation response.
            await self._mark_reserved_cycle_unknown(
                identity=identity,
                cycle_id=cycle_id,
                reserved_version=expected_version + 1,
                reason_code="reservation_response_unverified",
            )
            raise ValueError("coordinator_reserved_version_invalid")
        if checkpoint.aggregate_version != reserved_version + 1:
            await self._mark_reserved_cycle_unknown(
                identity=identity,
                cycle_id=cycle_id,
                reserved_version=reserved_version,
                reason_code="checkpoint_version_invalid",
            )
            raise ValueError("coordinator_checkpoint_version_invalid")

        try:
            return await self._store.commit_cycle(
                identity=identity, cycle_id=cycle_id, expected_version=reserved_version,
                checkpoint=checkpoint, assessment=assessment, receipts=receipt_tuple,
                source_cursors=cursor_payload,
            )
        except Exception:
            # A commit RPC error/timeout does not prove the transaction failed.
            # CAS the still-running reservation to outcome_unknown if possible.
            # If commit already succeeded, the changed version/status fences
            # this operation and leaves the durable committed record untouched.
            await self._mark_reserved_cycle_unknown(
                identity=identity,
                cycle_id=cycle_id,
                reserved_version=reserved_version,
                reason_code="commit_outcome_unknown",
            )
            raise

    async def _mark_reserved_cycle_unknown(
        self,
        *,
        identity: SupervisorIdentity,
        cycle_id: str,
        reserved_version: int,
        reason_code: str,
    ) -> None:
        mark_unknown = getattr(self._store, "mark_cycle_unknown", None)
        if not callable(mark_unknown):
            return
        try:
            await mark_unknown(
                identity=identity,
                cycle_id=cycle_id,
                expected_version=reserved_version,
                reason_code=reason_code,
            )
        except Exception:
            # The uncertainty is preserved by not retrying provider work. A
            # failed uncertainty-write remains an operational incident for
            # human reconciliation; never convert it to a successful commit.
            return
