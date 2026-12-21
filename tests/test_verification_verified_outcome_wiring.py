"""Verifier engine projects a durable verified outcome, fail-closed.

The projection is opt-in (writer + attribution resolver) and never fails an
already-persisted signed verification.
"""
from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import build_evidence_record
from services.verification.engine import (
    NativeKdoVerificationEngine,
    VerificationAssessment,
    VerificationTask,
)
from services.verification.verified_outcomes import (
    AttributionResolution,
    REASON_AMBIGUOUS_MULTI_AGENT,
    verify_verified_outcome_signature,
)

VERIFIER = "kdo-native-verifier"
PRODUCER = "engine-a"


class EvidenceSource:
    async def load_task_evidence(self, *, workspace_id, mission_id, task_id):
        return [
            build_evidence_record(
                evidence_id="evidence:1",
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                source="trusted-source",
                source_type="canonical_task_artifact",
                content={"result": "complete"},
                trust_class="authoritative",
            )
        ]


class Reviewer:
    def __init__(self, result="PASS"):
        self.result = result

    async def review(self, task, evidence):
        return VerificationAssessment(
            result=self.result,
            reason="Deterministic reviewer decision for the test.",
            method="native_kdo_independent_review",
        )


class RecordStore:
    def __init__(self):
        self.records = []

    async def persist(self, record):
        self.records.append(record)


class Resolver:
    def __init__(self, resolution):
        self.resolution = resolution

    def resolve(self, record):
        return self.resolution


class Writer:
    def __init__(self, *, fail=False):
        self.outcomes = []
        self.fail = fail

    def persist(self, outcome):
        if self.fail:
            raise RuntimeError("verified outcome store unavailable")
        self.outcomes.append(outcome)


def task():
    return VerificationTask(
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        producer_id=PRODUCER,
        objective="Check the completed task against its evidence.",
    )


def engine(*, reviewer=None, writer=None, resolver=None, key=None):
    key = key or Ed25519PrivateKey.generate()
    return (
        NativeKdoVerificationEngine(
            verifier_id=VERIFIER,
            private_signing_key=key,
            evidence_source=EvidenceSource(),
            reviewer=reviewer or Reviewer(),
            record_store=RecordStore(),
            verified_outcome_writer=writer,
            attribution_resolver=resolver,
        ),
        key,
    )


RESOLVED = AttributionResolution.ok(engine_id=PRODUCER, capability="research.analyze")


@pytest.mark.asyncio
async def test_engine_projects_signed_outcome_on_pass():
    writer = Writer()
    eng, key = engine(writer=writer, resolver=Resolver(RESOLVED))
    record = await eng.verify_task(task=task(), verification_id="verify-1")

    assert record.result == "PASS"
    assert len(writer.outcomes) == 1
    outcome = writer.outcomes[0]
    assert outcome.verification_id == "verify-1"
    assert outcome.engine_id == outcome.producer_id == PRODUCER
    assert outcome.capability == "research.analyze"
    trusted = {VERIFIER: key.public_key()}
    assert verify_verified_outcome_signature(outcome, trusted) is True


@pytest.mark.asyncio
async def test_engine_does_not_project_uncertain_result():
    writer = Writer()
    eng, _key = engine(reviewer=Reviewer(result="UNCERTAIN"), writer=writer, resolver=Resolver(RESOLVED))
    record = await eng.verify_task(task=task(), verification_id="verify-2")
    assert record.result == "UNCERTAIN"
    assert writer.outcomes == []


@pytest.mark.asyncio
async def test_engine_does_not_project_ambiguous_attribution():
    writer = Writer()
    eng, _key = engine(
        writer=writer,
        resolver=Resolver(AttributionResolution.refused(REASON_AMBIGUOUS_MULTI_AGENT)),
    )
    record = await eng.verify_task(task=task(), verification_id="verify-3")
    assert record.result == "PASS"
    assert writer.outcomes == []


@pytest.mark.asyncio
async def test_engine_swallows_projection_writer_failure():
    eng, _key = engine(writer=Writer(fail=True), resolver=Resolver(RESOLVED))
    record = await eng.verify_task(task=task(), verification_id="verify-4")
    # The signed verification still succeeds even though projection failed.
    assert record.result == "PASS"


@pytest.mark.asyncio
async def test_engine_swallows_attribution_resolver_failure():
    class BrokenResolver:
        def resolve(self, record):
            raise RuntimeError("attribution source down")

    writer = Writer()
    eng, _key = engine(writer=writer, resolver=BrokenResolver())
    record = await eng.verify_task(task=task(), verification_id="verify-5")
    assert record.result == "PASS"
    assert writer.outcomes == []


@pytest.mark.asyncio
async def test_engine_default_off_projects_nothing():
    eng, _key = engine()  # no writer, no resolver
    record = await eng.verify_task(task=task(), verification_id="verify-6")
    assert record.result == "PASS"
    assert eng._verified_outcome_writer is None
