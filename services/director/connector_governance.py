"""Connector registration and outbound-action governance.

Connectors are tenant-scoped and certified before execution. An invocation
must match the registered contract, the workspace connection, granted
capabilities and the action risk policy. High-risk actions need approval.
Governance never performs the provider call and never grants authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from services.business_integration_platform import (
    AutonomyMode,
    ConnectionState,
    ConnectorContract,
    IntegrationConnection,
)


class ConnectorGovernanceError(ValueError):
    pass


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
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "invocation_id": self.invocation_id,
            "requires_approval": self.requires_approval,
            "requires_reconciliation": self.requires_reconciliation,
            "execution_authority_granted": False,
        }


class ConnectorGovernance:
    def __init__(self) -> None:
        self._contracts: dict[tuple[str, str], ConnectorContract] = {}
        self._connector_keys: set[str] = set()
        self._connections: dict[tuple[str, str], IntegrationConnection] = {}
        self._seen: set[tuple[str, str]] = set()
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

    def authorize(
        self,
        invocation: ConnectorInvocation,
        *,
        connection: IntegrationConnection | None = None,
    ) -> ConnectorDecision:
        if invocation.connector_key not in self._connector_keys:
            return ConnectorDecision(False, "connector_unknown", invocation.invocation_id)
        contract = self._contracts.get((invocation.workspace_id, invocation.connector_key))
        registered = self._connections.get((invocation.workspace_id, invocation.connector_key))
        if contract is None or registered is None:
            return ConnectorDecision(False, "connector_not_registered_for_workspace", invocation.invocation_id)
        if connection is not None and connection.connection_id != registered.connection_id:
            return ConnectorDecision(False, "connector_connection_mismatch", invocation.invocation_id)
        if contract.connector_key != invocation.connector_key:
            return ConnectorDecision(False, "connector_contract_mismatch", invocation.invocation_id)
        if registered.state in {
            ConnectionState.SUSPENDED,
            ConnectionState.REVOKED,
            ConnectionState.DEGRADED,
        }:
            return ConnectorDecision(False, "connector_connection_not_usable", invocation.invocation_id)
        if invocation.action not in contract.outbound_actions:
            return ConnectorDecision(False, "connector_action_not_declared", invocation.invocation_id)
        if invocation.action not in registered.granted_capabilities:
            return ConnectorDecision(False, "connector_capability_not_granted", invocation.invocation_id)
        if registered.autonomy_mode == AutonomyMode.EXECUTE and not contract.certified:
            return ConnectorDecision(False, "connector_execution_requires_certification", invocation.invocation_id)
        risk = contract.risk_by_action.get(invocation.action, invocation.risk)
        if risk in {"high", "critical"} and not invocation.approval_ids:
            return ConnectorDecision(
                False,
                "connector_action_requires_approval",
                invocation.invocation_id,
                requires_approval=True,
            )
        if (invocation.workspace_id, invocation.idempotency_key) in self._seen:
            return ConnectorDecision(True, "connector_idempotent_replay", invocation.invocation_id)
        self._seen.add((invocation.workspace_id, invocation.idempotency_key))
        self._audit.append(
            {
                "event": "connector.authorized",
                "invocation": invocation.__dict__,
                "contract_version": contract.version,
            }
        )
        return ConnectorDecision(True, "connector_authorized", invocation.invocation_id)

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
