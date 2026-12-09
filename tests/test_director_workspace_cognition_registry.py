"""Tests for explicit, isolated workspace cognition registry ownership."""

import pytest

from services.director.cognition.engine import DirectorCognitionEngine
from services.director.cognition.workspace_registry import WorkspaceCognitionRegistry


def test_registry_returns_one_isolated_engine_per_workspace():
    registry = WorkspaceCognitionRegistry()
    a1 = registry.get_or_create("workspace-a")
    a2 = registry.get_or_create("workspace-a")
    b = registry.get_or_create("workspace-b")

    assert a1 is a2
    assert a1 is not b
    assert a1.workspace_id == "workspace-a"
    assert b.workspace_id == "workspace-b"
    assert a1.scope_type == b.scope_type == "workspace"


def test_registry_rejects_missing_and_reserved_workspace_ids():
    registry = WorkspaceCognitionRegistry()
    for invalid in ("", "platform", "unbound", "legacy_unclassified"):
        with pytest.raises(ValueError, match="concrete authenticated workspace_id"):
            registry.get_or_create(invalid)


def test_registry_is_bounded_and_does_not_evict_another_workspace():
    registry = WorkspaceCognitionRegistry(max_engines=1)
    a = registry.get_or_create("workspace-a")
    with pytest.raises(RuntimeError, match="capacity reached"):
        registry.get_or_create("workspace-b")
    assert registry.get("workspace-a") is a
    assert registry.workspace_ids() == ("workspace-a",)


def test_registry_release_is_explicit_and_does_not_affect_other_workspaces():
    registry = WorkspaceCognitionRegistry()
    a = registry.get_or_create("workspace-a")
    b = registry.get_or_create("workspace-b")

    assert registry.release("workspace-a") is True
    assert registry.release("workspace-a") is False
    assert registry.get("workspace-a") is None
    assert registry.get("workspace-b") is b
    assert len(registry) == 1


def test_registry_rejects_factory_that_returns_wrong_workspace():
    registry = WorkspaceCognitionRegistry(
        engine_factory=lambda **kwargs: DirectorCognitionEngine(workspace_id="workspace-wrong")
    )
    with pytest.raises(ValueError, match="mismatched ownership"):
        registry.get_or_create("workspace-a")
    assert len(registry) == 0



def test_registry_lease_prevents_release_until_assessment_finishes():
    registry = WorkspaceCognitionRegistry()
    with registry.lease("workspace-a") as engine:
        assert registry.get("workspace-a") is engine
        assert registry.release("workspace-a") is False
        assert registry.release_inactive([]) == ()
    assert registry.release_inactive([]) == ("workspace-a",)
    assert registry.get("workspace-a") is None


def test_registry_reconciliation_keeps_active_workspaces_and_releases_only_inactive():
    registry = WorkspaceCognitionRegistry()
    active = registry.get_or_create("workspace-active")
    registry.get_or_create("workspace-archived")

    released = registry.release_inactive(["workspace-active"])

    assert released == ("workspace-archived",)
    assert registry.get("workspace-active") is active
    assert registry.get("workspace-archived") is None


def test_registry_reconciliation_rejects_non_collection_or_reserved_active_ids():
    registry = WorkspaceCognitionRegistry()
    with pytest.raises(ValueError, match="collection"):
        registry.release_inactive("workspace-a")
    with pytest.raises(ValueError, match="concrete authenticated workspace_id"):
        registry.release_inactive(["platform"])
