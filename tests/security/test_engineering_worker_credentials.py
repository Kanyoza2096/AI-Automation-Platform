from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.api_tokens import APITokenManager
from services.kdo_engineering_staging_host import _build_authenticated_workflow_authorizer
from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig


def test_generic_token_issuer_cannot_mint_engineering_worker_credentials():
    manager = APITokenManager(allow_in_memory=True)
    with pytest.raises(ValueError, match="dedicated issuance flow"):
        manager.create_token(
            "ws-1",
            credential_purpose="engineering_worker",
            resource_constraints={
                "tenant_id": "tenant-1",
                "allowed_actions": ["execute_build"],
            },
        )


def test_dedicated_engineering_worker_token_is_write_only_and_tenant_bound():
    manager = APITokenManager(allow_in_memory=True)
    result = manager.create_engineering_worker_token(
        "ws-1",
        "tenant-1",
        expires_at=(datetime.now(timezone.utc) + timedelta(days=90)).isoformat(),
    )

    assert result["token"].startswith("kny_")
    assert result["permissions"] == ["write"]
    assert result["credential_purpose"] == "engineering_worker"
    assert result["resource_constraints"] == {
        "tenant_id": "tenant-1",
        "allowed_actions": ["execute_build"],
    }

    record = manager.validate_token(result["token"])
    assert record["id"] == result["id"]
    assert record["workspace_id"] == "ws-1"
    assert record["name"] == "kdo-engineering-worker"
    assert record["permissions"] == ["write"]
    assert record["credential_purpose"] == "engineering_worker"
    assert record["resource_constraints"] == result["resource_constraints"]



def test_dedicated_engineering_worker_token_must_have_bounded_expiry():
    manager = APITokenManager(allow_in_memory=True)
    with pytest.raises(ValueError, match="must expire"):
        manager.create_engineering_worker_token("ws-1", "tenant-1")
    with pytest.raises(ValueError, match="within the next 365 days"):
        manager.create_engineering_worker_token(
            "ws-1",
            "tenant-1",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=366)).isoformat(),
        )


def test_engineering_worker_token_issuer_rejects_empty_tenant_scope():
    manager = APITokenManager(allow_in_memory=True)
    with pytest.raises(ValueError, match="tenant_id"):
        manager.create_engineering_worker_token("ws-1", " ")


def test_engineering_worker_authorizer_delegates_only_to_native_workload_client():
    class WorkloadClient:
        def __init__(self):
            self.calls = []
        def authorize(self, **kwargs):
            self.calls.append(kwargs)
            return (
                kwargs["actor_id"] == "kdo-engineering-worker-agent-a"
                and kwargs["action"] == "execute_build"
                and kwargs["tenant_id"] == "workspace-a"
                and kwargs["workspace_id"] == "workspace-a"
            )

    client = WorkloadClient()
    authorize = _build_authenticated_workflow_authorizer(workload_client=client)
    assert authorize(
        "kdo-engineering-worker-agent-a", "execute_build", "workspace-a", "workspace-a"
    ) is True
    assert authorize(
        "legacy-api-token-id", "execute_build", "workspace-a", "workspace-a"
    ) is False
    assert authorize(
        "kdo-engineering-worker-agent-a", "publish", "workspace-a", "workspace-a"
    ) is False
    assert len(client.calls) == 3


def test_engineering_worker_authorizer_fails_closed_when_workload_client_fails():
    class UnavailableWorkloadClient:
        def authorize(self, **_kwargs):
            raise RuntimeError("workload identity unavailable")

    authorize = _build_authenticated_workflow_authorizer(
        workload_client=UnavailableWorkloadClient()
    )
    assert authorize(
        "kdo-engineering-worker-agent-a", "execute_build", "workspace-a", "workspace-a"
    ) is False
