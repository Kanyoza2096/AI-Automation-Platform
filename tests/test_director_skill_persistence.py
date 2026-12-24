"""Persistence adapter tests for the skill ecosystem.

These use a real in-memory store object with the same method surface as the
Supabase RPC adapter. They verify RPC names/parameters and the durable fallback
used by status/evidence, without pretending a database was connected.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from services.director.skills.contracts import SkillRequirement
from services.director.skills.persistence import SupabaseSkillStore, build_skill_store
from services.director.skills.service import SkillService
from tests.skill_support import FakeAdapter, FakeAdapterRegistry


class _Response:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Response":
        return self


class _FakeSupabase:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def rpc(self, name: str, params: dict[str, Any]) -> _Response:
        self.calls.append((name, params))
        return _Response(json.dumps({"rpc": name}))


class _FakeSkillStore:
    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []
        self.transitions: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []
        self.plans: dict[tuple[str, str], dict[str, Any]] = {}
        self.executions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.outcomes: list[dict[str, Any]] = []

    def record_version(self, payload, *, actor_id):
        self.versions.append({"payload": dict(payload), "actor_id": actor_id})

    def transition_version(self, **kwargs):
        self.transitions.append(dict(kwargs))

    def append_audit(self, payload, *, actor_id):
        self.audits.append({"payload": dict(payload), "actor_id": actor_id})

    def record_plan(self, payload, *, actor_id):
        self.plans[(payload["workspace_id"], payload["plan_id"])] = dict(payload)

    def get_plan(self, plan_id, workspace_id):
        return self.plans.get((workspace_id, plan_id))

    def record_execution(self, payload, *, actor_id):
        key = (payload["workspace_id"], payload["plan_id"])
        self.executions.setdefault(key, []).insert(0, dict(payload))

    def get_execution(self, workspace_id, plan_id, idempotency_key):
        for item in self.executions.get((workspace_id, plan_id), []):
            if item.get("idempotency_key") == idempotency_key:
                return item
        return None

    def list_executions(self, workspace_id, plan_id, *, limit=100):
        return list(self.executions.get((workspace_id, plan_id), []))[:limit]

    def record_outcomes(self, payload, *, actor_id):
        self.outcomes.extend(dict(item) for item in payload)

    def list_outcomes(self, workspace_id, *, limit=100):
        return [item for item in self.outcomes if item["workspace_id"] == workspace_id][:limit]


def test_supabase_store_uses_expected_rpc_names_and_params():
    client = _FakeSupabase()
    store = SupabaseSkillStore(client)
    store.record_version({"skill_id": "x"}, actor_id="op")
    store.transition_version(
        skill_id="x",
        version="1.0.0",
        workspace_id="ws-a",
        target="ACTIVE",
        from_state="VALIDATED",
        actor_id="op",
        reason="activate",
    )
    store.list_versions("ws-a")
    store.get_version("x", "1.0.0", "ws-a")
    store.append_audit({"action": "register"}, actor_id="op")
    store.record_plan({"plan_id": "p"}, actor_id="op")
    store.get_plan("p", "ws-a")
    store.record_execution({"execution_id": "e"}, actor_id="op")
    store.get_execution("ws-a", "p", "k")
    store.list_executions("ws-a", "p", limit=5)
    store.record_outcomes([{"outcome_id": "o"}], actor_id="op")
    store.list_outcomes("ws-a", limit=5)

    names = [name for name, _ in client.calls]
    assert names == [
        "record_director_skill_version",
        "transition_director_skill_version",
        "list_director_skill_versions",
        "get_director_skill_version",
        "append_director_skill_audit_event",
        "record_director_skill_plan",
        "get_director_skill_plan",
        "record_director_skill_execution",
        "get_director_skill_execution",
        "list_director_skill_executions",
        "record_director_skill_outcomes",
        "list_director_skill_outcomes",
    ]
    assert client.calls[0][1]["p_actor_id"] == "op"
    assert client.calls[9][1] == {
        "p_workspace_id": "ws-a",
        "p_plan_id": "p",
        "p_limit": 5,
    }


def test_build_skill_store_requires_durable_and_supabase():
    client = _FakeSupabase()
    assert build_skill_store(SimpleNamespace(durable=False, supabase=client)) is None
    assert build_skill_store(SimpleNamespace(durable=True, supabase=None)) is None
    assert build_skill_store(SimpleNamespace(durable=True, supabase=client)) is not None


def test_service_persists_plan_and_reads_durable_status_and_evidence():
    store = _FakeSkillStore()
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = SkillService(store=store, adapter_registry=FakeAdapterRegistry([adapter]))
    assert service.durable is True
    assert store.versions  # built-ins were mirrored

    plan = service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(
                capability="knowledge.retrieve_brand_material",
                task_id="task-1",
                inputs={"brand_id": "brand-1"},
            ),
        ),
    )
    assert (plan.workspace_id, plan.plan_id) in store.plans

    # A fresh service with the same durable store can inspect the plan without
    # re-planning. Execution still requires a fresh in-process plan.
    fresh = SkillService(store=store, adapter_registry=FakeAdapterRegistry([adapter]))
    view = fresh.plan_view("ws-a", plan.plan_id)
    assert view is not None
    assert view["plan_id"] == plan.plan_id
    assert fresh.get_plan("ws-a", plan.plan_id) is not None
    status = fresh.status("ws-a", plan.plan_id)
    assert status["plan_status"] == "READY"
    assert status["durable"] is True

    import asyncio

    asyncio.run(service.execute(plan, actor_id="op", idempotency_key="k1", correlation_id="c1"))
    assert store.executions
    assert store.outcomes
    durable_status = fresh.status("ws-a", plan.plan_id)
    assert durable_status["execution_count"] == 1
    evidence = fresh.evidence("ws-a", plan.plan_id)
    assert evidence["steps"]
    assert evidence["steps"][0]["evidence_refs"]


# ---------------------------------------------------------------------------
# Truthful persistence observability (attachment is not durability)
# ---------------------------------------------------------------------------


class _FailingSkillStore:
    """A durable store whose configured writes fail with a secret-bearing error."""

    _SECRET = "supabase_service_role_key=do-not-leak"

    def __init__(self, *, fail: set[str] | None = None, fail_versions: bool = False) -> None:
        self.fail = set(fail or ())
        self.fail_versions = fail_versions
        self.versions: list[dict[str, Any]] = []
        self.plans: dict[tuple[str, str], dict[str, Any]] = {}

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail:
            raise RuntimeError(self._SECRET)

    def record_version(self, payload, *, actor_id):
        if self.fail_versions:
            raise RuntimeError(self._SECRET)
        self.versions.append({"payload": dict(payload), "actor_id": actor_id})

    def transition_version(self, **kwargs):
        self._maybe_fail("transition_version")

    def append_audit(self, payload, *, actor_id):
        self._maybe_fail("append_audit")

    def record_plan(self, payload, *, actor_id):
        self._maybe_fail("record_plan")
        self.plans[(payload["workspace_id"], payload["plan_id"])] = dict(payload)

    def get_plan(self, plan_id, workspace_id):
        return self.plans.get((workspace_id, plan_id))

    def list_versions(self, workspace_id):
        return [item["payload"] for item in self.versions]

    def record_execution(self, payload, *, actor_id):
        self._maybe_fail("record_execution")

    def record_outcomes(self, payload, *, actor_id):
        self._maybe_fail("record_outcomes")


class _ReadOnlyStore:
    """A store with no write surface at all: nothing is ever verified."""

    def list_versions(self, workspace_id):
        return []


def _service_with(store: Any, adapter: FakeAdapter | None = None) -> SkillService:
    adapter = adapter or FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    return SkillService(store=store, adapter_registry=FakeAdapterRegistry([adapter]))


def test_attached_store_without_writes_is_unverified_not_durable():
    service = _service_with(_ReadOnlyStore())
    health = service.persistence_health()
    assert service.durable is True
    assert service.durable_verified is False
    assert health["status"] == "unknown"
    assert health["durable"] is True
    assert health["durable_verified"] is False
    assert "persistence_write_not_yet_verified" in health["reason_codes"]


def test_successful_writes_report_verified():
    service = _service_with(_FakeSkillStore())
    health = service.persistence_health()
    assert health["status"] == "verified"
    assert health["durable_verified"] is True
    assert health["writes_verified"] >= 1
    assert health["writes_failed"] == 0


def test_failed_plan_write_is_degraded_and_never_leaks_secret():
    store = _FailingSkillStore(fail={"record_plan"})
    service = _service_with(store)
    assert service.durable_verified is True  # built-in registration succeeded
    service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(
                capability="knowledge.retrieve_brand_material",
                task_id="task-1",
                inputs={"brand_id": "brand-1"},
            ),
        ),
    )
    health = service.persistence_health()
    assert health["status"] == "degraded"
    assert health["durable_verified"] is False
    assert health["writes_failed"] >= 1
    assert any(code.startswith("persistence_last_write_failed:") for code in health["reason_codes"])
    # The failure is observable, but the credential-bearing message is not.
    assert "do-not-leak" not in str(health)
    assert "supabase_service_role_key" not in str(health)


def test_failed_version_write_at_construction_is_observable():
    service = _service_with(_FailingSkillStore(fail_versions=True))
    health = service.persistence_health()
    assert service.durable is True
    assert service.durable_verified is False
    assert health["status"] == "degraded"
    assert health["writes_failed"] >= 1
    assert "do-not-leak" not in str(health)


def test_probe_proves_reachability_without_marking_verified():
    store = _FailingSkillStore(fail={"record_plan"})
    service = _service_with(store)
    service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(
                capability="knowledge.retrieve_brand_material",
                task_id="task-1",
                inputs={"brand_id": "brand-1"},
            ),
        ),
    )
    assert service.durable_verified is False
    health = service.persistence_health(probe_workspace_id="ws-a")
    assert health["probe"]["reachable"] is True
    # A reachable read is not durability evidence.
    assert health["durable_verified"] is False
    assert health["status"] == "degraded"


def test_probe_failure_is_sanitized():
    class _BrokenReads(_FailingSkillStore):
        def list_versions(self, workspace_id):
            raise RuntimeError(self._SECRET)

    service = _service_with(_BrokenReads())
    health = service.persistence_health(probe_workspace_id="ws-a")
    assert health["probe"]["reachable"] is False
    assert "do-not-leak" not in str(health)
    assert any(code.startswith("persistence_probe_failed:") for code in health["reason_codes"])


def test_status_and_evidence_carry_persistence_block():
    store = _FailingSkillStore(fail={"record_plan"})
    service = _service_with(store)
    plan = service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(
                capability="knowledge.retrieve_brand_material",
                task_id="task-1",
                inputs={"brand_id": "brand-1"},
            ),
        ),
    )
    status = service.status("ws-a", plan.plan_id)
    assert status["durable"] is True
    assert status["durable_verified"] is False
    assert status["persistence"]["status"] == "degraded"
    evidence = service.evidence("ws-a", plan.plan_id)
    assert evidence["durable_verified"] is False
    assert evidence["persistence"]["durable_verified"] is False
