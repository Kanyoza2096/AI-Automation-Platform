"""Connector registration and outbound-action governance.

Connectors are tenant-scoped and certified before execution. An invocation
must match the registered contract, the workspace connection, granted
capabilities and the action risk policy. High-risk actions need approval.
Governance never performs the provider call and never grants authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from services.business_integration_platform import (
    AutonomyMode,
    ConnectionState,
    ConnectorContract,
    IntegrationConnection,
)


class ConnectorGovernanceError(ValueError):
    pass


class ConnectorApprovalAuthority(Protocol):
    def get(self, approval_id: str) -> Any | None: ...


def _approval_is_valid(
    approval: Any,
    *,
    invocation: ConnectorInvocation,
    now: datetime,
) -> bool:
    if approval is None:
        return False
    if str(getattr(approval, "workspace_id", "") or "").strip() != invocation.workspace_id:
        return False
    scope = getattr(approval, "scope", None)
    if str(scope or "") != "sensitive_action":
        return False
    if str(getattr(approval, "subject_id", "") or "").strip() != invocation.invocation_id:
        return False
    approved_by = str(getattr(approval, "approved_by", "") or "").strip()
    if not approved_by or approved_by == invocation.requested_by:
        return False
    if getattr(approval, "revoked_at", None) is not None:
        return False
    expires_at = getattr(approval, "expires_at", None)
    if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
        return False
    return now < expires_at.astimezone(timezone.utc)


@dataclass(frozen=True)
class ConnectorInvocation:
    invocation_id: str
    workspace_id: str
    connector_key: str
    action: str
    requested_by: str
    idempotency_key: str
    payload_hash: str
    risk: str = "low"
    approval_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "invocation_id",
            "workspace_id",
            "connector_key",
            "action",
            "requested_by",
            "idempotency_key",
        ):
            value = str(getattr(self, name) or "").strip()
            if not value:
                raise ConnectorGovernanceError(f"connector_invocation_{name}_required")
            object.__setattr__(self, name, value)
        if not str(self.payload_hash or "").startswith("sha256:"):
            raise ConnectorGovernanceError("connector_payload_hash_must_be_sha256")
        if self.risk not in {"low", "medium", "high", "critical"}:
            raise ConnectorGovernanceError("connector_risk_invalid")


@dataclass(frozen=True)
class ConnectorDecision:
    allowed: bool
    reason: str
    invocation_id: str
    requires_approval: bool = False
    requires_reconciliation: bool = False
    replayed: bool = False
    safe_to_replay: bool = False
    authorization_granted: bool = False
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "invocation_id": self.invocation_id,
            "requires_approval": self.requires_approval,
            "requires_reconciliation": self.requires_reconciliation,
            "replayed": self.replayed,
            "safe_to_replay": self.safe_to_replay,
            "authorization_granted": self.authorization_granted,
            "execution_authority_granted": False,
        }


class ConnectorGovernance:
    @staticmethod
    def classify_action_risk(contract: ConnectorContract, action: str) -> str:
        """Return only the risk declared by the registered connector contract."""
        if not isinstance(contract, ConnectorContract):
            raise ConnectorGovernanceError("connector_contract_required")
        action_name = str(action or "").strip()
        if not action_name or action_name not in contract.outbound_actions:
            raise ConnectorGovernanceError("connector_action_not_declared")
        risk = contract.risk_by_action.get(action_name)
        if risk not in {"low", "medium", "high", "critical"}:
            raise ConnectorGovernanceError("connector_action_risk_not_declared")
        return str(risk)

    @staticmethod
    def validate_bound_connection(
        *,
        contract: ConnectorContract,
        connection: IntegrationConnection,
        workspace_id: str,
        action: str,
        capability: str | None = None,
    ) -> str:
        """Stateless WP-15 check for the exact V69 runtime binding."""
        workspace = str(workspace_id or "").strip()
        if (
            not isinstance(connection, IntegrationConnection)
            or connection.workspace_id != workspace
            or contract.connector_key != connection.connector_key
        ):
            raise ConnectorGovernanceError("connector_connection_mismatch")
        if not contract.tenant_scoped:
            raise ConnectorGovernanceError("connector_not_tenant_scoped")
        if connection.state != ConnectionState.EXECUTION_ENABLED:
            raise ConnectorGovernanceError("connector_execution_not_enabled")
        if connection.autonomy_mode != AutonomyMode.EXECUTE:
            raise ConnectorGovernanceError("connector_execution_not_enabled")
        if not contract.certified:
            raise ConnectorGovernanceError("connector_execution_requires_certification")
        capability_name = str(capability or action or "").strip()
        if not contract.supports(capability_name):
            raise ConnectorGovernanceError("connector_capability_not_declared")
        if not connection.has_capability(capability_name):
            raise ConnectorGovernanceError("connector_capability_not_granted")
        return ConnectorGovernance.classify_action_risk(contract, action)

    def __init__(
        self, *, approval_authority: ConnectorApprovalAuthority | None = None
    ) -> None:
        self._contracts: dict[tuple[str, str], ConnectorContract] = {}
        self._connector_keys: set[str] = set()
        self._connections: dict[tuple[str, str], IntegrationConnection] = {}
        self._authorized: dict[tuple[str, str], tuple[ConnectorInvocation, str]] = {}
        self._approval_authority = approval_authority
        self._audit: list[dict[str, Any]] = []

    def register(
        self,
        contract: ConnectorContract,
        connection: IntegrationConnection,
    ) -> None:
        if not contract.tenant_scoped:
            raise ConnectorGovernanceError("connector_not_tenant_scoped")
        if contract.connector_key != connection.connector_key:
            raise ConnectorGovernanceError("connector_contract_connection_mismatch")
        if not contract.certified and connection.state == ConnectionState.EXECUTION_ENABLED:
            raise ConnectorGovernanceError("connector_execution_requires_certification")
        key = (connection.workspace_id, contract.connector_key)
        existing = self._connections.get(key)
        if existing is not None and existing.connection_id != connection.connection_id:
            raise ConnectorGovernanceError("connector_workspace_rebinding_denied")
        self._contracts[(connection.workspace_id, contract.connector_key)] = contract
        self._connector_keys.add(contract.connector_key)
        self._connections[key] = connection

    def _valid_approval_ids(
        self, invocation: ConnectorInvocation, *, now: datetime
    ) -> tuple[str, ...]:
        if self._approval_authority is None:
            return ()
        valid: list[str] = []
        for approval_id in invocation.approval_ids:
            approval = self._approval_authority.get(approval_id)
            if _approval_is_valid(approval, invocation=invocation, now=now):
                valid.append(str(approval_id))
        return tuple(valid)

    def _evaluate(
        self,
        invocation: ConnectorInvocation,
        *,
        connection: IntegrationConnection | None,
        now: datetime,
    ) -> tuple[ConnectorDecision | None, str]:
        if invocation.connector_key not in self._connector_keys:
            return ConnectorDecision(False, "connector_unknown", invocation.invocation_id), ""
        contract = self._contracts.get((invocation.workspace_id, invocation.connector_key))
        registered = self._connections.get((invocation.workspace_id, invocation.connector_key))
        if contract is None or registered is None:
            return ConnectorDecision(False, "connector_not_registered_for_workspace", invocation.invocation_id), ""
        if connection is not None and connection.connection_id != registered.connection_id:
            return ConnectorDecision(False, "connector_connection_mismatch", invocation.invocation_id), ""
        if contract.connector_key != invocation.connector_key:
            return ConnectorDecision(False, "connector_contract_mismatch", invocation.invocation_id), ""
        if registered.state in {
            ConnectionState.SUSPENDED,
            ConnectionState.REVOKED,
            ConnectionState.DEGRADED,
        }:
            return ConnectorDecision(False, "connector_connection_not_usable", invocation.invocation_id), ""
        if registered.state != ConnectionState.EXECUTION_ENABLED:
            return ConnectorDecision(False, "connector_execution_not_enabled", invocation.invocation_id), ""
        if registered.autonomy_mode != AutonomyMode.EXECUTE:
            return ConnectorDecision(False, "connector_execution_not_enabled", invocation.invocation_id), ""
        if not contract.certified:
            return ConnectorDecision(False, "connector_execution_requires_certification", invocation.invocation_id), ""
        if invocation.action not in contract.outbound_actions:
            return ConnectorDecision(False, "connector_action_not_declared", invocation.invocation_id), ""
        if invocation.action not in registered.granted_capabilities:
            return ConnectorDecision(False, "connector_capability_not_granted", invocation.invocation_id), ""
        try:
            risk = self.classify_action_risk(contract, invocation.action)
        except ConnectorGovernanceError:
            return ConnectorDecision(False, "connector_action_risk_not_declared", invocation.invocation_id), ""
        if risk in {"high", "critical"}:
            if not invocation.approval_ids:
                return ConnectorDecision(
                    False,
                    "connector_action_requires_approval",
                    invocation.invocation_id,
                    requires_approval=True,
                ), risk
            if self._approval_authority is None:
                return ConnectorDecision(
                    False,
                    "connector_approval_authority_unavailable",
                    invocation.invocation_id,
                    requires_approval=True,
                ), risk
            if not self._valid_approval_ids(invocation, now=now):
                return ConnectorDecision(
                    False,
                    "connector_approval_invalid",
                    invocation.invocation_id,
                    requires_approval=True,
                ), risk
        return None, risk

    @staticmethod
    def _fingerprint(invocation: ConnectorInvocation) -> str:
        return "|".join(
            (
                invocation.invocation_id,
                invocation.workspace_id,
                invocation.connector_key,
                invocation.action,
                invocation.requested_by,
                invocation.payload_hash,
                invocation.risk,
            )
        )

    def authorize(
        self,
        invocation: ConnectorInvocation,
        *,
        connection: IntegrationConnection | None = None,
        now: datetime | None = None,
    ) -> ConnectorDecision:
        current = now or datetime.now(timezone.utc)
        key = (invocation.workspace_id, invocation.idempotency_key)
        fingerprint = self._fingerprint(invocation)
        existing = self._authorized.get(key)
        if existing is not None:
            prior, prior_fingerprint = existing
            if prior_fingerprint != fingerprint:
                return ConnectorDecision(
                    False, "connector_idempotency_conflict", invocation.invocation_id
                )
            denial, _ = self._evaluate(
                prior, connection=connection, now=current
            )
            if denial is not None:
                return ConnectorDecision(
                    False,
                    "connector_replay_authorization_invalid",
                    invocation.invocation_id,
                    requires_approval=denial.requires_approval,
                    replayed=True,
                )
            return ConnectorDecision(
                False,
                "connector_idempotent_replay",
                invocation.invocation_id,
                replayed=True,
                safe_to_replay=True,
            )
        denial, _ = self._evaluate(invocation, connection=connection, now=current)
        if denial is not None:
            return denial
        self._authorized[key] = (invocation, fingerprint)
        contract = self._contracts[(invocation.workspace_id, invocation.connector_key)]
        self._audit.append(
            {
                "event": "connector.authorized",
                "invocation": invocation.__dict__,
                "contract_version": contract.version,
            }
        )
        return ConnectorDecision(
            True,
            "connector_authorized",
            invocation.invocation_id,
            authorization_granted=True,
        )

    def record_outcome(
        self,
        invocation: ConnectorInvocation,
        *,
        status: str,
        detail: Mapping[str, Any] | None = None,
    ) -> ConnectorDecision:
        if status not in {"success", "failed", "uncertain", "denied"}:
            raise ConnectorGovernanceError("connector_outcome_status_invalid")
        decision = ConnectorDecision(
            status in {"success", "uncertain"},
            f"connector_outcome_{status}",
            invocation.invocation_id,
            requires_reconciliation=status == "uncertain",
        )
        self._audit.append(
            {
                "event": "connector.outcome",
                "invocation_id": invocation.invocation_id,
                "status": status,
                "detail": dict(detail or {}),
            }
        )
        return decision

    def revoke(self, workspace_id: str, connector_key: str) -> None:
        key = (str(workspace_id or "").strip(), str(connector_key or "").strip())
        connection = self._connections.get(key)
        if connection is None:
            raise ConnectorGovernanceError("connector_not_registered_for_workspace")
        self._connections[key] = IntegrationConnection(
            workspace_id=connection.workspace_id,
            connector_key=connection.connector_key,
            state=ConnectionState.REVOKED,
            granted_capabilities=(),
            autonomy_mode=AutonomyMode.OBSERVE,
            connection_id=connection.connection_id,
        )

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit)


__all__ = [
    "ConnectorDecision",
    "ConnectorGovernance",
    "ConnectorGovernanceError",
    "ConnectorInvocation",
]
