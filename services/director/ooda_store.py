"""Durable Supabase RPC adapter for workspace-scoped Director OODA learning.

The runtime calls this synchronous client boundary from a worker thread. All
writes are idempotent RPCs; no code path writes directly to OODA tables.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


class OODALearningStoreError(RuntimeError):
    """Durable OODA state could not be read or committed."""


def _fingerprint(payload: Mapping[str, Any], *, omit: tuple[str, ...] = ()) -> str:
    stable = {key: value for key, value in payload.items() if key not in set(omit)}
    encoded = json.dumps(
        stable, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _decode_data(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _workspace(value: Any) -> str:
    workspace = str(value or "").strip()
    if not workspace:
        raise OODALearningStoreError("ooda_learning_workspace_required")
    return workspace


def build_durable_ooda_learner(
    *,
    director_store: Any,
    verification_authority: Any,
    evidence_registry: Any,
    on_grade: Any = None,
):
    """Build OODA only on the canonical durable Supabase-backed Director store.

    In-memory Director stores deliberately receive no OODA learner: creating a
    process-local substitute would make the API report a false durable state.
    """
    if getattr(director_store, "durable", False) is not True:
        return None
    supabase = getattr(director_store, "supabase", None)
    if supabase is None:
        return None
    from .ooda_learning import OODALearner

    return OODALearner(
        verification_authority=verification_authority,
        evidence_registry=evidence_registry,
        store=SupabaseOODALearningStore(supabase),
        on_grade=on_grade,
    )


class SupabaseOODALearningStore:
    """Service-role RPC surface for durable, append-only OODA evidence."""

    def __init__(self, supabase_client: Any) -> None:
        if supabase_client is None or not callable(getattr(supabase_client, "rpc", None)):
            raise TypeError("ooda_learning_supabase_rpc_client_required")
        self._supabase = supabase_client

    def _rpc(self, name: str, params: dict[str, Any], *, allow_none: bool = False) -> Any:
        try:
            response = self._supabase.rpc(name, params).execute()
            data = _decode_data(getattr(response, "data", None))
        except Exception as exc:
            raise OODALearningStoreError(f"ooda_learning_rpc_failed:{name}") from exc
        if data is None and not allow_none:
            raise OODALearningStoreError(f"ooda_learning_rpc_unacknowledged:{name}")
        return data

    def record_signal(self, signal: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(signal)
        result = self._rpc(
            "record_director_ooda_learning_signal",
            {
                "p_signal": payload,
                "p_request_fingerprint": _fingerprint(payload, omit=("recorded_at",)),
            },
        )
        if not isinstance(result, dict) or result.get("signal_id") != payload.get("signal_id"):
            raise OODALearningStoreError("ooda_signal_record_response_invalid")
        return result

    def record_learning_grade(self, grade: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(grade)
        result = self._rpc(
            "record_director_ooda_learning_grade",
            {
                "p_grade": payload,
                "p_request_fingerprint": _fingerprint(payload, omit=("created_at",)),
            },
        )
        if not isinstance(result, dict) or result.get("grade_id") != payload.get("grade_id"):
            raise OODALearningStoreError("ooda_grade_record_response_invalid")
        if str(result.get("verification_status")) != "not_verified":
            raise OODALearningStoreError("ooda_grade_authority_violation")
        if bool(result.get("grants_publish_authority")):
            raise OODALearningStoreError("ooda_grade_authority_violation")
        return result

    def list_learning_grades(
        self, workspace_id: str, *, limit: int = 100
    ) -> tuple[dict[str, Any], ...]:
        result = self._rpc(
            "list_director_ooda_learning_grades",
            {"p_workspace_id": str(workspace_id), "p_limit": int(limit)},
        )
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise OODALearningStoreError("ooda_grade_list_response_invalid")
        return tuple(result)

    def get_signal(self, workspace_id: str, signal_id: str) -> dict[str, Any] | None:
        result = self._rpc(
            "get_director_ooda_learning_signal",
            {"p_workspace_id": _workspace(workspace_id), "p_signal_id": str(signal_id)},
            allow_none=True,
        )
        if result is None:
            return None
        if not isinstance(result, dict):
            raise OODALearningStoreError("ooda_signal_lookup_response_invalid")
        return result

    def list_signals(self, workspace_id: str, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        result = self._rpc(
            "list_director_ooda_learning_signals",
            {"p_workspace_id": str(workspace_id), "p_limit": int(limit)},
        )
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise OODALearningStoreError("ooda_signal_list_response_invalid")
        return tuple(result)

    def record_proposal(self, proposal: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(proposal)
        result = self._rpc(
            "record_director_ooda_policy_proposal",
            {
                "p_proposal": payload,
                "p_request_fingerprint": _fingerprint(payload),
            },
        )
        if not isinstance(result, dict) or result.get("proposal_id") != payload.get("proposal_id"):
            raise OODALearningStoreError("ooda_proposal_record_response_invalid")
        return result

    def get_proposal(self, workspace_id: str, proposal_id: str) -> dict[str, Any] | None:
        result = self._rpc(
            "get_director_ooda_policy_proposal",
            {"p_workspace_id": _workspace(workspace_id), "p_proposal_id": str(proposal_id)},
            allow_none=True,
        )
        if result is None:
            return None
        if not isinstance(result, dict):
            raise OODALearningStoreError("ooda_proposal_lookup_response_invalid")
        return result

    def transition_proposal(
        self,
        *,
        workspace_id: str,
        proposal_id: str,
        expected_status: str,
        new_status: str,
        actor_id: str,
        reason: str,
    ) -> dict[str, Any]:
        event_id = "event:" + hashlib.sha256(
            "|".join((proposal_id, expected_status, new_status, actor_id, reason)).encode("utf-8")
        ).hexdigest()[:48]
        result = self._rpc(
            "transition_director_ooda_policy_proposal",
            {
                "p_workspace_id": str(workspace_id),
                "p_proposal_id": str(proposal_id),
                "p_event_id": event_id,
                "p_expected_status": str(expected_status),
                "p_new_status": str(new_status),
                "p_actor_id": str(actor_id),
                "p_reason": str(reason),
            },
        )
        if not isinstance(result, dict) or result.get("proposal_id") != proposal_id:
            raise OODALearningStoreError("ooda_proposal_transition_response_invalid")
        return result


__all__ = [
    "OODALearningStoreError",
    "SupabaseOODALearningStore",
    "build_durable_ooda_learner",
]
