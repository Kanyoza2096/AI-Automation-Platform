"""Single workspace authorization gate for Director specialist spawn and execution.

The persisted workspace admission policy is the only source of workspace
permission. Adapter registration, specialist manifests, fingerprints, task
metadata and mission plans describe a specialist; they never grant permission.

The gate is used by every spawn/assign/execute path and by the adapter
registry's final invocation boundary. It fails closed: a missing or unreadable
policy denies. Platform-scoped missions are outside workspace policy and keep
their existing canonical mission-admission authority; they are never treated as
a workspace.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable, Mapping, Protocol

from ..scheduled_mission_admission import (
    MissionAdmissionPolicyError,
    validate_workspace_admission_policy,
)


logger = logging.getLogger("kdo.director.workspace_authorization")

AUTHORIZATION_BOUNDARIES = frozenset({"spawn", "assign", "execute"})
WORKSPACE_SCOPE = "workspace"
PLATFORM_SCOPE = "platform"
RESERVED_WORKSPACE_IDS = frozenset({"default", "unbound", "platform"})
RETIRED_MANIFEST_STATES = frozenset({"DEPRECATED", "RETIRED"})
EXTERNAL_ACTION_SIDE_EFFECT = "external_action"


class WorkspaceAuthorizationDenied(PermissionError):
    """A workspace policy or specialist identity check denied the boundary."""

    def __init__(
        self,
        reason: str,
        decision: "WorkspaceAuthorizationDecision | None" = None,
    ) -> None:
        super().__init__(reason)
        self.reason = str(reason)
        self.decision = decision


class WorkspacePolicyUnavailable(RuntimeError):
    """The persisted workspace policy could not be read; callers must deny."""


@dataclass(frozen=True)
class WorkspaceAuthorizationDecision:
    allowed: bool
    reason: str
    boundary: str
    scope_type: str
    workspace_id: str | None
    mission_id: str | None
    task_id: str | None
    engine_id: str | None
    capability: str | None
    actor_id: str | None
    policy_revision: int | None = None
    policy_updated_at: str | None = None
    expires_at: str | None = None
    authority_granted: bool = False
    external_action_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "boundary": self.boundary,
            "scope_type": self.scope_type,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "actor_id": self.actor_id,
            "policy_revision": self.policy_revision,
            "policy_updated_at": self.policy_updated_at,
            "expires_at": self.expires_at,
            "authority_granted": False,
            "external_action_authority_granted": False,
        }


class WorkspacePolicyProvider(Protocol):
    async def get_workspace_admission_policy_record(
        self, workspace_id: str
    ) -> Mapping[str, Any] | None:
        """Return the persisted policy record for one exact workspace."""


class StoreWorkspacePolicyProvider:
    """Read policy through the durable mission runtime store; never synthesize one."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def get_workspace_admission_policy_record(
        self, workspace_id: str
    ) -> Mapping[str, Any] | None:
        getter = getattr(self._store, "get_workspace_admission_policy_record", None)
        if not callable(getter):
            raise WorkspacePolicyUnavailable("workspace_policy_lookup_unavailable")
        return await getter(workspace_id)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _policy_pairs(policy: Mapping[str, Any]) -> set[tuple[str, str]]:
    return {
        (str(item["engine_id"]), str(item["capability"]))
        for item in policy.get("allowed_specialists", ())
    }


class WorkspaceAuthorizationGate:
    """One fail-closed authorization function for every specialist boundary."""

    def __init__(
        self,
        *,
        policy_provider: WorkspacePolicyProvider,
        adapters: Any,
        audit: Callable[[WorkspaceAuthorizationDecision], None] | None = None,
        decision_ttl_seconds: int = 300,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if isinstance(decision_ttl_seconds, bool) or not isinstance(decision_ttl_seconds, int):
            raise ValueError("workspace_authorization_decision_ttl_invalid")
        if not 1 <= decision_ttl_seconds <= 3600:
            raise ValueError("workspace_authorization_decision_ttl_invalid")
        self._policy_provider = policy_provider
        self._adapters = adapters
        self._audit = audit
        self._decision_ttl = timedelta(seconds=decision_ttl_seconds)
        self._now = now or (lambda: datetime.now(timezone.utc))

    async def authorize(
        self,
        *,
        boundary: str,
        workspace_id: str | None,
        mission_id: str | None,
        task_id: str | None,
        engine_id: str | None,
        capability: str | None,
        actor_id: str | None,
        mission_snapshot: Any | None = None,
    ) -> WorkspaceAuthorizationDecision:
        boundary_value = _text(boundary).lower()
        actor = _text(actor_id) or None
        workspace = _text(workspace_id) or None
        mission = _text(mission_id) or None
        task = _text(task_id) or None
        engine = _text(engine_id) or None
        capability_value = _text(capability) or None
        scope_type = _text(getattr(mission_snapshot, "scope_type", "") or "")
        if not scope_type:
            scope_type = WORKSPACE_SCOPE if workspace is not None else PLATFORM_SCOPE

        def decision(allowed: bool, reason: str, **extra: Any) -> WorkspaceAuthorizationDecision:
            value = WorkspaceAuthorizationDecision(
                allowed=allowed,
                reason=reason,
                boundary=boundary_value,
                scope_type=scope_type,
                workspace_id=workspace,
                mission_id=mission,
                task_id=task,
                engine_id=engine,
                capability=capability_value,
                actor_id=actor,
                **extra,
            )
            self._emit(value)
            return value

        if boundary_value not in AUTHORIZATION_BOUNDARIES:
            return decision(False, "authorization_boundary_invalid")
        if not actor:
            return decision(False, "actor_identity_missing")
        if not mission or not task or not engine or not capability_value:
            return decision(False, "specialist_identity_incomplete")

        if scope_type not in {WORKSPACE_SCOPE, PLATFORM_SCOPE}:
            return decision(False, "scope_type_invalid")

        if mission_snapshot is not None:
            snapshot_scope = _text(getattr(mission_snapshot, "scope_type", "") or "")
            snapshot_workspace = getattr(mission_snapshot, "workspace_id", None)
            snapshot_workspace = _text(snapshot_workspace) or None
            snapshot_task_ids = {
                str(value) for value in (getattr(mission_snapshot, "task_ids", ()) or ())
            }
            if snapshot_scope != scope_type:
                return decision(False, "mission_scope_mismatch")
            if snapshot_scope == WORKSPACE_SCOPE and snapshot_workspace != workspace:
                return decision(False, "cross_workspace_denied")
            if snapshot_scope == PLATFORM_SCOPE and snapshot_workspace is not None:
                return decision(False, "platform_mission_has_workspace")
            if task not in snapshot_task_ids:
                return decision(False, "task_not_in_mission")

        if scope_type == PLATFORM_SCOPE:
            if workspace is not None:
                return decision(False, "platform_scope_cannot_have_workspace")
            specialist_denial = self._specialist_denial(engine, capability_value)
            if specialist_denial:
                return decision(False, specialist_denial)
            adapter_scope = _text(getattr(self._adapter_for(engine), "scope_type", "") or "")
            if adapter_scope != PLATFORM_SCOPE:
                return decision(False, "platform_adapter_scope_mismatch")
            return decision(True, "platform_mission_authority_outside_workspace_policy")

        if workspace is None or workspace.lower() in RESERVED_WORKSPACE_IDS:
            return decision(False, "workspace_identity_missing")

        specialist_denial = self._specialist_denial(engine, capability_value)
        if specialist_denial:
            return decision(False, specialist_denial)

        try:
            record = await self._policy_provider.get_workspace_admission_policy_record(
                workspace
            )
        except Exception:
            return decision(False, "workspace_policy_unavailable")
        if record is None:
            return decision(False, "workspace_policy_missing")
        if not isinstance(record, Mapping):
            return decision(False, "workspace_policy_record_invalid")
        raw_policy = record.get("policy", record)
        revision = record.get("revision")
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 1
        ):
            return decision(False, "workspace_policy_revision_invalid")
        try:
            policy = validate_workspace_admission_policy(raw_policy)
        except MissionAdmissionPolicyError:
            return decision(False, "workspace_policy_invalid")
        if not policy["enabled"]:
            return decision(False, "workspace_policy_disabled")

        pairs = _policy_pairs(policy)
        if (engine, capability_value) not in pairs:
            if any(item[0] == engine for item in pairs):
                return decision(False, "capability_not_authorized")
            return decision(False, "specialist_not_authorized")

        now = self._now()
        return decision(
            True,
            "workspace_policy_authorized",
            policy_revision=revision,
            policy_updated_at=(
                str(record.get("updated_at")) if record.get("updated_at") else None
            ),
            expires_at=(now + self._decision_ttl).isoformat(),
        )

    async def require(self, **kwargs: Any) -> WorkspaceAuthorizationDecision:
        value = await self.authorize(**kwargs)
        if not value.allowed:
            raise WorkspaceAuthorizationDenied(value.reason, value)
        return value

    async def require_context(self, engine_id: str, context: Any) -> WorkspaceAuthorizationDecision:
        """Final registry boundary guard; policy cannot be skipped by a caller."""
        return await self.require(
            boundary="execute",
            workspace_id=getattr(context, "workspace_id", None),
            mission_id=getattr(context, "mission_id", None),
            task_id=getattr(context, "task_id", None),
            engine_id=engine_id,
            capability=getattr(context, "capability", None),
            actor_id="director_runtime",
            mission_snapshot=None,
        )

    def _adapter_for(self, engine_id: str) -> Any:
        try:
            return self._adapters.get(engine_id)
        except Exception:
            return None

    def _manifest_for(self, engine_id: str) -> Any:
        getter = getattr(self._adapters, "manifest_for", None)
        if not callable(getter):
            return None
        try:
            return getter(engine_id)
        except Exception:
            return None

    def _specialist_denial(self, engine_id: str, capability: str) -> str | None:
        manifest = self._manifest_for(engine_id)
        lifecycle = _text(getattr(manifest, "lifecycle", "") or "")
        if lifecycle in RETIRED_MANIFEST_STATES:
            return "specialist_retired"
        try:
            adapter = self._adapters.get(engine_id)
        except Exception as exc:
            if "specialist_manifest_not_selectable" in str(exc):
                return "specialist_retired"
            return "specialist_not_registered"
        if capability not in set(getattr(adapter, "capabilities", ()) or ()):
            return "capability_not_registered"
        side_effect_class = _text(getattr(manifest, "side_effect_class", "") or "")
        if side_effect_class == EXTERNAL_ACTION_SIDE_EFFECT:
            return "external_action_requires_decision_gate"
        return None

    def _emit(self, decision: WorkspaceAuthorizationDecision) -> None:
        payload = decision.to_dict()
        if decision.allowed:
            logger.info(
                "director_workspace_authorization_allowed",
                extra={"workspace_authorization": payload},
            )
        else:
            logger.warning(
                "director_workspace_authorization_denied",
                extra={"workspace_authorization": payload},
            )
        if self._audit is not None:
            self._audit(decision)


__all__ = [
    "AUTHORIZATION_BOUNDARIES",
    "EXTERNAL_ACTION_SIDE_EFFECT",
    "PLATFORM_SCOPE",
    "RETIRED_MANIFEST_STATES",
    "StoreWorkspacePolicyProvider",
    "WORKSPACE_SCOPE",
    "WorkspaceAuthorizationDecision",
    "WorkspaceAuthorizationDenied",
    "WorkspaceAuthorizationGate",
    "WorkspacePolicyProvider",
    "WorkspacePolicyUnavailable",
]
