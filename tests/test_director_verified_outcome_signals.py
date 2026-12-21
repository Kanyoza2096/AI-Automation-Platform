"""Advisory-only verified-outcome PerformanceSignalProvider.

Proves the provider is default-off, consumes only signed independent PASS/FAIL
outcomes with canonical attribution, rejects unverified / self-verified /
cross-workspace / missing-attribution / mutable / duplicate / stale evidence,
treats provider errors as safe exploration, and never grants authority.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.orchestration.adaptive_allocation import (
    MissionAllocationLimits,
    TRUST_VERIFIED,
    allocate_swarm,
)
from services.director.orchestration.swarm_planning import SwarmCandidate
from services.director.orchestration.verified_outcome_signals import (
    InMemoryVerifiedOutcomeReader,
    VerifiedOutcomeSignalProvider,
)
from services.verification.verified_outcomes import (
    VerifiedOutcome,
    sign_verified_outcome,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
FRESH = (NOW - timedelta(hours=1)).isoformat()
STALE = (NOW - timedelta(days=90)).isoformat()
VERIFIER = "kdo-native-verifier"
WORKSPACE = "ws"
MISSION = "m1"


def make_outcome(
    *,
    key,
    engine_id="research",
    capability="research.analyze",
    result="PASS",
    verified_at=FRESH,
    verification_id="v1",
    workspace=WORKSPACE,
    verifier_id=VERIFIER,
):
    outcome = VerifiedOutcome(
        verification_id=verification_id,
        workspace_id=workspace,
        mission_id=MISSION,
        task_id="t1",
        engine_id=engine_id,
        capability=capability,
        producer_id=engine_id,
        verifier_id=verifier_id,
        result=result,
        record_hash="a" * 64,
        verified_at=verified_at,
    )
    return sign_verified_outcome(outcome, key, signer_key_id=verifier_id)


def provider(reader, key, *, enabled=True, **kwargs):
    return VerifiedOutcomeSignalProvider(
        reader=reader,
        trusted_verifiers={VERIFIER: key.public_key()},
        enabled=enabled,
        now=lambda: NOW,
        **kwargs,
    )


def signals(provider_, engine="research", capability="research.analyze"):
    return provider_.signals_for(
        workspace_id=WORKSPACE,
        mission_id=MISSION,
        engine_id=engine,
        capability=capability,
    )


# --------------------------------------------------------------------------
# Default-off and authority
# --------------------------------------------------------------------------
def test_provider_is_default_off():
    key = Ed25519PrivateKey.generate()
    reader = InMemoryVerifiedOutcomeReader([make_outcome(key=key)])
    provider_ = VerifiedOutcomeSignalProvider(
        reader=reader, trusted_verifiers={VERIFIER: key.public_key()}
    )
    assert provider_.enabled is False
    assert signals(provider_) == ()


def test_provider_requires_reader_and_keys_to_enable():
    key = Ed25519PrivateKey.generate()
    assert VerifiedOutcomeSignalProvider(
        reader=None, trusted_verifiers={VERIFIER: key.public_key()}, enabled=True
    ).enabled is False
    assert VerifiedOutcomeSignalProvider(
        reader=InMemoryVerifiedOutcomeReader(), trusted_verifiers=None, enabled=True
    ).enabled is False


def test_provider_grants_no_authority():
    key = Ed25519PrivateKey.generate()
    provider_ = provider(InMemoryVerifiedOutcomeReader(), key)
    assert provider_.grants_publish_authority is False
    assert provider_.execution_authority_granted is False
    view = provider_.to_operator_view()
    assert view["authority"] == "advisory_only"
    assert view["grants_publish_authority"] is False
    assert view["execution_authority_granted"] is False


# --------------------------------------------------------------------------
# Valid signals
# --------------------------------------------------------------------------
def test_provider_emits_verified_signal_from_signed_pass():
    key = Ed25519PrivateKey.generate()
    reader = InMemoryVerifiedOutcomeReader(
        [make_outcome(key=key, verification_id="v1"), make_outcome(key=key, verification_id="v2")]
    )
    provider_ = provider(reader, key)
    result = signals(provider_)
    assert len(result) == 1
    signal = result[0]
    assert signal.trust == TRUST_VERIFIED
    assert signal.score == 1.0
    assert signal.sample_count == 2
    assert signal.engine_id == "research"
    assert signal.capability == "research.analyze"
    assert signal.produced_by != "research"  # never the engine itself
    assert signal.independent is True


def test_provider_aggregates_pass_fail_into_rate():
    key = Ed25519PrivateKey.generate()
    reader = InMemoryVerifiedOutcomeReader(
        [
            make_outcome(key=key, result="PASS", verification_id="v1"),
            make_outcome(key=key, result="FAIL", verification_id="v2"),
        ]
    )
    result = signals(provider(reader, key))
    assert len(result) == 1
    assert result[0].score == 0.5
    assert result[0].sample_count == 2


# --------------------------------------------------------------------------
# Fail-closed matrix
# --------------------------------------------------------------------------
class RawReader:
    def __init__(self, rows, *, fail=False):
        self.rows = list(rows)
        self.fail = fail

    def outcomes_for(self, **kwargs):
        if self.fail:
            raise RuntimeError("reader unavailable")
        return list(self.rows)


def test_provider_rejects_unverified_signature():
    signing = Ed25519PrivateKey.generate()
    trusted = Ed25519PrivateKey.generate()
    reader = InMemoryVerifiedOutcomeReader([make_outcome(key=signing)])
    provider_ = VerifiedOutcomeSignalProvider(
        reader=reader,
        trusted_verifiers={VERIFIER: trusted.public_key()},
        enabled=True,
        now=lambda: NOW,
    )
    assert signals(provider_) == ()


def test_provider_rejects_self_verified_row():
    key = Ed25519PrivateKey.generate()
    # verifier == producer is rejected by the schema before any signal.
    raw = {
        "verification_id": "v1",
        "workspace_id": WORKSPACE,
        "mission_id": MISSION,
        "task_id": "t1",
        "engine_id": "research",
        "capability": "research.analyze",
        "producer_id": "research",
        "verifier_id": "research",
        "result": "PASS",
        "record_hash": "a" * 64,
        "verified_at": FRESH,
        "signature": "ed25519:abc",
        "signer_key_id": "research",
    }
    assert signals(provider(RawReader([raw]), key)) == ()


def test_provider_rejects_cross_workspace_row():
    key = Ed25519PrivateKey.generate()
    foreign = make_outcome(key=key, workspace="ws-other")
    assert signals(provider(RawReader([foreign]), key)) == ()


def test_provider_rejects_missing_attribution():
    key = Ed25519PrivateKey.generate()
    raw = {
        "verification_id": "v1",
        "workspace_id": WORKSPACE,
        "mission_id": MISSION,
        "task_id": "t1",
        "capability": "research.analyze",
        "producer_id": "research",
        "verifier_id": VERIFIER,
        "result": "PASS",
        "record_hash": "a" * 64,
        "verified_at": FRESH,
    }
    assert signals(provider(RawReader([raw]), key)) == ()


def test_provider_rejects_mutable_evidence():
    key = Ed25519PrivateKey.generate()
    signed = make_outcome(key=key)
    tampered = {**signed.to_dict(), "capability": "content.draft_text"}
    # The tampered row no longer matches the signed payload and is dropped.
    provider_ = VerifiedOutcomeSignalProvider(
        reader=RawReader([tampered]),
        trusted_verifiers={VERIFIER: key.public_key()},
        enabled=True,
        now=lambda: NOW,
    )
    assert provider_.signals_for(
        workspace_id=WORKSPACE, mission_id=MISSION, engine_id="research",
        capability="content.draft_text",
    ) == ()


def test_provider_deduplicates_identical_rows():
    key = Ed25519PrivateKey.generate()
    signed = make_outcome(key=key)
    reader = RawReader([signed, signed])
    result = signals(provider(reader, key))
    assert len(result) == 1
    assert result[0].sample_count == 1


def test_provider_rejects_stale_rows():
    key = Ed25519PrivateKey.generate()
    reader = InMemoryVerifiedOutcomeReader([make_outcome(key=key, verified_at=STALE)])
    provider_ = provider(reader, key, retention_seconds=3600)
    assert signals(provider_) == ()


def test_provider_reader_error_is_safe_exploration():
    key = Ed25519PrivateKey.generate()
    provider_ = provider(RawReader([], fail=True), key)
    assert signals(provider_) == ()


# --------------------------------------------------------------------------
# Integration with adaptive allocation
# --------------------------------------------------------------------------
class Adapter:
    def __init__(self, *capabilities):
        self.capabilities = frozenset(capabilities)


class Registry:
    def __init__(self):
        self.adapters = {
            "research": Adapter("research.analyze"),
            "drafting": Adapter("content.draft_text"),
        }

    def get(self, engine_id):
        return self.adapters[engine_id]


def candidates():
    return [
        SwarmCandidate(
            agent_id="a-research", task_id="t1", engine_id="research",
            capability="research.analyze", role="research", priority=9,
            estimated_tokens=1000,
        ),
        SwarmCandidate(
            agent_id="a-drafting", task_id="t1", engine_id="drafting",
            capability="content.draft_text", role="drafting", priority=1,
            estimated_tokens=1000,
        ),
    ]


def allocate(provider_):
    return allocate_swarm(
        candidates=candidates(),
        task_ids=["t1"],
        registry=Registry(),
        complexity_score=0.2,
        limits=MissionAllocationLimits(
            max_agents=1, max_parallel_agents=1, max_agents_per_task=1
        ),
        signals=provider_,
        workspace_id=WORKSPACE,
        mission_id=MISSION,
        now=NOW,
    )


def test_verified_signals_rerank_within_bounds():
    key = Ed25519PrivateKey.generate()
    rows = [
        make_outcome(key=key, engine_id="research", capability="research.analyze",
                     result="FAIL", verification_id=f"r{i}") for i in range(6)
    ] + [
        make_outcome(key=key, engine_id="drafting", capability="content.draft_text",
                     result="PASS", verification_id=f"d{i}") for i in range(6)
    ]
    provider_ = provider(InMemoryVerifiedOutcomeReader(rows), key)
    plan = allocate(provider_)
    assert [item.agent_id for item in plan.selected] == ["a-drafting"]
    assert plan.execution_authority_granted is False
    assert plan.grants_publish_authority is False


def test_default_off_provider_keeps_base_priority():
    key = Ed25519PrivateKey.generate()
    rows = [
        make_outcome(key=key, engine_id="drafting", capability="content.draft_text",
                     result="PASS", verification_id="d1")
    ]
    provider_ = provider(InMemoryVerifiedOutcomeReader(rows), key, enabled=False)
    plan = allocate(provider_)
    assert [item.agent_id for item in plan.selected] == ["a-research"]


def test_provider_error_keeps_safe_exploration():
    key = Ed25519PrivateKey.generate()
    plan = allocate(provider(RawReader([], fail=True), key))
    assert [item.agent_id for item in plan.selected] == ["a-research"]
