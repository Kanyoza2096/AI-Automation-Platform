"""Production-activation proofs for the Director Dynamic Skill Ecosystem.

These tests do not activate any feature and do not touch a database. They pin the
exact runtime wiring that the activation checklist depends on:

* ``build_skill_service`` only attaches the durable RPC store for the canonical
  durable Director store (``durable is True`` plus a Supabase client), and the
  catalog envelope then reports ``durable: true``.
* Attaching that store mirrors every builtin manifest (version + audit).
* A persistence failure is contained (no crash) but ``durable`` is a static
  attachment flag, so it still reads ``true``. This is a known observability
  limitation, pinned here so a future fix is a deliberate change.
* The live wave planner fails closed (a ``SkillWaveHold``, never a silent
  fallback) for native engines with no skill and for a KB -> draft wave whose
  worst-case critical path exceeds the hard 120s wave budget.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.director.skills.library import build_builtin_manifests
from services.director.skills.service import build_skill_service
from services.director.skills.wave_integration import SkillWaveHold, build_wave_skill_plan
from services.director.orchestration.registry_factory import build_default_adapter_registry
from tests.test_director_mission_runtime import MemoryMissionStore
from tests.test_director_skill_api import _build_app, _runtime


class _Response:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Response":
        return self


class _RecordingRpcClient:
    """Minimal service-role Supabase client surface (``.rpc(name, params)``)."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self._fail = fail

    def rpc(self, name: str, params: dict[str, Any]) -> _Response:
        self.calls.append(name)
        if self._fail:
            raise RuntimeError("skill rpc unavailable")
        return _Response(json.dumps({"rpc": name}))


class _BrandOwnershipStore:
    """Just enough Director store surface to build the default adapter registry."""

    supabase = None

    def brand_belongs_to_workspace(self, *_args: Any, **_kwargs: Any) -> bool:
        return True


def _canonical_store(client: Any) -> SimpleNamespace:
    return SimpleNamespace(durable=True, supabase=client)


def _wave_service() -> Any:
    return build_skill_service(
        director_store=SimpleNamespace(durable=False),
        adapter_registry=build_default_adapter_registry(director_store=_BrandOwnershipStore()),
    )


# ---------------------------------------------------------------- durable wiring
def test_build_skill_service_attaches_durable_store_only_for_canonical_store(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_DURABLE_ENABLED", "true")

    attached = build_skill_service(director_store=_canonical_store(_RecordingRpcClient()))
    assert attached.durable is True

    # A non-durable store and a durable store with no Supabase client are both
    # rejected by build_skill_store, so the service stays in-memory.
    assert build_skill_service(director_store=SimpleNamespace(durable=False)).durable is False
    assert build_skill_service(
        director_store=SimpleNamespace(durable=True, supabase=None)
    ).durable is False

    # The flag itself is required, even for the canonical store.
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_DURABLE_ENABLED", "false")
    assert build_skill_service(
        director_store=_canonical_store(_RecordingRpcClient())
    ).durable is False


def test_attaching_durable_store_mirrors_every_builtin_manifest(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_DURABLE_ENABLED", "true")
    client = _RecordingRpcClient()

    service = build_skill_service(director_store=_canonical_store(client))

    manifests = build_builtin_manifests()
    assert service.durable is True
    # Every builtin (the 5 active skills including the governed publish handoff,
    # plus the 3 explicitly DISABLED ones) is mirrored as an immutable version.
    assert client.calls.count("record_director_skill_version") == len(manifests)
    assert client.calls.count("append_director_skill_audit_event") == len(manifests)
    visible = {item.skill_id for item in service.catalog("ws-e6eb6528d5b9")}
    assert {
        "kdo.skill.knowledge.brand_retrieval",
        "kdo.skill.content.text_draft",
        "kdo.skill.publish.handoff",
    } <= visible


def test_catalog_envelope_reports_durable_true_for_canonical_store(monkeypatch):
    store = MemoryMissionStore()
    app = _build_app(monkeypatch, _runtime(store))
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_DURABLE_ENABLED", "true")
    service = build_skill_service(
        director_store=_canonical_store(_RecordingRpcClient()),
        adapter_registry=app.state.director_mission_runtime.adapters,
    )
    app.state.director_skill_service = service

    client = TestClient(app)
    response = client.get(
        f"/missions/{store.mission_id}/orchestration/skills/catalog",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["durable"] is True
    assert payload["publish_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_persistence_failure_is_contained_but_durable_flag_is_static(monkeypatch):
    """KNOWN LIMITATION: ``durable`` means "store attached", not "writes verified".

    A failed RPC is logged and swallowed by the registry, so the service still
    reports ``durable: true`` even though nothing was persisted. Pinned so a
    future change to make durability truthful is intentional, not accidental.
    """
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_DURABLE_ENABLED", "true")
    client = _RecordingRpcClient(fail=True)

    service = build_skill_service(director_store=_canonical_store(client))

    manifests = build_builtin_manifests()
    assert service.durable is True
    # Every write was attempted and failed; construction did not raise.
    assert client.calls.count("record_director_skill_version") == len(manifests)
    assert client.calls.count("append_director_skill_audit_event") == len(manifests)


# ------------------------------------------------------------- wave activation
def _plan(service: Any, agents: dict[str, dict], tasks: list[dict], budget: float):
    return build_wave_skill_plan(
        service,
        mission_id="mission-activation",
        workspace_id="ws-e6eb6528d5b9",
        agents=agents,
        objectives={agent_id: "objective" for agent_id in agents},
        inputs_by_agent={
            agent_id: {"brand_id": "brand-1", "topic": "Easter"} for agent_id in agents
        },
        tasks=tasks,
        budget_seconds=budget,
    )


def test_native_engines_without_a_skill_hold_instead_of_falling_back():
    service = _wave_service()
    for engine_id, capability in (
        ("meta_engine", "platform.health.snapshot"),
        ("condition_engine", "calculate_brand_health"),
    ):
        agents = {"a": {"task_id": "t", "engine_id": engine_id, "capability": capability}}
        try:
            _plan(service, agents, [{"task_id": "t", "depends_on": []}], 120.0)
        except SkillWaveHold as hold:
            assert "no_skill_registered_for_capability" in hold.to_operator_view()["reason_codes"]
        else:  # pragma: no cover - the hold is the contract
            raise AssertionError(f"{engine_id} must hold, never fall back")


def test_kb_plus_draft_wave_exceeds_the_hard_wave_budget():
    service = _wave_service()
    agents = {
        "a_kb": {
            "task_id": "t_kb",
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
        },
        "a_draft": {
            "task_id": "t_draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
        },
    }
    tasks = [
        {"task_id": "t_kb", "depends_on": []},
        {"task_id": "t_draft", "depends_on": ["t_kb"]},
    ]
    # 45s knowledge_base + 120s content_drafting = 165s worst case, while the
    # worker-wave request caps timeout_seconds at 120s.
    with pytest.raises(SkillWaveHold) as captured:
        _plan(service, agents, tasks, 120.0)
    assert "critical_path_165s_exceeds_budget_120s" in captured.value.to_operator_view()[
        "reason_codes"
    ]


def test_single_task_waves_still_fit_the_budget():
    """The autonomous client dispatches one wave per task, so KB and draft are
    separate waves. Each single-agent wave fits the 120s cap."""
    service = _wave_service()

    knowledge = _plan(
        service,
        {"a_kb": {"task_id": "t_kb", "engine_id": "knowledge_base",
                  "capability": "knowledge.retrieve_brand_material"}},
        [{"task_id": "t_kb", "depends_on": []}],
        120.0,
    )
    assert knowledge.plan.critical_path_seconds == 45.0

    draft = _plan(
        service,
        {"a_draft": {"task_id": "t_draft", "engine_id": "content_drafting",
                     "capability": "content.draft_text"}},
        [{"task_id": "t_draft", "depends_on": ["t_kb"]}],
        120.0,
    )
    assert draft.plan.critical_path_seconds == 120.0
