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
