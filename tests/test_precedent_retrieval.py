"""Precedent retrieval: brief similarity, explicit trust labels, no authority."""
from __future__ import annotations

import pytest

from services.director.orchestration.precedent import (
    TRUST_CAUTIONARY,
    TRUST_TRUSTED,
    TRUST_UNVERIFIED,
    PrecedentError,
    PrecedentRecord,
    record_from_mapping,
    retrieve_precedents,
)

BRIEF = "Write a devotional post on grace for the Facebook gospel page."


def _record(mission_id: str = "m-past", **overrides) -> PrecedentRecord:
    payload = {
        "mission_id": mission_id,
        "workspace_id": "workspace-a",
        "brief": BRIEF,
        "sector": "faith",
        "capabilities": ("content_writer", "theologian_reviewer"),
        "grade": "strong",
        "artifact_refs": ("blob://post-1",),
    }
    payload.update(overrides)
    return PrecedentRecord(**payload)


def _query(**overrides) -> PrecedentRecord:
    return _record("m-now", **overrides)


def test_identical_brief_ranks_first():
    pack = retrieve_precedents(query=_query(), memory=[_record("m-past-1")])

    assert len(pack.matches) == 1
    assert pack.matches[0].score > 0.9
    assert "brief" in pack.matches[0].matched_features


def test_closer_brief_outranks_unrelated_one():
    close = _record("m-close", brief="Write a devotional post on grace for our gospel page.")
    far = _record("m-far", brief="Reconcile the quarterly inventory ledger for the warehouse.")

    pack = retrieve_precedents(query=_query(), memory=[far, close], min_score=0.0)

    assert [match.record.mission_id for match in pack.matches] == ["m-close", "m-far"]


def test_sector_match_contributes():
    same_sector = _record("m-same", brief="Unrelated wording entirely here.", sector="faith")
    other_sector = _record("m-other", brief="Unrelated wording entirely here.", sector="commerce")

    pack = retrieve_precedents(query=_query(), memory=[other_sector, same_sector], min_score=0.0)

    assert pack.matches[0].record.mission_id == "m-same"
    assert "sector" in pack.matches[0].matched_features


def test_capability_overlap_contributes():
    with_caps = _record("m-caps", brief="Different topic.", sector="", capabilities=("content_writer",))
    without = _record("m-none", brief="Different topic.", sector="", capabilities=("ledger_clerk",))

    pack = retrieve_precedents(query=_query(), memory=[without, with_caps], min_score=0.0)

    assert pack.matches[0].record.mission_id == "m-caps"
    assert "capabilities" in pack.matches[0].matched_features


def test_cross_workspace_is_excluded():
    foreign = _record("m-foreign", workspace_id="workspace-b")

    pack = retrieve_precedents(query=_query(), memory=[foreign])

    assert pack.matches == ()
    assert pack.excluded == (("m-foreign", "cross_workspace"),)


def test_query_mission_is_excluded():
    pack = retrieve_precedents(query=_query(), memory=[_query()])

    assert pack.matches == ()
    assert pack.excluded == (("m-now", "self"),)


def test_below_threshold_is_excluded_with_reason():
    unrelated = _record("m-unrelated", brief="Audit warehouse inventory counts.", sector="commerce", capabilities=())

    pack = retrieve_precedents(query=_query(), memory=[unrelated], min_score=0.5)

    assert pack.matches == ()
    assert pack.excluded == (("m-unrelated", "below_similarity_threshold"),)


def test_trust_labels_follow_grade():
    assert _record(grade="strong").trust == TRUST_TRUSTED
    assert _record(grade="usable").trust == TRUST_TRUSTED
    assert _record(grade="weak").trust == TRUST_CAUTIONARY
    assert _record(grade="unusable").trust == TRUST_UNVERIFIED
    assert _record(grade="").trust == TRUST_UNVERIFIED


def test_limit_is_respected_and_order_is_deterministic():
    records = [_record(f"m-{index:02d}") for index in range(5)]

    pack = retrieve_precedents(query=_query(), memory=records, limit=2)

    assert len(pack.matches) == 2
    assert [match.record.mission_id for match in pack.matches] == ["m-00", "m-01"]


def test_empty_memory_yields_empty_pack():
    pack = retrieve_precedents(query=_query(), memory=[])

    assert pack.matches == ()
    assert pack.considered == 0
    assert "No comparable precedent found" in pack.to_prompt_block()


def test_prompt_block_states_evidence_only_and_labels_trust():
    memory = [
        _record("m-trusted", grade="strong"),
        _record("m-weak", grade="weak", brief="A devotional post on grace."),
    ]

    block = retrieve_precedents(query=_query(), memory=memory).to_prompt_block()

    assert "Evidence only" in block
    assert "not authorisation" in block
    assert TRUST_TRUSTED in block
    assert TRUST_CAUTIONARY in block


def test_prompt_block_is_truncated_to_budget():
    memory = [_record(f"m-{index:03d}") for index in range(50)]

    block = retrieve_precedents(query=_query(), memory=memory, limit=50).to_prompt_block(max_chars=400)

    assert len(block) <= 400
    assert "truncated" in block


def test_pack_never_grants_publish_authority():
    pack = retrieve_precedents(query=_query(), memory=[_record()])

    assert pack.grants_publish_authority is False
    assert pack.to_operator_view()["grants_publish_authority"] is False


def test_record_requires_identity():
    with pytest.raises(PrecedentError):
        PrecedentRecord(mission_id="", workspace_id="workspace-a", brief=BRIEF)


def test_invalid_limit_is_rejected():
    with pytest.raises(PrecedentError):
        retrieve_precedents(query=_query(), memory=[], limit=0)


def test_record_from_mapping_round_trips():
    record = record_from_mapping(
        {
            "mission_id": "m-1",
            "workspace_id": "workspace-a",
            "brief": BRIEF,
            "sector": "Faith",
            "capabilities": ["content_writer"],
            "grade": "Usable",
        }
    )

    assert record.sector == "faith"
    assert record.grade == "usable"
    assert record.trust == TRUST_TRUSTED
