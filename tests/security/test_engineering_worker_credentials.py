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


def test_engineering_worker_authorizer_requires_exact_dedicated_credential_scope():
    raw_token = "kny_" + ("a" * 64)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    actor_id = "tok-worker-123"
    tenant_id = "tenant-1"
    workspace_id = "ws-1"

    record = {
        "id": actor_id,
        "workspace_id": workspace_id,
        "name": "kdo-engineering-worker",
        "permissions": ["write"],
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(),
        "revoked": False,
        "credential_purpose": "engineering_worker",
        "resource_constraints": {
            "tenant_id": tenant_id,
            "allowed_actions": ["execute_build"],
        },
    }

    class Query:
        def __init__(self, table_name):
            self.table_name = table_name
            self.filters = {}

        def select(self, _columns):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def maybe_single(self):
            return self

        def execute(self):
            if self.table_name == "api_tokens":
                if self.filters.get("token_hash") != token_hash:
                    return SimpleNamespace(data=None)
                if self.filters.get("revoked") is not False:
                    return SimpleNamespace(data=None)
                return SimpleNamespace(data=dict(record))
            if self.table_name == "workspaces":
                return SimpleNamespace(data={"id": workspace_id, "status": "active"})
            raise AssertionError(f"unexpected table: {self.table_name}")

    class Database:
        def table(self, name):
            return Query(name)

    class Cursor:
        def execute(self, *_args):
            return None

        def fetchone(self):
            return (True,)

        def close(self):
            return None

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            return None

    config = ProductionWorkerConfig(
        enabled=True,
        database_url="postgresql://worker:secret@localhost:5432/kdo",
        worker_id="worker-1",
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        actor_id=actor_id,
        test_execution_mode="remote",
        remote_tests_enabled=True,
    )
    authorize = _build_authenticated_workflow_authorizer(
        db=Database(),
        config=config,
        worker_token=raw_token,
        connection_factory=Connection,
    )

    assert authorize(actor_id, "execute_build", tenant_id, workspace_id) is True
    assert authorize(actor_id, "merge_release", tenant_id, workspace_id) is False
    assert authorize(actor_id, "execute_build", "another-tenant", workspace_id) is False

    record["permissions"] = ["write", "admin"]
    assert authorize(actor_id, "execute_build", tenant_id, workspace_id) is False
    record["permissions"] = ["write"]
    record["resource_constraints"] = {
        "tenant_id": "another-tenant",
        "allowed_actions": ["execute_build"],
    }
    assert authorize(actor_id, "execute_build", tenant_id, workspace_id) is False
