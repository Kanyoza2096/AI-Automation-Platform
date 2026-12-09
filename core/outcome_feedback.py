"""
Sprint 2 — Outcome feedback loop.

Closes the organism loop:
  decision → action → real outcome → Dreams / Council reliability

Call record_action_outcome(...) from:
  - publish_orchestration (immediate success/failure)
  - engagement_tracker (later quality signal)
  - human override API
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional, Sequence

logger = logging.getLogger("kanyoza.core.outcome_feedback")


async def record_action_outcome(
    *,
    outcome: str,  # success | failure | partial
    decision_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    platform_post_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    score: Optional[float] = None,
    source: str = "system",
    metadata: Optional[Dict[str, Any]] = None,
    verified: bool = False,
    evidence_refs: Sequence[str] = (),
    provenance: Optional[Mapping[str, Any]] = None,
    outcome_kind: str = "decision_outcome",
    business_verification: Any = None,
) -> Dict[str, Any]:
    """Record an outcome.

    Only a verified outcome may mutate a decision. An execution receipt is
    recorded as execution evidence only: it cannot be used as business outcome
    evidence and does not nudge Council or the business-outcome learning loop.
    Unverified human/client reports remain observations only.
    """
    from core.decision_gate import decision_gate

    if outcome not in {"success", "failure", "partial"}:
        raise ValueError("Invalid outcome")
    if outcome_kind not in {"decision_outcome", "execution_receipt", "business_outcome"}:
        raise ValueError("Invalid outcome_kind")
    if verified and outcome_kind == "decision_outcome":
        raise ValueError("Verified outcomes must be classified as execution_receipt or business_outcome")
    if score is not None:
        if isinstance(score, bool) or not 0.0 <= float(score) <= 1.0:
            raise ValueError("Outcome score must be between 0 and 1")
    if verified and outcome_kind == "execution_receipt" and (outcome != "success" or score is not None):
        raise ValueError("Execution receipt may verify success only and cannot set a business score")
    # Validate workspace ownership BEFORE mutating the decision.
    # Otherwise a cross-workspace feedback request could mutate the decision
    # and only then raise PermissionError.
    candidate = None
    if decision_id:
        candidate = decision_gate.get(decision_id)
    if candidate is None and correlation_id:
        candidate = decision_gate.find_by_correlation(correlation_id)
    if candidate is not None and workspace_id and candidate.workspace_id not in (workspace_id, "platform"):
        raise PermissionError("Outcome workspace mismatch")

    clean_refs = tuple(str(ref).strip() for ref in evidence_refs if str(ref).strip())
    ws = workspace_id or (candidate.workspace_id if candidate else None) or "default"
    corr = correlation_id or (candidate.correlation_id if candidate else None)
    dec_id = candidate.decision_id if candidate else decision_id
    if verified and outcome_kind == "business_outcome":
        if ws in {"", "default", "platform"}:
            raise ValueError("Verified business outcomes require an explicit tenant workspace")
        from core.business_outcome_capability import BusinessOutcomeVerification
        if not isinstance(business_verification, BusinessOutcomeVerification):
            raise ValueError("Business outcomes require a verifier-issued verification capability")
        if not business_verification.is_valid_for(workspace_id=ws, decision_id=str(dec_id or "")):
            raise PermissionError("Business outcome verification capability lineage mismatch")
        if candidate is None or candidate.workspace_id != ws:
            raise PermissionError("Business outcome workspace must exactly match an existing governed decision")
        if outcome != business_verification.outcome or score != business_verification.score:
            raise ValueError("Business outcome does not match its verified measurement")
        if clean_refs != (business_verification.evidence_ref,):
            raise ValueError("Business outcome evidence must match its verified measurement")
        trusted_provenance = business_verification.provenance()
        source = "trusted_business_outcome_verifier"
    else:
        trusted_provenance = dict(provenance or {})
    if verified:
        if candidate is None or not dec_id:
            raise ValueError("Verified outcomes require an existing governed decision")
        if candidate.workspace_id not in (ws, "platform"):
            raise PermissionError("Verified outcome workspace must match its decision")
    db = getattr(decision_gate, "_get_db", lambda: None)()

    if not verified:
        # Observation only. Never mutate the decision, never publish
        # ``outcome.recorded``, never nudge learning.
        try:
            if db is not None:
                db.table("decision_outcome_observations").insert({
                    "decision_id": dec_id,
                    "workspace_id": ws,
                    "correlation_id": corr,
                    "outcome": outcome,
                    "score": score,
                    "source": source,
                    "verified": False,
                    "metadata": metadata or {},
                }).execute()
        except Exception as exc:
            logger.debug("Unverified outcome observation soft-fail: %s", exc)
        return {
            "ok": False,
            "recorded": False,
            "verified": False,
            "learning_eligible": False,
            "outcome_kind": "operator_observation",
            "decision_id": dec_id,
            "correlation_id": corr,
            "outcome": outcome,
            "score": score,
            "reason": "unverified_outcome_observation_only",
        }

    if not clean_refs:
        raise ValueError("Verified outcomes require evidence_refs")
    if not dec_id and not corr:
        raise ValueError("Verified outcomes require a decision or correlation identity")

    # Persist authoritative evidence before mutating any in-memory decision or learner.
    if db is None and getattr(decision_gate, "_is_production", lambda: False)():
        raise RuntimeError("Outcome persistence unavailable in production")
    try:
        if db is not None and dec_id:
            db.table("decision_outcomes").insert({
                "decision_id": dec_id,
                "workspace_id": ws,
                "correlation_id": corr,
                "outcome": outcome,
                "score": score,
                "source": source,
                "platform_post_id": platform_post_id,
                "verified": True,
                "outcome_kind": outcome_kind,
                "evidence_refs": list(clean_refs),
                "provenance": trusted_provenance,
                "metadata": metadata or {},
            }).execute()
    except Exception as exc:
        logger.warning("Outcome persistence failed: %s", exc)
        if getattr(decision_gate, "_is_production", lambda: False)():
            raise RuntimeError("Outcome persistence unavailable in production") from exc


    decision = decision_gate.record_outcome(
        decision_id,
        correlation_id=correlation_id,
        outcome=outcome,
        score=score,
        source=source,
        platform_post_id=platform_post_id,
        metadata={
            **(metadata or {}),
            "verified": True,
            "outcome_kind": outcome_kind,
            "verified_execution": outcome_kind == "execution_receipt",
            "business_outcome_verified": outcome_kind == "business_outcome",
            "evidence_refs": list(clean_refs),
            "provenance": dict(provenance or {}),
        },
    )
    # Bus event for timeline + Dreams collectors
    try:
        from core.unified_bus import get_bus_sync
        bus = get_bus_sync()
        if bus:
            await bus.publish(
                "outcome.recorded",
                {
                    "workspace_id": ws,
                    "decision_id": dec_id,
                    "correlation_id": corr,
                    "outcome": outcome,
                    "score": score,
                    "source": source,
                    "platform_post_id": platform_post_id,
                    **(metadata or {}),
                    "outcome_kind": outcome_kind,
                    "verified_outcome": bool(verified and outcome_kind == "business_outcome"),
                    "verified_execution": bool(verified and outcome_kind == "execution_receipt"),
                    "business_outcome_verified": bool(verified and outcome_kind == "business_outcome"),
                    "evidence_refs": list(clean_refs),
                    "provenance": trusted_provenance,
                },
                source="outcome_feedback",
                workspace_id=ws,
                correlation_id=corr or "",
                decision_id=dec_id,
            )
    except Exception as exc:
        logger.debug("outcome bus soft: %s", exc)

    # A provider receipt proves execution, not whether a Director/Council
    # decision advanced its business objective. Keep that signal out of
    # Council reliability and business-outcome aggregates.
    if outcome_kind == "business_outcome":
        await _nudge_council(
            ws,
            outcome,
            score,
            decision,
            evidence_refs=clean_refs,
            provenance=trusted_provenance,
        )

        # Organism outcome counters represent measured business outcomes, not
        # generic decision annotations or provider execution receipts.
        try:
            from core.organism import organism_registry
            org = organism_registry.get(ws)
            if org:
                key = "outcomes_success" if outcome == "success" else "outcomes_failure"
                if outcome == "partial":
                    key = "outcomes_partial"
                org.stats[key] = org.stats.get(key, 0) + 1
        except Exception:
            pass

    return {
        "ok": decision is not None,
        "recorded": True,
        "verified": True,
        "outcome_kind": outcome_kind,
        "verified_execution": outcome_kind == "execution_receipt",
        "business_outcome_verified": outcome_kind == "business_outcome",
        "learning_eligible": outcome_kind == "business_outcome",
        "decision_id": dec_id,
        "correlation_id": corr,
        "outcome": outcome,
        "score": score,
        "evidence_refs": list(clean_refs),
    }


async def _nudge_council(
    workspace_id: str,
    outcome: str,
    score: Optional[float],
    decision,
    *,
    evidence_refs: Sequence[str] = (),
    provenance: Optional[Mapping[str, Any]] = None,
) -> None:
    try:
        from core.organism import organism_registry
        org = organism_registry.get_or_create(workspace_id)
        council = org.council
        if not council:
            return
        # Persist a typed, workspace-scoped observation. Reliability is not
        # nudged inline: Dreams consumes only the measured business-outcome
        # denominator and performs one aggregate update for this workspace.
        if score is not None:
            success_rate = max(0.0, min(1.0, float(score)))
        else:
            success_rate = 1.0 if outcome == "success" else (0.5 if outcome == "partial" else 0.0)

        # Store outcome in council memory if available
        mem = getattr(council, "memory", None)
        if mem and hasattr(mem, "record") and decision is not None:
            try:
                from council.models import DecisionState
                decision_state = (
                    DecisionState.APPROVED
                    if bool(getattr(decision, "approved", False))
                    else DecisionState.REJECTED
                )
                mem.record(
                    proposal_id=str(getattr(decision, "decision_id", "")),
                    decision=decision_state,
                    actual_outcome=outcome,
                    success_metric=success_rate,
                    verified=True,
                    outcome_kind="business_outcome",
                    workspace_id=workspace_id,
                    evidence_refs=evidence_refs,
                    provenance={
                        **dict(provenance or {}),
                        "verified_by": "server_business_outcome_verifier",
                    },
                )
            except Exception as exc:
                logger.debug("Council verified outcome memory write failed: %s", exc)
    except Exception as exc:
        logger.debug("council nudge soft: %s", exc)


def engagement_to_outcome(engagement_score: float, *, low: float = 0.01, high: float = 0.05) -> tuple:
    """Map engagement ratio to outcome + normalized score."""
    if engagement_score >= high:
        return "success", min(1.0, engagement_score / high)
    if engagement_score >= low:
        return "partial", 0.5 + 0.5 * (engagement_score - low) / max(high - low, 1e-9)
    return "failure", max(0.0, engagement_score / max(low, 1e-9) * 0.4)
