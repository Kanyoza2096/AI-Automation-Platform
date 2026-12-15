"""Feature-gated production composition for Action Kernel connector policy.

The default is disabled. Enabling requires a durable DB, a current
workspace-owned connector certification at the new contract version, explicit
resource capability grants, and the shared requester-context HMAC secret.
"""
from __future__ import annotations

import os
from typing import Any


CONNECTOR_GOVERNANCE_ENV = "KDO_ACTION_KERNEL_CONNECTOR_GOVERNANCE_ENABLED"


def connector_governance_enabled() -> bool:
    return str(os.getenv(CONNECTOR_GOVERNANCE_ENV) or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def facebook_messaging_contract():
    """Server-owned policy for the first connector action wired to the kernel.

    Version 1.1.0 intentionally requires fresh provider-live certification.
    Existing 1.0.0 registry rows do not silently inherit send-message authority.
    """
    from services.business_integration_platform import ConnectorContract

    return ConnectorContract(
        connector_key="facebook",
        provider="facebook",
        version="1.1.0",
        capabilities=("send_message",),
        inbound_events=(),
        outbound_actions=("send_message",),
        authentication_method="oauth2",
        risk_by_action={"send_message": "medium"},
        requires_reconciliation=True,
        tenant_scoped=True,
        certified=False,
    )


def server_owned_connector_contract_catalog() -> dict[str, Any]:
    return {"facebook": facebook_messaging_contract()}


def build_connector_policy_resolver(db: Any, *, decision_gate: Any | None = None):
    """Build a fresh DB-backed resolver only when the explicit flag is enabled."""
    if not connector_governance_enabled():
        return None
    if db is None:
        raise RuntimeError("connector_governance_requires_durable_database")
    from core.decision_gate import decision_gate as shared_decision_gate
    from services.director.connector_governance import DatabaseConnectorPolicyResolver

    return DatabaseConnectorPolicyResolver(
        db,
        contract_catalog=server_owned_connector_contract_catalog(),
        decision_gate=decision_gate or shared_decision_gate,
    )
