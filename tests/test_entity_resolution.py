"""Deterministic, workspace-scoped entity resolution."""
from __future__ import annotations

import pytest

from services.entity_resolution import (
    EntityAlias,
    EntityConflict,
    EntityContractError,
    EntityRef,
    EntityResolver,
    normalize_attribute,
)


def _resolver() -> EntityResolver:
    resolver = EntityResolver()
    resolver.register(
        EntityRef("workspace-a", "customer", "cust-1"),
        aliases=[EntityAlias("crm", "acct-9", "customer")],
        attributes={"email": "Ada@Example.com", "phone": "+1 (555) 010-2000"},
    )
    return resolver


def test_exact_identifier_wins():
    result = _resolver().resolve(workspace_id="workspace-a", kind="customer", entity_id="cust-1")

    assert result.resolved is True
    assert result.method == "exact_id"
    assert result.confidence == 1.0
    assert result.entity == EntityRef("workspace-a", "customer", "cust-1")


def test_alias_resolves_across_systems():
    result = _resolver().resolve(
        workspace_id="workspace-a", kind="customer", aliases=[EntityAlias("crm", "acct-9", "customer")]
    )

    assert result.resolved is True
    assert result.method == "alias"
    assert result.entity.entity_id == "cust-1"


def test_attribute_match_is_normalised():
    result = _resolver().resolve(workspace_id="workspace-a", kind="customer", attributes={"email": "  ada@example.COM "})

    assert result.resolved is True
    assert result.method == "attribute"
    assert result.entity.entity_id == "cust-1"


def test_phone_is_normalised_to_digits():
    assert normalize_attribute("phone", "+1 (555) 010-2000") == "15550102000"


def test_resolution_never_crosses_workspace():
    result = _resolver().resolve(workspace_id="workspace-b", kind="customer", attributes={"email": "ada@example.com"})

    assert result.resolved is False
    assert result.method == "none"
    assert result.entity is None


def test_ambiguity_is_reported_and_never_merged():
    resolver = EntityResolver()
    resolver.register(EntityRef("workspace-a", "customer", "cust-1"), attributes={"name": "Ada Lovelace"})
    resolver.register(EntityRef("workspace-a", "customer", "cust-2"), attributes={"name": "Ada Lovelace"})

    result = resolver.resolve(workspace_id="workspace-a", kind="customer", attributes={"name": "ada lovelace"})

    assert result.resolved is False
    assert result.method == "ambiguous"
    assert [candidate.entity_id for candidate in result.candidates] == ["cust-1", "cust-2"]


def test_alias_collision_between_entities_is_a_conflict():
    resolver = EntityResolver()
    resolver.register(EntityRef("workspace-a", "customer", "cust-1"), aliases=[EntityAlias("crm", "acct-9", "customer")])

    with pytest.raises(EntityConflict) as excinfo:
        resolver.register(EntityRef("workspace-a", "customer", "cust-2"), aliases=[EntityAlias("crm", "acct-9", "customer")])

    assert excinfo.value.reason == "alias_bound_to_other_entity"


def test_registering_the_same_entity_twice_is_idempotent():
    resolver = _resolver()
    resolver.register(
        EntityRef("workspace-a", "customer", "cust-1"),
        aliases=[EntityAlias("crm", "acct-9", "customer")],
        attributes={"email": "ada@example.com"},
    )

    result = resolver.resolve(workspace_id="workspace-a", kind="customer", entity_id="cust-1")

    assert result.resolved is True


def test_unsupported_attribute_key_fails_closed():
    with pytest.raises(EntityContractError) as excinfo:
        normalize_attribute("bio", "anything")

    assert excinfo.value.reason == "attribute_key_unsupported"


def test_alias_kind_must_match_entity_kind():
    with pytest.raises(EntityContractError) as excinfo:
        EntityResolver().register(
            EntityRef("workspace-a", "customer", "cust-1"), aliases=[EntityAlias("crm", "acct-9", "order")]
        )

    assert excinfo.value.reason == "alias_kind_mismatch"


def test_operator_view_exposes_provenance():
    view = _resolver().resolve(
        workspace_id="workspace-a", kind="customer", aliases=[EntityAlias("crm", "acct-9", "customer")]
    ).to_operator_view()

    assert view["resolved"] is True
    assert view["provenance"] == ["alias:cust-1"]
    assert view["entity"]["entity_id"] == "cust-1"
