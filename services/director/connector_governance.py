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
    if expires_at is None and getattr(approval, "decision_gate_verified", False) is True:
        return True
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
    decision_action: str = ""
    resource_id: str = ""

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
        if invocation.resource_id and (
            str(registered.social_account_id or "") != invocation.resource_id
        ):
            return ConnectorDecision(False, "connector_resource_binding_mismatch", invocation.invocation_id), ""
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
        risk = contract.risk_by_action.get(invocation.action)
        if risk not in {"low", "medium", "high", "critical"}:
            return ConnectorDecision(False, "connector_action_risk_not_declared", invocation.invocation_id), ""
        if invocation.risk != risk:
            return ConnectorDecision(False, "connector_risk_mismatch", invocation.invocation_id), risk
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
                invocation.decision_action,
                invocation.resource_id,
                ",".join(sorted(invocation.approval_ids)),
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


class DecisionGateConnectorApprovalAuthority:
    """Per-invocation adapter for an already-consumed Action Kernel decision."""

    def __init__(self, decision_gate: Any, invocation: ConnectorInvocation) -> None:
        self._gate = decision_gate
        self._invocation = invocation

    def get(self, approval_id: str) -> Any | None:
        if approval_id not in self._invocation.approval_ids:
            return None
        decision = self._gate.get(str(approval_id), fresh=True)
        if decision is None or getattr(decision, "approved", False) is not True:
            return None
        from core.decision_gate import DecisionSource
        if getattr(decision, "source", None) is not DecisionSource.DIRECTOR_AUTO:
            return None
        metadata = getattr(decision, "metadata", {}) or {}
        if (
            metadata.get("revoked") is True
            or metadata.get("revoked_at")
            or metadata.get("consumption_key") != self._invocation.invocation_id
            or metadata.get("consumed_workspace_id") != self._invocation.workspace_id
            or metadata.get("consumed_action") != self._invocation.decision_action
            or str(getattr(decision, "workspace_id", "")) != self._invocation.workspace_id
            or str(getattr(decision, "action_name", "")) != self._invocation.decision_action
        ):
            return None
        binding = metadata.get("decision_binding")
        if (
            not isinstance(binding, Mapping)
            or binding.get("kind") != "director_handoff"
            or binding.get("action_name") != self._invocation.decision_action
            or binding.get("workspace_id") != self._invocation.workspace_id
            or not str(binding.get("director_approval_id") or "").strip()
        ):
            return None
        approved_by = str(binding.get("approved_by") or "").strip()
        if not approved_by:
            return None
        expires_at = metadata.get("expires_at")
        if expires_at:
            try:
                from datetime import datetime
                expires_at = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return None
        return type("DecisionGateApproval", (), {
            "workspace_id": self._invocation.workspace_id,
            "scope": "sensitive_action",
            "subject_id": self._invocation.invocation_id,
            "approved_by": approved_by,
            "revoked_at": metadata.get("revoked_at"),
            "expires_at": expires_at,
            "decision_gate_verified": True,
        })()


class DatabaseConnectorPolicyResolver:
    """Resolve connector execution policy from the tenant-owned DB registries.

    The contract catalog is server-owned static policy. Connection grants and
    certification state are re-read from the authoritative database for every
    invocation, so process-local registration cannot outlive revocation.
    """

    def __init__(
        self,
        db: Any,
        *,
        contract_catalog: Mapping[str, ConnectorContract],
        approval_authority: ConnectorApprovalAuthority | None = None,
        decision_gate: Any | None = None,
    ) -> None:
        if db is None:
            raise ValueError("connector_policy_database_required")
        self._db = db
        self._catalog = dict(contract_catalog)
        self._approval_authority = approval_authority
        self._decision_gate = decision_gate

    @staticmethod
    def _one_row(query: Any) -> dict[str, Any] | None:
        result = query.maybe_single().execute()
        data = getattr(result, "data", None)
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _certification_is_current(row: Mapping[str, Any], spec: ConnectorContract) -> bool:
        from datetime import datetime, timezone

        if (
            str(row.get("registry_state") or "").lower() != "active"
            or str(row.get("certification_status") or "").lower() != "pass"
            or row.get("live_provider_verified") is not True
            or str(row.get("connector_version") or "") != spec.version
            or not str(row.get("certification_version") or "").strip()
            or not str(row.get("evidence_ref") or "").strip()
        ):
            return False
        fingerprint = str(row.get("certification_fingerprint") or "")
        if len(fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in fingerprint):
            return False
        try:
            certified_at = datetime.fromisoformat(
                str(row.get("certified_at") or "").replace("Z", "+00:00")
            )
            if certified_at.tzinfo is None:
                return False
            expires_raw = row.get("expires_at")
            if expires_raw:
                expires_at = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
                if expires_at.tzinfo is None or datetime.now(timezone.utc) >= expires_at:
                    return False
        except (TypeError, ValueError):
            return False
        return True

    def __call__(self, invocation: ConnectorInvocation) -> ConnectorDecision:
        spec = self._catalog.get(invocation.connector_key)
        if spec is None or spec.connector_key != invocation.connector_key:
            return ConnectorDecision(False, "connector_contract_not_configured", invocation.invocation_id)
        try:
            connection_row = self._one_row(
                self._db.table("integration_connections")
                .select("*")
                .eq("workspace_id", invocation.workspace_id)
                .eq("connector_key", invocation.connector_key)
            )
            if not connection_row:
                return ConnectorDecision(False, "connector_not_registered_for_workspace", invocation.invocation_id)
            connection_id = str(connection_row.get("id") or "")
            if not connection_id:
                return ConnectorDecision(False, "connector_connection_identity_missing", invocation.invocation_id)
            if invocation.resource_id and (
                str(connection_row.get("social_account_id") or "") != invocation.resource_id
            ):
                return ConnectorDecision(False, "connector_resource_binding_mismatch", invocation.invocation_id)
            registry_row = self._one_row(
                self._db.table("connector_certification_registry")
                .select("*")
                .eq("workspace_id", invocation.workspace_id)
                .eq("connection_id", connection_id)
                .eq("connector_key", invocation.connector_key)
            )
            if not registry_row:
                return ConnectorDecision(False, "connector_certification_not_registered", invocation.invocation_id)
            if invocation.resource_id and (
                str(registry_row.get("social_account_id") or "") != invocation.resource_id
                or str(registry_row.get("brand_id") or "")
                != str(connection_row.get("brand_id") or "")
            ):
                return ConnectorDecision(False, "connector_certification_resource_binding_mismatch", invocation.invocation_id)

            raw_capabilities = connection_row.get("granted_capabilities") or []
            if not isinstance(raw_capabilities, (list, tuple)) or any(
                not isinstance(value, str) for value in raw_capabilities
            ):
                return ConnectorDecision(False, "connector_capabilities_invalid", invocation.invocation_id)
            certified = self._certification_is_current(registry_row, spec)
            connection = IntegrationConnection(
                workspace_id=invocation.workspace_id,
                connector_key=invocation.connector_key,
                state=ConnectionState(str(connection_row.get("state") or "")),
                granted_capabilities=tuple(raw_capabilities),
                autonomy_mode=AutonomyMode(str(connection_row.get("autonomy_mode") or "")),
                connection_id=connection_id,
                brand_id=connection_row.get("brand_id"),
                social_account_id=connection_row.get("social_account_id"),
            )
            contract = ConnectorContract(
                connector_key=spec.connector_key,
                provider=spec.provider,
                version=spec.version,
                capabilities=spec.capabilities,
                inbound_events=spec.inbound_events,
                outbound_actions=spec.outbound_actions,
                authentication_method=spec.authentication_method,
                risk_by_action=dict(spec.risk_by_action),
                requires_reconciliation=spec.requires_reconciliation,
                tenant_scoped=spec.tenant_scoped,
                certified=certified,
            )
            approval_authority = self._approval_authority
            if (
                approval_authority is None
                and self._decision_gate is not None
                and invocation.risk in {"high", "critical"}
            ):
                approval_authority = DecisionGateConnectorApprovalAuthority(
                    self._decision_gate, invocation
                )
            governance = ConnectorGovernance(
                approval_authority=approval_authority
            )
            governance.register(contract, connection)
            return governance.authorize(invocation, connection=connection)
        except Exception:
            # DB errors, malformed states and registry contract drift all deny.
            return ConnectorDecision(
                False, "connector_policy_registry_unavailable", invocation.invocation_id
            )


__all__ = [
    "ConnectorDecision",
    "ConnectorGovernance",
    "ConnectorGovernanceError",
    "ConnectorInvocation",
    "DatabaseConnectorPolicyResolver",
    "DecisionGateConnectorApprovalAuthority",
]
