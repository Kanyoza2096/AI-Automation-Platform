"""WP-07 safe adaptive learning tests."""
from __future__ import annotations

import pytest

from services.director.adaptive_learning import (
    AdaptiveLearningGate,
    LearningGateError,
    LearningObservation,
)


def _observation(**overrides):
    values = {
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_id": "task-1",
        "capability": "research.analyze",
        "outcome": "verified success",
        "verified": True,
        "independent": True,
        "evidence_refs": ("source:review",),
    }
    values.update(overrides)
    return LearningObservation(**values)


def test_unverified_outcome_is_quarantined_and_does_not_learn():
    gate = AdaptiveLearningGate(min_samples=1)

    update = gate.observe(
        _observation(verified=False),
        key="research_success_rate",
        target_value=0.9,
        reason="unverified result",
    )

    assert update is None
    assert gate.get("ws-1", "research_success_rate") is None
    assert gate.quarantine[0]["reason"] == "unverified_or_non_independent"


def test_non_independent_outcome_is_quarantined():
    gate = AdaptiveLearningGate(min_samples=1)

    assert gate.observe(
        _observation(independent=False),
        key="research_success_rate",
        target_value=0.9,
        reason="self reported",
    ) is None
    assert len(gate.quarantine) == 1


def test_learning_waits_for_minimum_samples_and_is_bounded():
    gate = AdaptiveLearningGate(min_samples=2, max_step=0.1)

    assert gate.observe(
        _observation(task_id="task-1"),
        key="research_success_rate",
        target_value=1.0,
        reason="first verified result",
    ) is None
    update = gate.observe(
        _observation(task_id="task-2"),
        key="research_success_rate",
        target_value=1.0,
        reason="second verified result",
    )

    assert update is not None
    assert update.previous_value == 0.0
    assert update.new_value == 0.1
    assert update.sample_count == 2
    assert gate.get("ws-1", "research_success_rate") == 0.1


def test_learning_is_workspace_scoped():
    gate = AdaptiveLearningGate(min_samples=1)
    gate.observe(
        _observation(workspace_id="ws-1"),
        key="research_success_rate",
        target_value=0.5,
        reason="workspace one",
    )

    assert gate.get("ws-2", "research_success_rate") is None
    assert gate.get("ws-1", "research_success_rate") == 0.25


@pytest.mark.parametrize(
    "key",
    ["policy", "permissions", "execution_authority", "allowed_specialists"],
)
def test_protected_authority_keys_cannot_be_learned(key):
    gate = AdaptiveLearningGate(min_samples=1)

    with pytest.raises(LearningGateError, match="learning_protected_key_rejected"):
        gate.observe(
            _observation(),
            key=key,
            target_value=1.0,
            reason="attempt to change authority",
        )


def test_observation_cannot_carry_authority():
    with pytest.raises(LearningGateError, match="learning_observation_cannot_carry_authority"):
        _observation(authority="execute")


def test_rollback_restores_previous_value():
    gate = AdaptiveLearningGate(min_samples=1)
    update = gate.observe(
        _observation(),
        key="research_success_rate",
        target_value=0.5,
        reason="verified result",
    )

    rolled_back = gate.rollback(update.update_id)

    assert rolled_back.rolled_back is True
    assert gate.get("ws-1", "research_success_rate") == 0.0
    with pytest.raises(LearningGateError, match="learning_update_already_rolled_back"):
        gate.rollback(update.update_id)


def test_learning_update_never_grants_authority():
    gate = AdaptiveLearningGate(min_samples=1)
    update = gate.observe(
        _observation(),
        key="research_success_rate",
        target_value=0.5,
        reason="verified result",
    )

    assert update.to_dict()["execution_authority_granted"] is False
