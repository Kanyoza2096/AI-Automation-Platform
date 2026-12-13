"""WP-03 workspace authorization gate matrix.

These tests exercise the gate directly. Every denial is fail-closed and the
decision never grants execution or external-action authority.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.orchestration.contracts import AdapterRegistry
from services.director.orchestration.workspace_authorization import (
    WorkspaceAuthorizationDenied,
    WorkspaceAuthorizationGate,
    WorkspacePolicyUnavailable,
)


class _Adapter:
    engine_id = "content_intelligence"
    capabilities = frozenset({"research.analyze"})
    max_concurrency = 1
    timeout_seconds = 5.0
    scope_type = "workspace"


class _PlatformAdapter:
    engine_id = "meta_engine"
    capabilities = frozenset({"platform.health.snapshot"})
    max_concurrency = 1
    timeout_seconds = 5.0
    scope_type = "platform"


class _Manifest:
    def __init__(self, *, lifecycle="REGISTERED", side_effect_class="advisory_only"):
        self.lifecycle = lifecycle
        self.side_effect_class = side_effect_class
        self.signature = "sha256:" + "a" * 64


class _Registry:
    def __init__(self, adapters=(), manifests=None):
        self._adapters = {item.engine_id: item for item in adapters}
        self._manifests = dict(manifests or {})

    def get(self, engine_id):
        if engine_id not in self._adapters:
            raise KeyError(engine_id)
        return self._adapters[engine_id]

    def manifest_for(self, engine_id):
        return self._manifests[engine_id]


class _Provider:
    def __init__(self, record):
        self.record = record
        self.calls = []

    async def get_workspace_admission_policy_record(self, workspace_id):
        self.calls.append(workspace_id)
        if isinstance(self.record, Exception):
            raise self.record
        return self.record


def _policy(*pairs, enabled=True):
    return {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": enabled,
        "auto_admit_actions": [],
        "approval_modes": {},
        "max_estimated_tokens": 12000,
        "max_tasks": 6,
        "allowed_specialists": [
            {"engine_id": engine_id, "capability": capability}
            for engine_id, capability in pairs
        ],
    }


def _record(*pairs, revision=7):
    return {
        "workspace_id": "ws-1",
        "policy": _policy(*pairs),
        "revision": revision,
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def _snapshot(workspace_id="ws-1", task_ids=("task-1",), scope_type="workspace"):
    return SimpleNamespace(
        scope_type=scope_type,
        workspace_id=workspace_id,
        task_ids=tuple(task_ids),
    )


def _gate(provider, adapters=None, manifests=None, audit=None):
    return WorkspaceAuthorizationGate(
        policy_provider=provider,
        adapters=_Registry(
            adapters or (_Adapter(),),
            manifests=manifests,
        ),
        audit=audit,
        now=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
    )


def _request(**overrides):
    values = {
        "boundary": "spawn",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "actor_id": "operator-1",
        "mission_snapshot": _snapshot(),
    }
    values.update(overrides)
    return values


@pytest.mark.asyncio
async def test_allowed_workspace_policy_authorizes_spawn_and_execute_with_same_decision():
    provider = _Provider(_record(("content_intelligence", "research.analyze")))
    gate = _gate(provider)

    spawn = await gate.authorize(**_request(boundary="spawn"))
    execute = await gate.authorize(**_request(boundary="execute"))

    assert spawn.allowed is True
    assert execute.allowed is True
    assert spawn.reason == execute.reason == "workspace_policy_authorized"
    assert spawn.policy_revision == execute.policy_revision == 7
    assert spawn.policy_updated_at == "2026-12-01T00:00:00+00:00"
    assert spawn.expires_at == "2026-12-13T12:05:00+00:00"
    assert spawn.authority_granted is False
    assert spawn.external_action_authority_granted is False


@pytest.mark.asyncio
async def test_missing_actor_identity_denies():
    decision = await _gate(_Provider(_record(("content_intelligence", "research.analyze")))).authorize(
        **_request(actor_id="")
    )

    assert decision.allowed is False
    assert decision.reason == "actor_identity_missing"


@pytest.mark.asyncio
async def test_missing_workspace_identity_denies():
    decision = await _gate(_Provider(_record(("content_intelligence", "research.analyze")))).authorize(
        **_request(workspace_id=None, mission_snapshot=_snapshot(workspace_id=None))
    )

    assert decision.allowed is False
    assert decision.reason == "workspace_identity_missing"


@pytest.mark.asyncio
async def test_unknown_workspace_denies():
    decision = await _gate(_Provider(None)).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "workspace_policy_missing"


@pytest.mark.asyncio
async def test_wrong_tenant_denies_before_policy_read():
    provider = _Provider(_record(("content_intelligence", "research.analyze")))
    decision = await _gate(provider).authorize(
        **_request(mission_snapshot=_snapshot(workspace_id="ws-2"))
    )

    assert decision.allowed is False
    assert decision.reason == "cross_workspace_denied"
    assert provider.calls == []


@pytest.mark.asyncio
async def test_task_outside_mission_denies():
    decision = await _gate(_Provider(_record(("content_intelligence", "research.analyze")))).authorize(
        **_request(task_id="task-other")
    )

    assert decision.allowed is False
    assert decision.reason == "task_not_in_mission"


@pytest.mark.asyncio
async def test_specialist_not_in_policy_denies():
    decision = await _gate(_Provider(_record(("meta_engine", "review.analyze")))).authorize(
        **_request()
    )

    assert decision.allowed is False
    assert decision.reason == "specialist_not_authorized"


@pytest.mark.asyncio
async def test_capability_not_in_policy_denies():
    decision = await _gate(_Provider(_record(("content_intelligence", "review.analyze")))).authorize(
        **_request()
    )

    assert decision.allowed is False
    assert decision.reason == "capability_not_authorized"


@pytest.mark.asyncio
async def test_retired_specialist_denies():
    manifest = _Manifest(lifecycle="RETIRED")
    decision = await _gate(
        _Provider(_record(("content_intelligence", "research.analyze"))),
        manifests={"content_intelligence": manifest},
    ).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "specialist_retired"


@pytest.mark.asyncio
async def test_deprecated_specialist_denies():
    manifest = _Manifest(lifecycle="DEPRECATED")
    decision = await _gate(
        _Provider(_record(("content_intelligence", "research.analyze"))),
        manifests={"content_intelligence": manifest},
    ).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "specialist_retired"


@pytest.mark.asyncio
async def test_external_action_manifest_denies_even_when_policy_allows_pair():
    manifest = _Manifest(side_effect_class="external_action")
    decision = await _gate(
        _Provider(_record(("content_intelligence", "research.analyze"))),
        manifests={"content_intelligence": manifest},
    ).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "external_action_requires_decision_gate"


@pytest.mark.asyncio
async def test_manifest_fingerprint_does_not_grant_permission():
    manifest = _Manifest()
    manifest.signature = "sha256:" + "b" * 64
    decision = await _gate(
        _Provider(_record(("meta_engine", "review.analyze"))),
        manifests={"content_intelligence": manifest},
    ).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "specialist_not_authorized"


@pytest.mark.asyncio
async def test_disabled_policy_denies():
    record = _record(("content_intelligence", "research.analyze"))
    record["policy"]["enabled"] = False
    decision = await _gate(_Provider(record)).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "workspace_policy_disabled"


@pytest.mark.asyncio
async def test_missing_policy_revision_denies():
    record = _record(("content_intelligence", "research.analyze"))
    record["revision"] = None
    decision = await _gate(_Provider(record)).authorize(**_request())

    assert decision.allowed is False
    assert decision.reason == "workspace_policy_revision_invalid"


@pytest.mark.asyncio
async def test_policy_read_failure_denies():
    decision = await _gate(_Provider(WorkspacePolicyUnavailable("down"))).authorize(
        **_request()
    )

    assert decision.allowed is False
    assert decision.reason == "workspace_policy_unavailable"


@pytest.mark.asyncio
async def test_platform_scope_requires_platform_adapter():
    provider = _Provider(_record(("meta_engine", "platform.health.snapshot")))
    platform = await _gate(provider, adapters=(_PlatformAdapter(),)).authorize(
        **_request(
            boundary="execute",
            workspace_id=None,
            engine_id="meta_engine",
            capability="platform.health.snapshot",
            mission_snapshot=_snapshot(
                workspace_id=None, scope_type="platform", task_ids=("task-1",)
            ),
        )
    )
    workspace_adapter = await _gate(provider, adapters=(_Adapter(),)).authorize(
        **_request(
            boundary="execute",
            workspace_id=None,
            engine_id="content_intelligence",
            capability="research.analyze",
            mission_snapshot=_snapshot(
                workspace_id=None, scope_type="platform", task_ids=("task-1",)
            ),
        )
    )

    assert platform.allowed is True
    assert platform.reason == "platform_mission_authority_outside_workspace_policy"
    assert workspace_adapter.allowed is False
    assert workspace_adapter.reason == "platform_adapter_scope_mismatch"
    assert provider.calls == []


@pytest.mark.asyncio
async def test_audit_records_allow_and_deny_decisions():
    decisions = []
    gate = _gate(
        _Provider(_record(("content_intelligence", "research.analyze"))),
        audit=decisions.append,
    )

    await gate.authorize(**_request(boundary="spawn"))
    await gate.authorize(**_request(boundary="execute", capability="review.analyze"))

    assert [item.allowed for item in decisions] == [True, False]
    assert decisions[0].reason == "workspace_policy_authorized"
    assert decisions[1].reason == "capability_not_registered"


@pytest.mark.asyncio
async def test_require_raises_stable_denial_reason():
    gate = _gate(_Provider(None))

    with pytest.raises(WorkspaceAuthorizationDenied) as exc:
        await gate.require(**_request())

    assert exc.value.reason == "workspace_policy_missing"
    assert exc.value.decision is not None
    assert exc.value.decision.authority_granted is False
