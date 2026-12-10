import pytest
from types import SimpleNamespace

from fastapi import HTTPException

from services.director.workload_identity_api import (
    _human_workspace_operator,
    _route_policy,
)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/status", "director:read"),
        ("GET", "/missions", "director:read"),
        ("POST", "/workload/resource-nonce", "director:read"),
        ("POST", "/strategic-plans/plan-123/stage", "director:dispatch"),
    ],
)
def test_workload_route_allowlist(method, path, expected):
    assert _route_policy(method, path) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/admission/approvals"),
        ("POST", "/admission/approvals/approval-1/revoke"),
        ("POST", "/missions/mission-1/execute"),
        ("POST", "/missions/mission-1/complete"),
        ("POST", "/agents/agent-1/execute"),
        ("POST", "/platform/cognition/authority/mode"),
        ("POST", "/strategic-plans/plan-1/approve"),
        ("POST", "/connectors/facebook/publish"),
        ("DELETE", "/missions/mission-1"),
        ("GET", "/engineering-awareness"),
    ],
)
def test_workload_route_allowlist_denies_unapproved_authority(method, path):
    assert _route_policy(method, path) is None


def test_human_enrollment_requires_verified_owner_or_admin():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human",
                auth_method="supabase_jwt",
                species_privileges=False,
                workspace_id="workspace-a",
                principal_id="human-1",
                role="owner",
            ),
            auth_identity=SimpleNamespace(valid=True),
        )
    )
    assert _human_workspace_operator(request) == ("workspace-a", "human-1")


@pytest.mark.parametrize(
    "context",
    [
        SimpleNamespace(principal_type="agent", auth_method="workload_token", species_privileges=False,
                        workspace_id="workspace-a", principal_id="agent-a", role="owner"),
        SimpleNamespace(principal_type="human", auth_method="api_key", species_privileges=False,
                        workspace_id="workspace-a", principal_id="human-1", role="owner"),
        SimpleNamespace(principal_type="human", auth_method="supabase_jwt", species_privileges=False,
                        workspace_id="workspace-a", principal_id="human-1", role="viewer"),
        SimpleNamespace(principal_type="human", auth_method="supabase_jwt", species_privileges=True,
                        workspace_id="workspace-a", principal_id="human-1", role="owner"),
    ],
)
def test_human_enrollment_rejects_non_human_or_insufficient_context(context):
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=context,
            auth_identity=SimpleNamespace(valid=True),
        )
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403


def test_human_enrollment_rejects_missing_verified_auth_identity():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human", auth_method="supabase_jwt",
                species_privileges=False, workspace_id="workspace-a",
                principal_id="human-1", role="owner",
            ),
            auth_identity=None,
        )
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403
