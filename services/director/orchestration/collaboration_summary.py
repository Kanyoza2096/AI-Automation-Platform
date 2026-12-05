"""Read-only collaboration projection for Mission Control and the API.

The projection is derived from persisted mission state. It never mutates the
mission, calls an engine, or grants execution authority.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _bounded_counter(values: list[str], *, limit: int = 10) -> dict[str, int]:
    counts = Counter(value for value in values if value)
    return dict(counts.most_common(limit))


def _challenge_view(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "challenge_id": _text(item.get("challenge_id")),
        "claim_id": _text(item.get("claim_id")),
        "task_id": _text(item.get("task_id")) or None,
        "challenger_engine": _text(item.get("challenger_engine")),
        "status": _text(item.get("status")) or "open",
        "evidence_refs": [
            _text(ref) for ref in (item.get("evidence_refs") or []) if _text(ref)
        ][:5],
        "round": int(item.get("round") or 0),
        "provenance": _text(item.get("provenance")),
    }


def _disagreement_view(item: Mapping[str, Any]) -> dict[str, Any]:
    positions = _mapping(item.get("positions"))
    return {
        "disagreement_id": _text(item.get("disagreement_id")),
        "summary": _text(item.get("summary"))[:500],
        "task_id": _text(item.get("task_id")) or None,
        "claim_ids": [
            _text(claim) for claim in (item.get("claim_ids") or []) if _text(claim)
        ][:5],
        "detected_by": _text(item.get("detected_by")),
        "detected_by_type": _text(item.get("detected_by_type")),
        "position_engines": sorted(_text(engine) for engine in positions if _text(engine))[:4],
        "status": _text(item.get("status")) or "open",
        "provenance": _text(item.get("provenance")),
        "resolution_provenance": _text(item.get("resolution_provenance")),
    }


def _resolution_view(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "disagreement_id": _text(item.get("disagreement_id")),
        "resolved_by": _text(item.get("resolved_by")),
        "resolved_by_type": _text(item.get("resolved_by_type")),
        "resolution_provenance": _text(item.get("resolution_provenance")),
        "structured": bool(item.get("structured")),
    }


def summarize_collaboration(state: Mapping[str, Any] | None) -> dict[str, Any]:
    state = _mapping(state)
    pending_questions = _mapping(state.get("pending_questions"))
    reconciled_questions = [
        item
        for item in (state.get("reconciled_questions") or [])
        if isinstance(item, Mapping)
    ]
    challenges = [
        item
        for item in (state.get("collaboration_challenges") or [])
        if isinstance(item, Mapping)
    ]
    disagreements = [
        item
        for item in (state.get("collaboration_disagreements") or [])
        if isinstance(item, Mapping)
    ]
    resolved_disagreements = [
        item
        for item in (state.get("resolved_disagreements") or [])
        if isinstance(item, Mapping)
    ]
    evidence_refs = [
        item
        for item in (state.get("evidence_refs") or [])
        if isinstance(item, Mapping)
    ]
    unresolved_ids = [
        _text(item) for item in (state.get("unresolved_disagreements") or [])
        if _text(item)
    ]
    budget = _mapping(state.get("budget"))
    evidence_tasks = {
        _text(item.get("task_id"))
        for item in evidence_refs
        if _text(item.get("task_id"))
    }

    return {
        "authority": "none",
        "side_effect_class": "advisory_only",
        "questions": {
            "pending_count": len(pending_questions),
            "reconciled_count": len(reconciled_questions),
            "pending_ids": sorted(_text(key) for key in pending_questions if _text(key))[:10],
            "by_resolution": _bounded_counter(
                [_text(item.get("resolution")) for item in reconciled_questions]
            ),
        },
        "challenges": {
            "count": len(challenges),
            "open_count": sum(
                1 for item in challenges if (_text(item.get("status")) or "open") == "open"
            ),
            "by_task": _bounded_counter(
                [_text(item.get("task_id")) for item in challenges]
            ),
            "by_engine": _bounded_counter(
                [_text(item.get("challenger_engine")) for item in challenges]
            ),
            "recent": [_challenge_view(item) for item in challenges[-5:]],
        },
        "disagreements": {
            "unresolved_count": len(unresolved_ids),
            "structured_count": len(disagreements),
            "resolved_count": len(resolved_disagreements),
            "open_ids": unresolved_ids[:10],
            "position_count": sum(
                len(_mapping(item.get("positions"))) for item in disagreements
            ),
            "by_detector": _bounded_counter(
                [_text(item.get("detected_by")) for item in disagreements]
            ),
            "recent": [_disagreement_view(item) for item in disagreements[-5:]],
            "recent_resolutions": [
                _resolution_view(item) for item in resolved_disagreements[-5:]
            ],
        },
        "agreement": {
            "classification": (
                "disputed"
                if unresolved_ids
                else "uncontested"
                if evidence_refs
                else "unestablished"
            ),
            "open_disagreement_count": len(unresolved_ids),
            "evidence_reference_count": len(evidence_refs),
        },
        "contradictions": {
            "count": sum(
                1
                for item in disagreements
                if len(_mapping(item.get("positions"))) >= 2
            ),
            "open_count": sum(
                1
                for item in disagreements
                if len(_mapping(item.get("positions"))) >= 2
                and _text(item.get("status")) != "resolved"
            ),
        },
        "evidence_exchange": {
            "total_refs": len(evidence_refs),
            "task_count": len(evidence_tasks),
            "by_source_engine": _bounded_counter(
                [_text(item.get("source_engine")) for item in evidence_refs]
            ),
            "by_context": _bounded_counter(
                [_text(item.get("context")) for item in evidence_refs]
            ),
        },
        "provenance": {
            "pending_question_messages": len(pending_questions),
            "reconciled_question_messages": len(reconciled_questions),
            "structured_challenges": sum(
                1 for item in challenges if item.get("evidence_refs")
            ),
            "structured_disagreements": sum(
                1 for item in disagreements if _mapping(item.get("positions"))
            ),
            "legacy_disagreements": sum(
                1
                for item in disagreements
                if _text(item.get("provenance")) == "legacy_unstructured"
            ),
            "resolved_with_provenance": sum(
                1
                for item in resolved_disagreements
                if _text(item.get("resolution_provenance"))
            ),
        },
        "loop_guard": {
            "active_reasoning_round": int(state.get("active_reasoning_round") or 0),
            "max_rounds": int(budget.get("max_rounds") or 0),
            "pending_question_count": len(pending_questions),
            "open_disagreement_count": len(unresolved_ids),
            "challenge_count": len(challenges),
            "evidence_reference_count": len(evidence_refs),
            "limits": {
                "max_challenges": 25,
                "max_challenges_per_task": 5,
                "max_challenges_per_engine": 10,
                "max_open_disagreements": 25,
                "max_disagreements_per_task": 5,
                "max_evidence_references": 50,
            },
        },
    }
