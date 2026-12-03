"""Pure reconciliation assessment for interrupted supervisory cycles.
No mutation, persistence, or provider replay occurs in this module.
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from .contracts import SupervisorIdentity


class ReconciliationDisposition(str, Enum):
    HOLD = "hold"
    COMMIT_ELIGIBLE = "commit_eligible"
    FAIL_ELIGIBLE = "fail_eligible"


@dataclass(frozen=True)
class ReconciliationEvidence:
    identity: SupervisorIdentity
    cycle_id: str
    expected_version: int
    evidence_refs: tuple[str, ...]
    observed_terminal_state: str | None = None
    observed_digest: str | None = None
    evidence_verified: bool = False
    source_complete: bool = False
    provider_replay_required: bool = False

    def __post_init__(self):
        if not self.cycle_id or not self.cycle_id.strip():
            raise ValueError("reconciliation_cycle_id_required")
        if isinstance(self.expected_version, bool) or not isinstance(self.expected_version, int) or self.expected_version < 0:
            raise ValueError("reconciliation_expected_version_invalid")
        refs = tuple(str(ref).strip() for ref in self.evidence_refs)
        if any(not ref for ref in refs) or len(set(refs)) != len(refs):
            raise ValueError("reconciliation_evidence_refs_invalid")
        object.__setattr__(self, "evidence_refs", refs)
        if self.observed_digest is not None:
            digest = self.observed_digest.strip().lower()
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("reconciliation_digest_invalid")
            object.__setattr__(self, "observed_digest", digest)


@dataclass(frozen=True)
class ReconciliationAssessment:
    disposition: ReconciliationDisposition
    reason_code: str
    identity: SupervisorIdentity
    cycle_id: str
    expected_version: int
    evidence_refs: tuple[str, ...]
    authority: str = "advisory"
    grants_execution_authority: bool = False


def assess_interrupted_cycle(evidence: ReconciliationEvidence) -> ReconciliationAssessment:
    """Assess eligibility only; a caller must separately verify durable state and CAS."""
    base = dict(identity=evidence.identity, cycle_id=evidence.cycle_id,
                 expected_version=evidence.expected_version, evidence_refs=evidence.evidence_refs)
    if evidence.provider_replay_required:
        return ReconciliationAssessment(ReconciliationDisposition.HOLD, "provider_replay_forbidden", **base)
    if not evidence.evidence_verified:
        return ReconciliationAssessment(ReconciliationDisposition.HOLD, "evidence_unverified", **base)
    if not evidence.source_complete:
        return ReconciliationAssessment(ReconciliationDisposition.HOLD, "source_incomplete", **base)
    if not evidence.evidence_refs:
        return ReconciliationAssessment(ReconciliationDisposition.HOLD, "evidence_refs_missing", **base)
    if evidence.observed_terminal_state == "committed":
        if evidence.observed_digest is None:
            return ReconciliationAssessment(ReconciliationDisposition.HOLD, "committed_digest_missing", **base)
        return ReconciliationAssessment(ReconciliationDisposition.COMMIT_ELIGIBLE, "durable_commit_confirmed", **base)
    if evidence.observed_terminal_state == "failed":
        return ReconciliationAssessment(ReconciliationDisposition.FAIL_ELIGIBLE, "durable_failure_confirmed", **base)
    return ReconciliationAssessment(ReconciliationDisposition.HOLD, "durable_outcome_not_confirmed", **base)
