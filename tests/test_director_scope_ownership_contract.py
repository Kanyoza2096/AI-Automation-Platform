"""Regression tests for Director platform/workspace ownership normalization."""

from services.director.stores import _cognition_scope_fields


def test_explicit_workspace_scope_requires_a_concrete_non_reserved_id():
    assert _cognition_scope_fields({"scope_type": "workspace", "workspace_id": "ws-a"}) == ("workspace", "ws-a")
    assert _cognition_scope_fields({"scope_type": "workspace"}) is None
    assert _cognition_scope_fields({"scope_type": "workspace", "workspace_id": "platform"}) is None
    assert _cognition_scope_fields({"scope_type": "workspace", "workspace_id": "unbound"}) is None


def test_platform_scope_cannot_carry_workspace_identity():
    assert _cognition_scope_fields({"scope_type": "platform"}) == ("platform", None)
    assert _cognition_scope_fields({"scope_type": "platform", "workspace_id": "ws-a"}) is None


def test_legacy_records_remain_unclassified_instead_of_becoming_platform():
    assert _cognition_scope_fields({}) == ("legacy_unclassified", None)
    assert _cognition_scope_fields({"scope_type": "legacy_unclassified"}) == ("legacy_unclassified", None)


def test_unknown_scope_values_fail_closed():
    assert _cognition_scope_fields({"scope_type": "tenant", "workspace_id": "ws-a"}) is None
    assert _cognition_scope_fields({"scope_type": "tenant"}) is None


def test_trace_scope_can_be_inferred_only_from_consistent_task_candidates():
    payload = {
        "candidates": [
            {"kind": "task", "scope_type": "workspace", "workspace_id": "ws-a"},
            {"kind": "task", "scope_type": "workspace", "workspace_id": "ws-a"},
        ]
    }
    assert _cognition_scope_fields(payload) == ("workspace", "ws-a")


def test_conflicting_candidate_scope_is_not_assigned_to_a_workspace():
    payload = {
        "candidates": [
            {"kind": "task", "scope_type": "workspace", "workspace_id": "ws-a"},
            {"kind": "task", "scope_type": "workspace", "workspace_id": "ws-b"},
        ]
    }
    assert _cognition_scope_fields(payload) == ("legacy_unclassified", None)


def test_reserved_workspace_sentinels_are_rejected_case_insensitively():
    for reserved in ("PLATFORM", "UnBound", "legacy_unclassified"):
        assert _cognition_scope_fields({"workspace_id": reserved}) is None
