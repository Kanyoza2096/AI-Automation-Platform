"""Transactional Supabase boundary for Persistent Director supervisory state.

No direct table writes are exposed here. All mutations use the narrow,
service-role-only RPCs defined in migration 197.
"""
from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from .contracts import (
    ObservationReceipt,
    SupervisoryAssessment,
    SupervisoryCheckpoint,
    SupervisoryCycle,
    SupervisorIdentity,
)


class PersistentSupervisorStoreError(RuntimeError):
    """The durable supervisory store did not acknowledge the requested operation."""


class PersistentSupervisorStore:
    def __init__(
        self,
        director_store: Any,
        *,
        rpc_timeout_seconds: float = 32.0,
    ) -> None:
        if not hasattr(director_store, "supabase") or not hasattr(director_store, "_execute_with_retry"):
            raise TypeError("PersistentSupervisorStore_requires_AsyncSupabaseStore")
        if (
            isinstance(rpc_timeout_seconds, bool)
            or not isinstance(rpc_timeout_seconds, (int, float))
            or not 0.01 <= rpc_timeout_seconds <= 60.0
        ):
            raise ValueError("supervisor_rpc_timeout_out_of_range")
        self._store = director_store
        # The canonical Supabase HTTP transport has a 30s request timeout.
        # Leave a small scheduling margin, but never enter its general retry
        # loop for state-changing supervisor RPCs: a lost response is unknown,
        # not permission to issue the mutation again.
        self._rpc_timeout_seconds = float(rpc_timeout_seconds)

    async def _execute(self, operation: str, function):
        result = await self._store._execute_with_retry(operation, function)
        if result is None:
            raise PersistentSupervisorStoreError(f"supervisor_store_unavailable:{operation}")
        return result

    async def _execute_once(self, operation: str, function):
        """Execute one mutating RPC attempt within the supervisor write budget.

        No retry is permitted after a transport ambiguity. The RPC's own CAS
        and idempotency contract plus the caller's outcome-unknown handling
        decide what may happen next.
        """
        try:
            result = await asyncio.wait_for(
                self._store._execute_with_retry(
                    operation,
                    function,
                    max_retries=0,
                ),
                timeout=self._rpc_timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise PersistentSupervisorStoreError(
                f"supervisor_store_timeout:{operation}"
            ) from exc
        if result is None:
            raise PersistentSupervisorStoreError(
                f"supervisor_store_write_unacknowledged:{operation}"
            )
        return result

    @staticmethod
    def _payload(response: Any) -> dict[str, Any] | None:
        payload = getattr(response, "data", None)
        if isinstance(payload, list) and payload:
            payload = payload[0]
        return payload if isinstance(payload, dict) else None

    @staticmethod
    def _page_data(response: Any, operation: str) -> list[dict[str, Any]]:
        data = getattr(response, "data", None)
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise PersistentSupervisorStoreError(f"{operation}_read_unacknowledged")
        return data

    @staticmethod
    def _validate_page(name: str, offset: int, limit: int) -> None:
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
            raise ValueError(f"{name}_offset_invalid")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError(f"{name}_limit_invalid")

    @staticmethod
    def _scope(identity: SupervisorIdentity) -> dict[str, Any]:
        scope = identity.scope
        return {
            "p_supervisor_id": identity.supervisor_id,
            "p_scope_type": scope.scope_type.value,
            "p_scope_id": scope.scope_id,
            "p_workspace_id": scope.workspace_id,
        }

    async def load_state(
        self, identity: SupervisorIdentity, *,
        transition_offset: int = 0, transition_limit: int = 50,
        receipt_offset: int = 0, receipt_limit: int = 100,
    ) -> dict[str, Any] | None:
        """Load one explicitly bounded page of the exact supervisor partition.

        Empty pages are successful observations. Failed or malformed page reads
        raise; every bounded collection includes a has_more/next_offset marker so
        callers cannot mistake a truncated journal for a complete one.
        """
        self._validate_page("transition", transition_offset, transition_limit)
        self._validate_page("receipt", receipt_offset, receipt_limit)
        params = self._scope(identity)
        query = (
            self._store.supabase.table("director_supervisors")
            .select("*")
            .eq("supervisor_id", params["p_supervisor_id"])
            .eq("scope_type", params["p_scope_type"])
            .eq("scope_id", params["p_scope_id"])
            .limit(1)
        )
        response = await self._execute(
            "load persistent Director supervisor aggregate",
            lambda: query.execute(),
        )
        aggregate = self._payload(response)
        if aggregate is None:
            data = getattr(response, "data", None)
            if isinstance(data, list) and not data:
                return None
            raise PersistentSupervisorStoreError("supervisor_aggregate_read_unacknowledged")

        result: dict[str, Any] = {"aggregate": aggregate}
        cycle_id = aggregate.get("last_cycle_id")
        if cycle_id:
            cycle_query = (
                self._store.supabase.table("director_supervisor_cycles")
                .select("*")
                .eq("cycle_id", cycle_id)
                .eq("supervisor_id", identity.supervisor_id)
                .eq("scope_type", identity.scope.scope_type.value)
                .eq("scope_id", identity.scope.scope_id)
                .limit(1)
            )
            cycle_response = await self._execute(
                "load latest persistent Director supervisor cycle",
                lambda: cycle_query.execute(),
            )
            cycle = self._payload(cycle_response)
            if cycle is None:
                raise PersistentSupervisorStoreError("supervisor_latest_cycle_reference_missing")
            result["cycle"] = cycle

            transition_query = (
                self._store.supabase.table("director_supervisor_cycle_transitions")
                .select("*")
                .eq("cycle_id", cycle_id)
                .eq("supervisor_id", identity.supervisor_id)
                .eq("scope_type", identity.scope.scope_type.value)
                .eq("scope_id", identity.scope.scope_id)
                .order("sequence_number")
                .range(transition_offset, transition_offset + transition_limit)
            )
            transition_response = await self._execute(
                "load persistent Director supervisor transition journal",
                lambda: transition_query.execute(),
            )
            transition_rows = self._page_data(
                transition_response, "supervisor_transition_page",
            )
            result["transitions"] = transition_rows[:transition_limit]
            transition_has_more = len(transition_rows) > transition_limit
            result["transitions_page"] = {
                "offset": transition_offset,
                "limit": transition_limit,
                "has_more": transition_has_more,
                "next_offset": transition_offset + transition_limit if transition_has_more else None,
            }

            receipt_query = (
                self._store.supabase.table("director_supervisor_observation_receipts")
                .select("*")
                .eq("cycle_id", cycle_id)
                .eq("supervisor_id", identity.supervisor_id)
                .eq("scope_type", identity.scope.scope_type.value)
                .eq("scope_id", identity.scope.scope_id)
                .order("observed_at", desc=True)
                .order("receipt_id", desc=True)
                .range(receipt_offset, receipt_offset + receipt_limit)
            )
            receipt_response = await self._execute(
                "load persistent Director supervisor observation receipts",
                lambda: receipt_query.execute(),
            )
            receipt_rows = self._page_data(
                receipt_response, "supervisor_receipt_page",
            )
            result["receipts"] = receipt_rows[:receipt_limit]
            receipt_has_more = len(receipt_rows) > receipt_limit
            result["receipts_page"] = {
                "offset": receipt_offset,
                "limit": receipt_limit,
                "has_more": receipt_has_more,
                "next_offset": receipt_offset + receipt_limit if receipt_has_more else None,
            }

        checkpoint_id = aggregate.get("latest_checkpoint_id")
        if checkpoint_id:
            checkpoint_query = (
                self._store.supabase.table("director_supervisor_checkpoints")
                .select("*")
                .eq("checkpoint_id", checkpoint_id)
                .eq("supervisor_id", identity.supervisor_id)
                .eq("scope_type", identity.scope.scope_type.value)
                .eq("scope_id", identity.scope.scope_id)
                .limit(1)
            )
            checkpoint_response = await self._execute(
                "load latest persistent Director supervisor checkpoint",
                lambda: checkpoint_query.execute(),
            )
            checkpoint = self._payload(checkpoint_response)
            if checkpoint is None:
                raise PersistentSupervisorStoreError("supervisor_latest_checkpoint_reference_missing")
            result["checkpoint"] = checkpoint
            if checkpoint:
                assessment_query = (
                    self._store.supabase.table("director_supervisor_assessments")
                    .select("*")
                    .eq("cycle_id", checkpoint["cycle_id"])
                    .eq("supervisor_id", identity.supervisor_id)
                    .eq("scope_type", identity.scope.scope_type.value)
                    .eq("scope_id", identity.scope.scope_id)
                    .limit(1)
                )
                assessment_response = await self._execute(
                    "load latest persistent Director supervisor assessment",
                    lambda: assessment_query.execute(),
                )
                assessment = self._payload(assessment_response)
                if assessment is None:
                    raise PersistentSupervisorStoreError("supervisor_latest_assessment_reference_missing")
                result["assessment"] = assessment
        return result

    async def reserve_cycle(self, cycle: SupervisoryCycle) -> dict[str, Any]:
        if cycle.status.value not in {"reserved", "running"}:
            raise ValueError("only_nonterminal_supervisory_cycles_can_be_reserved")
        params = {
            **self._scope(cycle.identity),
            "p_policy_version": cycle.identity.policy_version,
            "p_expected_version": cycle.expected_state_version,
            "p_cycle_id": cycle.cycle_id,
            "p_idempotency_key": cycle.idempotency_key,
            "p_request_fingerprint": cycle.request_fingerprint,
        }
        response = await self._execute_once(
            "reserve persistent Director supervisory cycle",
            lambda: self._store.supabase.rpc("reserve_director_supervisor_cycle", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise PersistentSupervisorStoreError("supervisor_cycle_reservation_unacknowledged")
        return payload

    async def commit_cycle(
        self,
        *,
        identity: SupervisorIdentity,
        cycle_id: str,
        expected_version: int,
        checkpoint: SupervisoryCheckpoint,
        assessment: SupervisoryAssessment,
        receipts: Sequence[ObservationReceipt],
        source_cursors: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        if checkpoint.identity != identity or assessment.identity != identity:
            raise ValueError("supervisor_commit_identity_mismatch")
        if checkpoint.cycle_id != cycle_id or assessment.cycle_id != cycle_id:
            raise ValueError("supervisor_commit_cycle_mismatch")
        if checkpoint.evidence_digest != assessment.evidence_digest:
            raise ValueError("supervisor_commit_evidence_digest_mismatch")
        if checkpoint.aggregate_version != expected_version + 1:
            raise ValueError("supervisor_commit_checkpoint_version_mismatch")
        receipt_ids = tuple(sorted(receipt.observation_id for receipt in receipts))
        if receipt_ids != checkpoint.receipt_ids:
            raise ValueError("supervisor_commit_receipt_set_mismatch")
        for receipt in receipts:
            if receipt.cycle_id != cycle_id or receipt.scope != identity.scope:
                raise ValueError("supervisor_commit_receipt_scope_mismatch")

        receipt_payload = [
            {
                "receipt_id": receipt.observation_id,
                "source_scope_type": receipt.source_scope.scope_type.value,
                "source_scope_id": receipt.source_scope.scope_id,
                "source_workspace_id": receipt.source_scope.workspace_id,
                "producer_id": receipt.producer_id,
                "contract_name": receipt.contract_name,
                "source_version": receipt.source_version,
                "observed_at": receipt.observed_at.isoformat(),
                "disposition": receipt.disposition.value,
                "evidence_ref": receipt.evidence_ref,
                "correlation_id": receipt.correlation_id,
                "metadata": {},
            }
            for receipt in receipts
        ]
        scope_params = self._scope(identity)
        scope_params.pop("p_workspace_id", None)  # commit RPC is keyed by supervisor scope, not a second workspace claim
        params = {
            **scope_params,
            "p_cycle_id": cycle_id,
            "p_expected_version": expected_version,
            "p_checkpoint_id": checkpoint.checkpoint_id,
            "p_assessment_id": assessment.assessment_id,
            "p_assessment_status": assessment.status.value,
            "p_evidence_digest": checkpoint.evidence_digest,
            "p_receipts": receipt_payload,
            "p_receipt_ids": list(checkpoint.receipt_ids),
            "p_assessment_payload": {
                "reason_codes": list(assessment.reason_codes),
                "unknowns": list(assessment.unknowns),
                "disagreements": list(assessment.disagreements),
                "recommendation_refs": list(assessment.recommendation_refs),
                "authority": "advisory",
                "grants_execution_authority": False,
            },
            "p_source_cursors": dict(source_cursors or {}),
        }
        response = await self._execute_once(
            "commit persistent Director supervisory checkpoint",
            lambda: self._store.supabase.rpc("commit_director_supervisor_cycle", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise PersistentSupervisorStoreError("supervisor_cycle_commit_unacknowledged")
        return payload

    async def mark_cycle_unknown(
        self,
        *,
        identity: SupervisorIdentity,
        cycle_id: str,
        expected_version: int,
        reason_code: str = "process_interrupted",
    ) -> dict[str, Any]:
        scope_params = self._scope(identity)
        scope_params.pop("p_workspace_id", None)  # mark-unknown RPC is keyed by supervisor scope
        params = {
            **scope_params,
            "p_cycle_id": cycle_id,
            "p_expected_version": expected_version,
            "p_reason_code": reason_code,
        }
        response = await self._execute_once(
            "mark interrupted Director supervisory cycle outcome unknown",
            lambda: self._store.supabase.rpc("mark_director_supervisor_cycle_unknown", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise PersistentSupervisorStoreError("supervisor_cycle_unknown_transition_unacknowledged")
        return payload

    async def reconcile_unknown_cycle(
        self,
        *,
        identity: SupervisorIdentity,
        cycle_id: str,
        expected_version: int,
        idempotency_key: str,
        actor_id: str,
        evidence_refs: Sequence[str],
        reason_code: str,
    ) -> dict[str, Any]:
        """Close one unknown cycle as failed after an explicit operator review.

        This records an operator decision and its evidence references. It never
        retries provider work or reconstructs an interrupted execution.
        """
        if not isinstance(identity, SupervisorIdentity):
            raise ValueError("supervisor_reconciliation_identity_invalid")
        for name, value, limit in (
            ("cycle_id", cycle_id, 240),
            ("idempotency_key", idempotency_key, 128),
            ("actor_id", actor_id, 160),
            ("reason_code", reason_code, 120),
        ):
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
                raise ValueError(f"supervisor_reconciliation_{name}_invalid")
            if "\n" in value or "\r" in value:
                raise ValueError(f"supervisor_reconciliation_{name}_invalid")

        if not isinstance(evidence_refs, (list, tuple)) or not 1 <= len(evidence_refs) <= 20:
            raise ValueError("supervisor_reconciliation_evidence_count_invalid")
        normalized_refs: list[str] = []
        for ref in evidence_refs:
            if not isinstance(ref, str):
                raise ValueError("supervisor_reconciliation_evidence_invalid")
            normalized = ref.strip()
            if not normalized or len(normalized) > 512 or normalized != ref:
                raise ValueError("supervisor_reconciliation_evidence_invalid")
            normalized_refs.append(normalized)
        if len(normalized_refs) != len(set(normalized_refs)):
            raise ValueError("supervisor_reconciliation_evidence_duplicate")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("supervisor_reconciliation_expected_version_invalid")

        scope_params = self._scope(identity)
        scope_params.pop("p_workspace_id", None)
        params = {
            **scope_params,
            "p_cycle_id": cycle_id.strip(),
            "p_expected_version": expected_version,
            "p_idempotency_key": idempotency_key.strip(),
            "p_actor_id": actor_id.strip(),
            "p_evidence_refs": list(normalized_refs),
            "p_reason_code": reason_code.strip(),
        }
        response = await self._execute_once(
            "reconcile unknown persistent Director cycle by operator",
            lambda: self._store.supabase.rpc(
                "reconcile_director_supervisor_unknown_cycle", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise PersistentSupervisorStoreError(
                "supervisor_cycle_reconciliation_unacknowledged"
            )
        return payload
