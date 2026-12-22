from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.ooda_store import (
    OODALearningStoreError,
    SupabaseOODALearningStore,
    build_durable_ooda_learner,
)
from services.director.ooda_learning import OODALearner


class FakeRpcBuilder:
    def __init__(self, supabase, name, params):
        self.supabase = supabase
        self.name = name
        self.params = params

    def execute(self):
        self.supabase.calls.append((self.name, self.params))
        result = self.supabase.results.get(self.name)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(data=result)


class FakeSupabase:
    def __init__(self, results=None):
        self.results = dict(results or {})
        self.calls = []

    def rpc(self, name, params):
        return FakeRpcBuilder(self, name, params)


def test_signal_rpc_uses_stable_fingerprint_and_preserves_json_array():
    supabase = FakeSupabase({
        "record_director_ooda_learning_signal": {
            "signal_id": "signal:" + "a" * 32,
            "workspace_id": "ws-a",
        },
        "list_director_ooda_learning_signals": [
            {"signal_id": "signal:" + "a" * 32},
        ],
    })
    store = SupabaseOODALearningStore(supabase)
    payload = {
        "signal_id": "signal:" + "a" * 32,
        "cycle_id": "cycle-a",
        "workspace_id": "ws-a",
        "mission_id": "mission-a",
        "task_id": "task-a",
        "capability": "research.analyze",
        "value": 1.0,
        "evidence_refs": ["evidence:1"],
        "verification_id": "verification-a",
        "verifier_id": "reviewer-a",
        "producer_id": "writer-a",
        "verification_record": {
            "schema_version": "kdo.verification-record.v1",
            "verification_id": "verification-a",
            "workspace_id": "ws-a",
            "mission_id": "mission-a",
            "task_id": "task-a",
            "verifier_id": "reviewer-a",
            "producer_id": "writer-a",
            "independent": True,
            "result": "PASS",
            "signature": "ed25519:0123456789abcdef",
            "signer_key_id": "verifier-key-1",
            "evidence_refs": ["evidence:1"],
        },
        "recorded_at": "2026-12-21T10:00:00+00:00",
        "schema_version": "kdo.director.ooda-learning-signal.v1",
        "execution_authority_granted": False,
    }
    assert store.record_signal(payload)["signal_id"] == payload["signal_id"]
    first = supabase.calls[0][1]["p_request_fingerprint"]
    payload["recorded_at"] = "2026-12-22T10:00:00+00:00"
    store.record_signal(payload)
    assert store.list_signals("ws-a")[0]["signal_id"] == payload["signal_id"]
    assert first == supabase.calls[0][1]["p_request_fingerprint"]
    assert first == supabase.calls[1][1]["p_request_fingerprint"]
    assert supabase.calls[-1][1] == {"p_workspace_id": "ws-a", "p_limit": 100}


def test_missing_persisted_signal_is_a_real_not_found_not_transport_failure():
    supabase = FakeSupabase({"get_director_ooda_learning_signal": None})
    store = SupabaseOODALearningStore(supabase)
    assert store.get_signal("ws-a", "signal:" + "b" * 32) is None


def test_get_signal_rpc_is_workspace_scoped():
    signal_id = "signal:" + "b" * 32
    supabase = FakeSupabase({
        "get_director_ooda_learning_signal": {"signal_id": signal_id, "workspace_id": "ws-a"},
    })
    store = SupabaseOODALearningStore(supabase)
    assert store.get_signal("ws-a", signal_id)["workspace_id"] == "ws-a"
    assert supabase.calls[-1] == (
        "get_director_ooda_learning_signal",
        {"p_workspace_id": "ws-a", "p_signal_id": signal_id},
    )


def test_get_proposal_rpc_is_workspace_scoped():
    proposal_id = "proposal:" + "c" * 32
    supabase = FakeSupabase({
        "get_director_ooda_policy_proposal": {"proposal_id": proposal_id, "workspace_id": "ws-a"},
    })
    store = SupabaseOODALearningStore(supabase)
    assert store.get_proposal("ws-a", proposal_id)["workspace_id"] == "ws-a"
    assert supabase.calls[-1] == (
        "get_director_ooda_policy_proposal",
        {"p_workspace_id": "ws-a", "p_proposal_id": proposal_id},
    )


def test_id_only_lookup_without_workspace_fails_closed():
    store = SupabaseOODALearningStore(FakeSupabase())
    with pytest.raises(OODALearningStoreError, match="ooda_learning_workspace_required"):
        store.get_signal("", "signal:" + "b" * 32)
    with pytest.raises(OODALearningStoreError, match="ooda_learning_workspace_required"):
        store.get_proposal("   ", "proposal:" + "c" * 32)


def test_failed_durable_read_is_not_returned_as_empty_history():
    supabase = FakeSupabase({
        "list_director_ooda_learning_signals": ConnectionError("database unavailable"),
    })
    store = SupabaseOODALearningStore(supabase)
    with pytest.raises(OODALearningStoreError, match="ooda_learning_rpc_failed"):
        store.list_signals("ws-a")


def test_ooda_factory_refuses_process_local_director_store():
    in_memory = SimpleNamespace(durable=False, supabase=FakeSupabase())
    assert build_durable_ooda_learner(
        director_store=in_memory,
        verification_authority=object(),
        evidence_registry=object(),
    ) is None


def test_ooda_factory_requires_supabase_for_durable_store():
    incomplete = SimpleNamespace(durable=True, supabase=None)
    assert build_durable_ooda_learner(
        director_store=incomplete,
        verification_authority=object(),
        evidence_registry=object(),
    ) is None


def test_ooda_factory_wires_a_durable_rpc_store_only_for_durable_director():
    supabase = FakeSupabase()
    durable = SimpleNamespace(durable=True, supabase=supabase)
    authority = object()
    evidence_registry = object()
    learner = build_durable_ooda_learner(
        director_store=durable,
        verification_authority=authority,
        evidence_registry=evidence_registry,
    )
    assert isinstance(learner, OODALearner)
    assert learner.verification_authority is authority
    assert learner.evidence_registry is evidence_registry
    assert isinstance(learner.store, SupabaseOODALearningStore)
