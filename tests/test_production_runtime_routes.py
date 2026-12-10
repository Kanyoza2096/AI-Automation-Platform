"""Focused tests for the read-only restricted registry diagnostic route."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routes.production_runtime_routes import workspace_registry_read_check


class _RegistryStore:
    def __init__(self):
        self.calls = []

    def list_identities(self, workspace_id):
        self.calls.append(("identities", workspace_id))
        return [{"agent_id": "agent-a"}]

    def list_permissions(self, workspace_id):
        self.calls.append(("permissions", workspace_id))
        return [{"permission_id": "permission-a"}]


class _Runtime:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def workspace_runtime(self, workspace_id):
        self.calls.append(workspace_id)
        return {"agent_registry_store": self.store}


def _request(runtime, workspace_id="ws-1"):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(production_runtime=runtime)
        ),
        state=SimpleNamespace(
            request_context=SimpleNamespace(workspace_id=workspace_id, principal_type="human")
        ),
    )


def test_registry_read_check_uses_restricted_repository_and_returns_counts():
    store = _RegistryStore()
    runtime = _Runtime(store)

    result = asyncio.run(workspace_registry_read_check("ws-1", _request(runtime)))

    assert result == {
        "workspace_id": "ws-1",
        "read_only": True,
        "authority": "none",
        "restricted_role": "verified",
        "workspace_scoped_reads": "passed",
        "identity_rows": 1,
        "permission_rows": 1,
    }
    assert runtime.calls == ["ws-1"]
    assert store.calls == [("identities", "ws-1"), ("permissions", "ws-1")]


def test_registry_read_check_rejects_workspace_mismatch_before_database_access():
    store = _RegistryStore()
    runtime = _Runtime(store)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(workspace_registry_read_check("ws-other", _request(runtime)))

    assert exc.value.status_code == 403
    assert runtime.calls == []
    assert store.calls == []


def test_registry_read_check_fails_closed_when_restricted_store_is_missing():
    runtime = _Runtime(None)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(workspace_registry_read_check("ws-1", _request(runtime)))

    assert exc.value.status_code == 503


def test_registry_read_check_requires_authenticated_workspace_identity():
    runtime = _Runtime(_RegistryStore())
    request = _request(runtime)
    request.state.request_context.workspace_id = None

    with pytest.raises(HTTPException) as exc:
        asyncio.run(workspace_registry_read_check("ws-1", request))

    assert exc.value.status_code == 403
    assert runtime.calls == []
