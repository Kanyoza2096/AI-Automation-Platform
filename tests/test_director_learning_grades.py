from types import SimpleNamespace

import pytest

from services.director.ooda_learning import (
    OODALearner,
    OODALearningError,
    contribution_learning_checks,
)
from services.director.ooda_store import OODALearningStoreError, SupabaseOODALearningStore


def _contribution(**overrides):
    base = dict(
        summary="A complete, bounded advisory summary of the finding.",
        capability="research",
        status="completed",
        evidence=[{"ref": "doc:1"}],
        findings=["finding"],
        recommendations=["recommendation"],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _MemoryStore:
    def __init__(self):
        self.written = []

    def record_learning_grade(self, payload):
        self.written.append(dict(payload))
        return dict(payload)

    def list_learning_grades(self, workspace_id, *, limit=100):
        return tuple(self.written[:limit])


def test_contribution_checks_are_deterministic():
    checks, critical = contribution_learning_checks(_contribution())
    assert all(checks.values())
    assert critical == ("summary_present", "capability_bound")


def test_empty_contribution_fails_the_critical_checks():
    checks, _ = contribution_learning_checks(
        _contribution(summary="", capability="", evidence=[], findings=[], recommendations=[])
    )
    assert checks["summary_present"] is False
    assert checks["capability_bound"] is False


def test_grade_never_claims_verification_or_authority():
    store = _MemoryStore()
    learner = OODALearner(store=store)
    payload = learner.record_grade(
        workspace_id="ws-1",
        mission_id="m-1",
        task_id="t-1",
        cycle_id="task:t-1:abcdef",
        checks=dict(contribution_learning_checks(_contribution())[0]),
        critical=contribution_learning_checks(_contribution())[1],
    )
    assert payload["verification_status"] == "not_verified"
    assert payload["grants_publish_authority"] is False
    assert payload["grade"] == "strong"
    assert payload["usable_for_calibration"] is True
    assert store.written and store.written[0]["grade_id"] == payload["grade_id"]


def test_failed_critical_check_grades_unusable():
    learner = OODALearner(store=_MemoryStore())
    checks, critical = contribution_learning_checks(_contribution(summary=""))
    payload = learner.record_grade(
        workspace_id="ws-1",
        mission_id="m-1",
        task_id="t-1",
        cycle_id="task:t-1:deadbeef",
        checks=checks,
        critical=critical,
    )
    assert payload["grade"] == "unusable"
    assert payload["usable_for_calibration"] is False


def test_thin_evidence_cannot_grade_usable():
    learner = OODALearner(store=_MemoryStore())
    payload = learner.record_grade(
        workspace_id="ws-1",
        mission_id="m-1",
        task_id="t-1",
        cycle_id="task:t-1:0000",
        checks={"summary_present": True},
        critical=("summary_present",),
    )
    assert payload["grade"] == "weak"
    assert payload["usable_for_calibration"] is False


def test_grade_id_is_stable_for_the_same_cycle():
    learner = OODALearner(store=_MemoryStore())
    checks = {"summary_present": True, "capability_bound": True}
    first = learner.record_grade(
        workspace_id="ws-1", mission_id="m", task_id="t", cycle_id="c",
        checks=checks, critical=("summary_present",),
    )
    second = learner.record_grade(
        workspace_id="ws-1", mission_id="m", task_id="t", cycle_id="c",
        checks=checks, critical=("summary_present",),
    )
    assert first["grade_id"] == second["grade_id"]


def test_no_store_records_nothing_but_still_grades():
    learner = OODALearner()
    payload = learner.record_grade(
        workspace_id="ws-1", mission_id="m", task_id="t", cycle_id="c",
        checks={"summary_present": True, "capability_bound": True},
    )
    assert payload["grade"] in ("weak", "usable", "strong")
    assert learner.grades_for("ws-1") == ()


def test_missing_workspace_is_rejected():
    with pytest.raises(OODALearningError):
        OODALearner().record_grade(
            workspace_id="", mission_id="m", task_id="t", cycle_id="c", checks={}
        )


class _FakeResponse:
    def __init__(self, data):
        self.data = data


class _FakeSupabase:
    def __init__(self, data):
        self._data = data
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        data = self._data
        return SimpleNamespace(execute=lambda: _FakeResponse(data))


def _grade_payload():
    return {
        "schema_version": "kdo.director.learning-grade.v1",
        "grade_id": "grade:" + "a" * 32,
        "cycle_id": "task:t:1",
        "workspace_id": "ws-1",
        "mission_id": "m-1",
        "task_id": "t-1",
        "grade": "usable",
        "score": 0.8,
        "executed_signals": 3,
        "checks": [],
        "verification_status": "not_verified",
        "grants_publish_authority": False,
    }


def test_store_rejects_a_grade_that_claims_authority():
    payload = _grade_payload()
    payload["grants_publish_authority"] = True
    store = SupabaseOODALearningStore(_FakeSupabase(payload))
    with pytest.raises(OODALearningStoreError):
        store.record_learning_grade(payload)


def test_store_fingerprint_ignores_created_at():
    payload = _grade_payload()
    client = _FakeSupabase(dict(payload))
    store = SupabaseOODALearningStore(client)
    store.record_learning_grade({**payload, "created_at": "2026-01-01T00:00:00Z"})
    store.record_learning_grade({**payload, "created_at": "2027-01-01T00:00:00Z"})
    fingerprints = {call[1]["p_request_fingerprint"] for call in client.calls}
    assert len(fingerprints) == 1
