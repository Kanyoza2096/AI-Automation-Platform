"""Canonical mission execution authority.

Director coordinates missions; it does not grant authorization. This module is
the single gate both the legacy Director task path and the durable Mission
Runtime v2 path consult before an execution boundary. It verifies durable
mission admission and ownership, and fails closed when admission or decision
context is missing.

Boundaries deliberately preserved:
- DecisionGate remains the independent authorization authority.
- The Action Kernel remains the governed execution boundary for external
  actions and the durable outbox.
- This module only answers "may this mission task cross the execution
  boundary?"; it never mints a decision, approves a task, or executes a handler.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
from typing import Any, Mapping, Optional, Protocol

from services.decision_context import normalize_decision_id

from .models import ExecutionGovernanceMode, Risk, Task


ACTIVE_MISSION_STATUSES = frozenset({"admitted", "queued", "running"})
DECISION_REQUIRED_MODES = frozenset({
    ExecutionGovernanceMode.ACTION_KERNEL,
    ExecutionGovernanceMode.PROPOSAL_ACTION_KERNEL,
})


class MissionAuthorityDenied(PermissionError):
    """Mission execution was refused before an adapter/provider boundary."""

    def __init__(self, reason: str, decision: "MissionAuthorityDecision | None" = None) -> None:
        super().__init__(reason)
        self.reason = str(reason)
        self.decision = decision


class MissionAuthorityStoreUnavailable(RuntimeError):
    """Durable admission state could not be read; callers must fail closed."""


class MissionExecutionOwner(str, Enum):
    MISSION_RUNTIME_V2 = "mission_runtime_v2"
    LEGACY_DIRECTOR = "legacy_director"
    PROPOSAL = "proposal"
    READ_ONLY = "read_only"
    NON_MISSION = "non_mission"


@dataclass(frozen=True)
class MissionAuthorityDecision:
    allowed: bool
    reason: str
    owner: str
    mission_id: str | None = None
    workspace_id: str | None = None
    task_id: str | None = None
    admission_source: str | None = None
    decision_required: bool = False
    decision_present: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "owner": self.owner,
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "task_id": self.task_id,
            "admission_source": self.admission_source,
            "decision_required": bool(self.decision_required),
            "decision_present": bool(self.decision_present),
            "execution_authority_granted": False,
        }


class MissionAuthorityStore(Protocol):
    durable: bool

    async def get_v2_mission(
        self, *, mission_id: str, workspace_id: str | None
    ) -> Mapping[str, Any] | None:
        ...

    async def get_legacy_admission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        ...

    async def get_workspace_admission(
        self, *, workspace_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        ...


class InMemoryMissionAuthorityStore:
    """Explicit test/dev admission registry. Empty by default, so it fails closed."""

    durable = False

    def __init__(self) -> None:
        self._v2: dict[tuple[str, str | None], dict[str, Any]] = {}
        self._legacy: dict[tuple[str, str], dict[str, Any]] = {}
        self._workspace_admissions: dict[tuple[str, str], dict[str, Any]] = {}

    def register_v2_mission(self, row: Mapping[str, Any]) -> None:
        mission_id = str(row.get("mission_id") or "").strip()
        if not mission_id:
            raise ValueError("mission_id_required")
        workspace_id = row.get("workspace_id")
        workspace_id = str(workspace_id).strip() if workspace_id is not None else None
        self._v2[(mission_id, workspace_id)] = dict(row)

    def register_legacy_admission(self, row: Mapping[str, Any]) -> None:
        workspace_id = str(row.get("workspace_id") or "").strip()
        mission_id = str(row.get("mission_id") or "").strip()
        if not workspace_id or not mission_id:
            raise ValueError("legacy_admission_workspace_and_mission_required")
        self._legacy[(workspace_id, mission_id)] = dict(row)

    async def get_v2_mission(
        self, *, mission_id: str, workspace_id: str | None
    ) -> Mapping[str, Any] | None:
        return self._v2.get((mission_id, workspace_id))

    async def get_legacy_admission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        return self._legacy.get((workspace_id, mission_id))

    def register_workspace_admission(self, row: Mapping[str, Any]) -> None:
        workspace_id = str(row.get("workspace_id") or "").strip()
        idempotency_key = str(row.get("idempotency_key") or "").strip()
        if not workspace_id or not idempotency_key:
            raise ValueError("workspace_admission_identity_required")
        self._workspace_admissions[(workspace_id, idempotency_key)] = dict(row)

    async def get_workspace_admission(
        self, *, workspace_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        return self._workspace_admissions.get((workspace_id, idempotency_key))


def _is_missing_relation(exc: Exception) -> bool:
    """Detect a missing v2 relation without treating transport failures as absence."""
    text = str(exc).lower()
    return any(
        token in text
        for token in ("42p01", "pgrst205", "does not exist", "could not find the table", "schema cache")
    )


class SupabaseMissionAuthorityStore:
    """Read-only durable admission lookup over the existing Director store."""

    durable = True

    def __init__(self, director_store: Any) -> None:
        if not hasattr(director_store, "supabase") or not callable(
            getattr(director_store, "_execute_with_retry", None)
        ):
            raise TypeError("mission_authority_store_requires_async_supabase_store")
        self._store = director_store

    async def get_v2_mission(
        self, *, mission_id: str, workspace_id: str | None
    ) -> Mapping[str, Any] | None:
        from .orchestration.store import MissionRuntimeStore, MissionRuntimeStoreError

        scope_type = "workspace" if workspace_id is not None else "platform"
        try:
            return await MissionRuntimeStore(self._store).get_mission(
                mission_id=mission_id,
                scope_type=scope_type,
                workspace_id=workspace_id,
            )
        except Exception as exc:
            # Compatibility: environments that have not received the v2 mission
            # aggregate schema keep legacy admission as their execution owner.
            # Any other read failure remains fail-closed.
            last_error = getattr(self._store, "last_error", None)
            if _is_missing_relation(exc):
                return None
            if (
                isinstance(exc, MissionRuntimeStoreError)
                and isinstance(last_error, Exception)
                and _is_missing_relation(last_error)
            ):
                return None
            raise

    async def get_legacy_admission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        result = await self._store._execute_with_retry(
            "read Director mission admission for execution authority",
            lambda: self._store.supabase.table("director_mission_admissions")
            .select("workspace_id,mission_id,plan_id,task_ids,created_at")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .order("created_at", desc=True)
            .limit(1)
            .execute(),
        )
        if result is None:
            raise MissionAuthorityStoreUnavailable("mission_admission_read_unavailable")
        rows = getattr(result, "data", None) or []
        return dict(rows[0]) if rows else None

    async def get_workspace_admission(
        self, *, workspace_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        """Read one exact workspace-native receipt; never fall back across tenants."""
        try:
            result = await self._store._execute_with_retry(
                "read workspace-native Director admission for execution authority",
                lambda: self._store.supabase.table("director_workspace_mission_admissions")
                .select(
                    "workspace_id,idempotency_key,plan_id,mission_id,proposal_id,"
                    "request_fingerprint,policy_revision,decision,approval_mode,provenance,task_ids"
                )
                .eq("workspace_id", workspace_id)
                .eq("idempotency_key", idempotency_key)
                .limit(1)
                .execute(),
            )
        except Exception as exc:
            last_error = getattr(self._store, "last_error", None)
            if _is_missing_relation(exc) or (
                isinstance(last_error, Exception) and _is_missing_relation(last_error)
            ):
                return None
            raise
        if result is None:
            raise MissionAuthorityStoreUnavailable("workspace_mission_admission_read_unavailable")
        rows = getattr(result, "data", None) or []
        return dict(rows[0]) if rows else None


def build_authority_store(director_store: Any) -> MissionAuthorityStore:
    """Use the durable admission tables when the Director has a Supabase store."""
    if hasattr(director_store, "supabase") and callable(
        getattr(director_store, "_execute_with_retry", None)
    ):
        return SupabaseMissionAuthorityStore(director_store)
    return InMemoryMissionAuthorityStore()


def _mode_of(capability: Any) -> ExecutionGovernanceMode:
    value = getattr(capability, "governance_mode", None)
    try:
        return ExecutionGovernanceMode(str(getattr(value, "value", value)))
    except ValueError:
        return ExecutionGovernanceMode.UNCLASSIFIED


def _risk_of(task: Task) -> str:
    value = getattr(task, "risk", None)
    return str(getattr(value, "value", value) or "").strip().lower()


def _task_ids(row: Mapping[str, Any] | None) -> set[str]:
    if not row:
        return set()
    value = row.get("task_ids") or []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return set()
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


class MissionExecutionAuthority:
    """Single execution-boundary authority for legacy and v2 mission runtimes."""

    def __init__(
        self,
        store: MissionAuthorityStore | None = None,
        *,
        require_legacy_admission: bool | None = None,
    ) -> None:
        self.store = store
        if require_legacy_admission is None:
            require_legacy_admission = bool(getattr(store, "durable", False))
        self.require_legacy_admission = bool(require_legacy_admission)

    async def evaluate_task(
        self,
        *,
        task: Task,
        capability: Any | None,
        proposal: Any | None = None,
    ) -> MissionAuthorityDecision:
        """Evaluate one Director task at the actual execution boundary."""
        mission_id = str(getattr(task, "mission_id", "") or "").strip()
        if not mission_id:
            # Non-mission proposal/read-only/legacy tasks keep their existing
            # governance boundary. Mission admission is not invented for them.
            return MissionAuthorityDecision(
                True,
                "non_mission_execution_uses_existing_governance",
                MissionExecutionOwner.NON_MISSION.value,
                task_id=str(getattr(task, "id", "") or ""),
            )

        workspace_id = str(getattr(task, "workspace_id", "") or "").strip() or None
        mode = _mode_of(capability)
        decision_id = normalize_decision_id((getattr(task, "params", None) or {}).get("decision_id"))
        proposal_id = str(getattr(task, "proposal_id", "") or "").strip()
        decision_required = (
            (mode in DECISION_REQUIRED_MODES or (mode == ExecutionGovernanceMode.LEGACY_DIRECT and _risk_of(task) in {"high", "critical"}))
            and not proposal_id
        )
        try:
            v2_mission = await self._get_v2_mission(mission_id, workspace_id)
        except Exception:
            return MissionAuthorityDecision(
                False,
                "mission_authority_store_unavailable",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
            )
        if v2_mission is not None:
            # A v2 mission has exactly one execution owner. The legacy Director
            # must not race the durable runtime for the same mission.
            return MissionAuthorityDecision(
                False,
                "canonical_mission_runtime_owns_execution",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
                admission_source="director_missions",
            )

        if proposal_id:
            proposal_status = str(
                getattr(getattr(proposal, "status", None), "value", getattr(proposal, "status", ""))
                or ""
            ).strip().lower()
            if proposal is None or proposal_status != "approved":
                return MissionAuthorityDecision(
                    False,
                    "approved_proposal_required",
                    MissionExecutionOwner.PROPOSAL.value,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=str(task.id),
                )

        if workspace_id is None:
            return MissionAuthorityDecision(
                False,
                "platform_mission_admission_required",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                task_id=str(task.id),
            )

        if decision_required and decision_id is None:
            return MissionAuthorityDecision(
                False,
                "decision_context_required",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
                decision_required=True,
            )

        try:
            legacy = await self._get_legacy_admission(workspace_id, mission_id)
        except Exception:
            return MissionAuthorityDecision(
                False,
                "mission_authority_store_unavailable",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
            )
        if legacy is None:
            return MissionAuthorityDecision(
                False,
                "mission_admission_required",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
            )
        if str(task.id) not in _task_ids(legacy):
            return MissionAuthorityDecision(
                False,
                "task_not_in_mission_admission",
                MissionExecutionOwner.LEGACY_DIRECTOR.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=str(task.id),
                admission_source="director_mission_admissions",
            )
        return MissionAuthorityDecision(
            True,
            "legacy_mission_admission_verified",
            MissionExecutionOwner.LEGACY_DIRECTOR.value,
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=str(task.id),
            admission_source="director_mission_admissions",
            decision_required=decision_required,
            decision_present=decision_id is not None,
        )

    async def evaluate_mission(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_id: str,
        mode: str = "advisory",
        decision_id: Any = None,
    ) -> MissionAuthorityDecision:
        """Evaluate one Mission Runtime v2 execution attempt."""
        mission_id = str(mission_id or "").strip()
        task_id = str(task_id or "").strip()
        workspace_id = str(workspace_id).strip() if workspace_id is not None else None
        workspace_id = workspace_id or None
        if not mission_id or not task_id:
            return MissionAuthorityDecision(
                False,
                "mission_and_task_identity_required",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id or None,
                workspace_id=workspace_id,
                task_id=task_id or None,
            )
        try:
            v2_mission = await self._get_v2_mission(mission_id, workspace_id)
        except Exception:
            return MissionAuthorityDecision(
                False,
                "mission_authority_store_unavailable",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
            )
        if v2_mission is None:
            return MissionAuthorityDecision(
                False,
                "mission_runtime_admission_required",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
            )
        scope_type = str(v2_mission.get("scope_type") or "")
        expected_scope = "workspace" if workspace_id is not None else "platform"
        if scope_type != expected_scope:
            return MissionAuthorityDecision(
                False,
                "mission_scope_mismatch",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                admission_source="director_missions",
            )
        status = str(v2_mission.get("status") or "")
        if status not in ACTIVE_MISSION_STATUSES:
            return MissionAuthorityDecision(
                False,
                "mission_not_active",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                admission_source="director_missions",
            )
        if task_id not in _task_ids(v2_mission):
            return MissionAuthorityDecision(
                False,
                "task_not_in_mission",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                admission_source="director_missions",
            )
        if workspace_id is not None:
            workspace_plan_id = str(v2_mission.get("workspace_plan_id") or "").strip()
            workspace_admission_key = str(
                v2_mission.get("workspace_admission_idempotency_key") or ""
            ).strip()
            if workspace_plan_id or workspace_admission_key:
                if not workspace_plan_id or not workspace_admission_key:
                    return MissionAuthorityDecision(
                        False,
                        "workspace_mission_admission_reference_invalid",
                        MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_id=task_id,
                        admission_source="director_workspace_mission_admissions",
                    )
                try:
                    native = await self._get_workspace_admission(
                        workspace_id, workspace_admission_key
                    )
                except Exception:
                    return MissionAuthorityDecision(
                        False,
                        "mission_authority_store_unavailable",
                        MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_id=task_id,
                    )
                if native is None:
                    return MissionAuthorityDecision(
                        False,
                        "workspace_mission_admission_required",
                        MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_id=task_id,
                        admission_source="director_workspace_mission_admissions",
                    )
                provenance = native.get("provenance")
                provenance = provenance if isinstance(provenance, Mapping) else {}
                native_task_ids = _task_ids(native)
                revision = native.get("policy_revision")
                valid_revision = (
                    isinstance(revision, int) and not isinstance(revision, bool) and revision > 0
                )
                if (
                    str(native.get("workspace_id") or "") != workspace_id
                    or str(native.get("mission_id") or "") != mission_id
                    or str(native.get("plan_id") or "") != workspace_plan_id
                    or str(native.get("idempotency_key") or "") != workspace_admission_key
                    or task_id not in native_task_ids
                    or str(native.get("decision") or "") != "auto_admit"
                    or str(native.get("approval_mode") or "") != "none"
                    or provenance.get("source") != "workspace_policy"
                    or provenance.get("action_type") not in {
                        "scheduled_content_research",
                        "manual_content_research",
                    }
                    or not valid_revision
                    or provenance.get("policy_revision") != revision
                ):
                    return MissionAuthorityDecision(
                        False,
                        "workspace_mission_admission_receipt_invalid",
                        MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        task_id=task_id,
                        admission_source="director_workspace_mission_admissions",
                    )
                return MissionAuthorityDecision(
                    True,
                    "workspace_policy_mission_admission_verified",
                    MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=task_id,
                    admission_source="director_workspace_mission_admissions",
                )

            try:
                legacy = await self._get_legacy_admission(workspace_id, mission_id)
            except Exception:
                return MissionAuthorityDecision(
                    False,
                    "mission_authority_store_unavailable",
                    MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
            if legacy is None and self.require_legacy_admission:
                return MissionAuthorityDecision(
                    False,
                    "mission_admission_required",
                    MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
            if legacy is not None and task_id not in _task_ids(legacy):
                return MissionAuthorityDecision(
                    False,
                    "task_not_in_mission_admission",
                    MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_id=task_id,
                    admission_source="director_mission_admissions",
                )
        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode in {item.value for item in DECISION_REQUIRED_MODES} and normalize_decision_id(decision_id) is None:
            return MissionAuthorityDecision(
                False,
                "decision_context_required",
                MissionExecutionOwner.MISSION_RUNTIME_V2.value,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                admission_source="director_missions",
                decision_required=True,
            )
        return MissionAuthorityDecision(
            True,
            "mission_runtime_admission_verified",
            MissionExecutionOwner.MISSION_RUNTIME_V2.value,
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            admission_source="director_missions",
            decision_present=normalize_decision_id(decision_id) is not None,
        )

    async def require_task(
        self, *, task: Task, capability: Any | None, proposal: Any | None = None
    ) -> MissionAuthorityDecision:
        decision = await self.evaluate_task(task=task, capability=capability, proposal=proposal)
        if not decision.allowed:
            raise MissionAuthorityDenied(decision.reason, decision)
        return decision

    async def require_mission(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_id: str,
        mode: str = "advisory",
        decision_id: Any = None,
    ) -> MissionAuthorityDecision:
        decision = await self.evaluate_mission(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            mode=mode,
            decision_id=decision_id,
        )
        if not decision.allowed:
            raise MissionAuthorityDenied(decision.reason, decision)
        return decision

    async def require_context(self, context: Any) -> MissionAuthorityDecision:
        """AdapterRegistry guard: every native adapter invocation is mission-bound."""
        return await self.require_mission(
            mission_id=str(getattr(context, "mission_id", "") or ""),
            workspace_id=getattr(context, "workspace_id", None),
            task_id=str(getattr(context, "task_id", "") or ""),
            mode="advisory",
        )

    async def _get_v2_mission(
        self, mission_id: str, workspace_id: str | None
    ) -> Mapping[str, Any] | None:
        if self.store is None:
            raise MissionAuthorityStoreUnavailable("mission_authority_store_not_configured")
        return await self.store.get_v2_mission(
            mission_id=mission_id, workspace_id=workspace_id
        )

    async def _get_legacy_admission(
        self, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        if self.store is None:
            raise MissionAuthorityStoreUnavailable("mission_authority_store_not_configured")
        return await self.store.get_legacy_admission(
            workspace_id=workspace_id, mission_id=mission_id
        )

    async def _get_workspace_admission(
        self, workspace_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        if self.store is None:
            raise MissionAuthorityStoreUnavailable("mission_authority_store_not_configured")
        getter = getattr(self.store, "get_workspace_admission", None)
        if not callable(getter):
            raise MissionAuthorityStoreUnavailable("workspace_mission_admission_lookup_unavailable")
        return await getter(
            workspace_id=workspace_id, idempotency_key=idempotency_key
        )


__all__ = [
    "ACTIVE_MISSION_STATUSES",
    "DECISION_REQUIRED_MODES",
    "InMemoryMissionAuthorityStore",
    "MissionAuthorityDecision",
    "MissionAuthorityDenied",
    "MissionExecutionAuthority",
    "MissionExecutionOwner",
    "SupabaseMissionAuthorityStore",
    "build_authority_store",
]
