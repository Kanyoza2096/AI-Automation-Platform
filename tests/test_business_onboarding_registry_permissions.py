import json

import pytest

from services.business_onboarding import (
    _persist_onboarding_default_denials,
    _resolve_onboarding_registry_backend,
)
from services.v71_1_agent_identity import AgentIdentity, AgentStatus


class RecordingRegistryStore:
    def __init__(self):
        self.permissions = []

    def list_permissions(self, workspace_id):
        assert workspace_id == "workspace-a"
        return list(self.permissions)

    def save_permission(self, permission):
        self.permissions.append({
            "permission_id": permission.permission_id,
            "workspace_id": permission.workspace_id,
            "agent_id": permission.agent_id,
            "capability": permission.capability,
            "effect": permission.effect.value,
            "scope_json": json.dumps(dict(permission.scope), sort_keys=True, separators=(",", ":")),
            "version": permission.version,
            "permission_fingerprint": permission.permission_fingerprint,
        })


def _identity():
    return AgentIdentity(
        agent_id="business_coordinator:workspace-a",
        workspace_id="workspace-a",
        name="Business Coordinator",
        purpose="Monitor work and surface recommendations.",
        status=AgentStatus.PROPOSED,
        declared_capabilities=("task_recommendation", "content_draft"),
    )


def test_onboarding_persists_explicit_deny_for_every_declared_capability():
    store = RecordingRegistryStore()
    identity = _identity()

    _persist_onboarding_default_denials(store, identity, "plan-123")

    assert len(store.permissions) == 2
    assert {row["capability"] for row in store.permissions} == {
        "task_recommendation", "content_draft",
    }
    assert {row["effect"] for row in store.permissions} == {"deny"}
    assert {row["scope_json"] for row in store.permissions} == {"{}"}


def test_onboarding_default_denials_are_idempotent_on_retry():
    store = RecordingRegistryStore()
    identity = _identity()

    _persist_onboarding_default_denials(store, identity, "plan-123")
    first = list(store.permissions)
    _persist_onboarding_default_denials(store, identity, "plan-123")

    assert store.permissions == first
    assert len(store.permissions) == 2


def test_onboarding_refuses_to_overwrite_conflicting_permission_record():
    store = RecordingRegistryStore()
    identity = _identity()
    _persist_onboarding_default_denials(store, identity, "plan-123")
    store.permissions[0]["effect"] = "allow"

    with pytest.raises(ValueError, match="onboarding_default_permission_conflict"):
        _persist_onboarding_default_denials(store, identity, "plan-123")



def test_worker_onboarding_requires_restricted_registry_store():
    with pytest.raises(RuntimeError, match="onboarding_registry_store_required"):
        _resolve_onboarding_registry_backend([{"role": "coordinator"}], "")


def test_worker_onboarding_selects_restricted_registry_store_when_configured():
    assert _resolve_onboarding_registry_backend(
        [{"role": "coordinator"}], "postgresql://restricted"
    ) == "postgres_v71"


def test_onboarding_without_workers_needs_no_registry_store():
    assert _resolve_onboarding_registry_backend([], "") == "none"
