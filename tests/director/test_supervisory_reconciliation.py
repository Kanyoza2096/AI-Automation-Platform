from services.director.supervision.contracts import ScopeType, SupervisorIdentity, SupervisorScope
from services.director.supervision.reconciliation import (
    ReconciliationDisposition, ReconciliationEvidence, assess_interrupted_cycle,
)


def ident():
    return SupervisorIdentity(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), "ambient", "v1")


def ev(**kwargs):
    base = dict(identity=ident(), cycle_id="cycle-x", expected_version=3,
                 evidence_refs=("journal:cycle-x",), evidence_verified=True,
                 source_complete=True, observed_terminal_state="committed",
                 observed_digest="a" * 64)
    base.update(kwargs)
    return ReconciliationEvidence(**base)


def test_verified_commit_is_only_eligible_and_advisory():
    a = assess_interrupted_cycle(ev())
    assert a.disposition is ReconciliationDisposition.COMMIT_ELIGIBLE
    assert a.authority == "advisory" and a.grants_execution_authority is False


def test_incomplete_or_unverified_evidence_holds():
    assert assess_interrupted_cycle(ev(source_complete=False)).disposition is ReconciliationDisposition.HOLD
    assert assess_interrupted_cycle(ev(evidence_verified=False)).disposition is ReconciliationDisposition.HOLD


def test_missing_refs_or_digest_holds():
    assert assess_interrupted_cycle(ev(evidence_refs=())).disposition is ReconciliationDisposition.HOLD
    assert assess_interrupted_cycle(ev(observed_digest=None)).disposition is ReconciliationDisposition.HOLD


def test_provider_replay_is_never_recommended():
    assert assess_interrupted_cycle(ev(provider_replay_required=True)).disposition is ReconciliationDisposition.HOLD


def test_confirmed_failure_is_eligible_but_not_executed():
    assert assess_interrupted_cycle(ev(observed_terminal_state="failed")).disposition is ReconciliationDisposition.FAIL_ELIGIBLE


def test_unconfirmed_outcome_holds():
    assert assess_interrupted_cycle(ev(observed_terminal_state=None)).disposition is ReconciliationDisposition.HOLD
