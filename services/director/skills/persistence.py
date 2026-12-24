"""Durable Supabase RPC adapter for the Director skill ecosystem.

The store is opt-in. When it is not attached, the in-memory registry, journal and
outcome ledger remain authoritative for the process and the API reports
``durable: false``. No code path writes directly to skill tables.

Attachment is not durability. A store can be attached while its write RPCs
fail; :class:`SkillPersistenceState` tracks the two separately so an API response
never claims a write was durable before it was acknowledged.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

PERSISTENCE_UNATTACHED = "unattached"
PERSISTENCE_UNKNOWN = "unknown"
PERSISTENCE_VERIFIED = "verified"
PERSISTENCE_DEGRADED = "degraded"

# RPCs that mutate durable state. Reads (``list_*`` / ``get_*``) prove reachability
# but are not durability evidence.
WRITE_RPC_METHODS = frozenset(
    {
        "record_version",
        "transition_version",
        "append_audit",
        "record_plan",
        "record_execution",
        "record_outcomes",
    }
)

_SAFE_REASON = re.compile(r"[^a-zA-Z0-9_:.\-]+")


class SkillStoreError(RuntimeError):
    """Durable skill state could not be read or committed."""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_reason(exc: BaseException) -> str:
    """A bounded, secret-free reason code for a persistence failure.

    A ``SkillStoreError`` already carries only an RPC name; anything else is
    reduced to its class name so a provider message or credential can never
    reach an operator view.
    """
    if isinstance(exc, SkillStoreError):
        text = str(exc)
    else:
        text = type(exc).__name__
    cleaned = _SAFE_REASON.sub("_", text).strip("_")[:160]
    return cleaned or "skill_store_write_failed"


@dataclass
class SkillPersistenceState:
    """Truthful attachment vs verified-write status for the skill store."""

    attached: bool = False
    writes_attempted: int = 0
    writes_verified: int = 0
    writes_failed: int = 0
    last_write_ok: bool | None = None
    last_write_at: str = ""
    last_write_operation: str = ""
    last_error_reason: str = ""
    probe_ok: bool | None = None
    probe_reason: str = ""

    @property
    def status(self) -> str:
        if not self.attached:
            return PERSISTENCE_UNATTACHED
        if self.last_write_ok is None:
            return PERSISTENCE_UNKNOWN
        return PERSISTENCE_VERIFIED if self.last_write_ok else PERSISTENCE_DEGRADED

    @property
    def verified(self) -> bool:
        """True only after a durable write was acknowledged most recently."""
        return self.attached and self.last_write_ok is True

    def record_write_success(self, operation: str) -> None:
        self.writes_attempted += 1
        self.writes_verified += 1
        self.last_write_ok = True
        self.last_write_at = _utcnow_iso()
        self.last_write_operation = str(operation or "")[:80]
        self.last_error_reason = ""

    def record_write_failure(self, operation: str, exc: BaseException) -> None:
        self.writes_attempted += 1
        self.writes_failed += 1
        self.last_write_ok = False
        self.last_write_at = _utcnow_iso()
        self.last_write_operation = str(operation or "")[:80]
        self.last_error_reason = sanitize_reason(exc)

    def record_probe(self, ok: bool, reason: str = "") -> None:
        self.probe_ok = bool(ok)
        self.probe_reason = "" if ok else str(reason or "")[:160]

    def reason_codes(self) -> tuple[str, ...]:
        codes: list[str] = []
        if not self.attached:
            codes.append("persistence_store_unattached")
        elif self.last_write_ok is None:
            codes.append("persistence_write_not_yet_verified")
        elif not self.last_write_ok:
            codes.append(f"persistence_last_write_failed:{self.last_error_reason}")
        if self.probe_ok is False:
            codes.append(f"persistence_probe_failed:{self.probe_reason}")
        return tuple(codes)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "attached": self.attached,
            "durable": self.attached,
            "durable_verified": self.verified,
            "status": self.status,
            "writes_attempted": self.writes_attempted,
            "writes_verified": self.writes_verified,
            "writes_failed": self.writes_failed,
            "last_write_ok": self.last_write_ok,
            "last_write_at": self.last_write_at,
            "last_write_operation": self.last_write_operation,
            "last_error_reason": self.last_error_reason,
            "probe_ok": self.probe_ok,
            "probe_reason": self.probe_reason,
            "reason_codes": list(self.reason_codes()),
        }


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


class SupabaseSkillStore:
    """Service-role RPC surface for the skill ecosystem."""

    def __init__(self, supabase_client: Any) -> None:
        if supabase_client is None or not callable(getattr(supabase_client, "rpc", None)):
            raise TypeError("skill_store_supabase_rpc_client_required")
        self._supabase = supabase_client

    def _rpc(self, name: str, params: Mapping[str, Any]) -> Any:
        try:
            response = self._supabase.rpc(name, dict(params)).execute()
            return _decode(getattr(response, "data", None))
        except Exception as exc:
            raise SkillStoreError(f"skill_store_rpc_failed:{name}") from exc

    # --------------------------------------------------------------- registry
    def record_version(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_version",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def transition_version(
        self,
        *,
        skill_id: str,
        version: str,
        workspace_id: str | None,
        target: str,
        from_state: str,
        actor_id: str,
        reason: str,
    ) -> Any:
        return self._rpc(
            "transition_director_skill_version",
            {
                "p_skill_id": skill_id,
                "p_version": version,
                "p_workspace_id": workspace_id,
                "p_target": target,
                "p_from_state": from_state,
                "p_actor_id": actor_id,
                "p_reason": reason,
            },
        )

    def list_versions(self, workspace_id: str | None) -> Any:
        return self._rpc("list_director_skill_versions", {"p_workspace_id": workspace_id})

    def get_version(self, skill_id: str, version: str, workspace_id: str | None) -> Any:
        return self._rpc(
            "get_director_skill_version",
            {"p_skill_id": skill_id, "p_version": version, "p_workspace_id": workspace_id},
        )

    def append_audit(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "append_director_skill_audit_event",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    # ------------------------------------------------------------------ plans
    def record_plan(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_plan",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def get_plan(self, plan_id: str, workspace_id: str) -> Any:
        return self._rpc(
            "get_director_skill_plan",
            {"p_plan_id": plan_id, "p_workspace_id": workspace_id},
        )

    # ------------------------------------------------------------- executions
    def record_execution(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_execution",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def get_execution(self, workspace_id: str, plan_id: str, idempotency_key: str) -> Any:
        return self._rpc(
            "get_director_skill_execution",
            {
                "p_workspace_id": workspace_id,
                "p_plan_id": plan_id,
                "p_idempotency_key": idempotency_key,
            },
        )

    def list_executions(self, workspace_id: str, plan_id: str, *, limit: int = 100) -> Any:
        return self._rpc(
            "list_director_skill_executions",
            {"p_workspace_id": workspace_id, "p_plan_id": plan_id, "p_limit": int(limit)},
        )

    # --------------------------------------------------------------- outcomes
    def record_outcomes(self, payload: Any, *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_outcomes",
            {"p_payload": list(payload), "p_actor_id": actor_id},
        )

    def list_outcomes(self, workspace_id: str, *, limit: int = 100) -> Any:
        return self._rpc(
            "list_director_skill_outcomes",
            {"p_workspace_id": workspace_id, "p_limit": int(limit)},
        )


class MonitoredSkillStore:
    """Record the outcome of every durable write without changing its semantics.

    A wrapper, not a reimplementation: reads delegate untouched, and a write the
    inner store does not implement still raises ``AttributeError`` so callers
    that probe with ``getattr(store, name, None)`` keep working. A failed write
    is recorded and then re-raised, so the caller's own fallback is unchanged.
    """

    def __init__(self, inner: Any, state: SkillPersistenceState) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_state", state)
        state.attached = True

    def __getattr__(self, name: str) -> Any:
        inner = object.__getattribute__(self, "_inner")
        state = object.__getattribute__(self, "_state")
        attribute = getattr(inner, name)
        if name not in WRITE_RPC_METHODS or not callable(attribute):
            return attribute

        def _monitored(*args: Any, **kwargs: Any) -> Any:
            try:
                result = attribute(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - recorded then re-raised
                state.record_write_failure(name, exc)
                raise
            state.record_write_success(name)
            return result

        return _monitored

    @property
    def persistence_state(self) -> SkillPersistenceState:
        return object.__getattribute__(self, "_state")


def probe_store(store: Any, state: SkillPersistenceState, workspace_id: str) -> dict[str, Any]:
    """Actively verify the store's RPC surface with a bounded read.

    A read proves reachability, not durability. It never writes, so a probe can
    never turn an unverified store into a "verified" one.
    """
    reader = getattr(store, "list_versions", None)
    if not callable(reader):
        state.record_probe(False, "probe_unsupported")
        return {"reachable": False, "reason": "probe_unsupported"}
    try:
        reader(workspace_id)
    except Exception as exc:  # noqa: BLE001 - probe failure is reported, not raised
        reason = sanitize_reason(exc)
        state.record_probe(False, reason)
        return {"reachable": False, "reason": reason}
    state.record_probe(True)
    return {"reachable": True, "reason": ""}


def build_skill_store(director_store: Any) -> SupabaseSkillStore | None:
    """Build a durable store only for the canonical durable Director store."""
    if getattr(director_store, "durable", False) is not True:
        return None
    supabase = getattr(director_store, "supabase", None)
    if supabase is None:
        return None
    return SupabaseSkillStore(supabase)


__all__ = [
    "MonitoredSkillStore",
    "SkillPersistenceState",
    "SkillStoreError",
    "SupabaseSkillStore",
    "build_skill_store",
    "probe_store",
    "sanitize_reason",
]
