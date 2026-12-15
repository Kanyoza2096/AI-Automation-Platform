"""Feature-gated WP15 connector runtime composition tests."""
from __future__ import annotations

import pytest

from services.director.connector_policy_runtime import (
    CONNECTOR_GOVERNANCE_ENV,
    build_connector_policy_resolver,
    connector_governance_enabled,
    facebook_messaging_contract,
)


def test_connector_governance_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv(CONNECTOR_GOVERNANCE_ENV, raising=False)

    assert connector_governance_enabled() is False
    assert build_connector_policy_resolver(object()) is None


def test_facebook_messaging_contract_requires_new_live_certification_and_grant():
    contract = facebook_messaging_contract()

    assert contract.connector_key == "facebook"
    assert contract.version == "1.1.0"
    assert contract.outbound_actions == ("send_message",)
    assert contract.risk_by_action == {"send_message": "medium"}
    assert contract.certified is False


def test_enabled_runtime_requires_durable_database(monkeypatch):
    monkeypatch.setenv(CONNECTOR_GOVERNANCE_ENV, "true")

    with pytest.raises(RuntimeError, match="durable_database"):
        build_connector_policy_resolver(None)


def test_enabled_runtime_builds_database_resolver_from_server_catalog(monkeypatch):
    from services.director.connector_governance import DatabaseConnectorPolicyResolver

    monkeypatch.setenv(CONNECTOR_GOVERNANCE_ENV, "true")
    db = object()
    resolver = build_connector_policy_resolver(db, decision_gate=object())

    assert isinstance(resolver, DatabaseConnectorPolicyResolver)
    assert resolver._catalog["facebook"].version == "1.1.0"
