"""World-model handling of Colony collaboration references.

The cognition world model recognises a ``collaboration_run:`` reference prefix.
A colony mission has no collaboration run, so this pins that the helpers accept
the prefix form without raising and that no provenance is invented for it.
Read-only: nothing here builds or mutates Director state.
"""
from __future__ import annotations

import inspect

from services.director.cognition import world_model


def _prefixes() -> tuple[str, ...]:
    found: list[str] = []

    def collect(value: object) -> None:
        if isinstance(value, str) and "collaboration_run:" in value:
            found.append(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                if isinstance(item, str) and "collaboration_run:" in item:
                    found.append(item)

    for name, value in vars(world_model).items():
        if name.startswith("__"):
            continue
        collect(value)
    return tuple(found)


def test_the_world_model_declares_the_collaboration_run_prefix():
    assert _prefixes(), "no collaboration_run: prefix declared in world_model"


def test_canonical_entity_id_accepts_a_collaboration_reference():
    canonical = getattr(world_model, "canonical_entity_id", None)
    assert canonical is not None

    result = canonical("collaboration_run:run-abc123")

    assert isinstance(result, str)
    assert result.strip()


def test_canonical_entity_id_is_deterministic_for_the_same_reference():
    canonical = world_model.canonical_entity_id

    assert canonical("collaboration_run:run-abc123") == canonical("collaboration_run:run-abc123")


def test_a_colony_mission_state_invents_no_collaboration_reference():
    """Absent provenance must stay absent, not be defaulted to a run id."""
    source = inspect.getsource(world_model)

    assert "source_collaboration_run_id" not in source
