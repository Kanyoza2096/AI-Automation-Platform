"""Fail-closed regression tests for uncertain worker waves and publish handoff.

Production incident (2026-12-17, mission_137824031295f65b1cd9): a scheduled
Director mission dispatched two worker waves, one wave came back uncertain, and
the governed publish handoff was never attempted. The dispatch receipt reported
``publish_handoff: null``, which the scheduled processor logged as
``status=missing reason=receipt_missing``. These tests pin the contract:

* an uncertain wave is never converted into success, retried, finalized or
  published;
* reconciliation is derived idempotently from durable receipts;
* every dispatch outcome carries an explicit publish handoff receipt;
* verification stays blocked without trusted verifier keys and a canonical
  evidence source (WP-04).
"""
from __future__ import annotations

import base64
import logging
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from services.director.evidence_verification import (
    EvidenceContractError,
    EvidenceRegistry,
    VerificationAuthority,
    VerificationContractError,
    build_evidence_record,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration import AdapterRegistry
from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionTransitionRejected,
)
from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
)
from services.director_workload_identity_client import DirectorWorkloadClient
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


def _seed_b64() -> str:
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _client() -> DirectorWorkloadClient:
    return DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )


def _draft_candidate() -> dict:
    return {
        "agent_id": "agent-draft",
        "task_id": "task-a",
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "role": "Drafter",
        "priority": 1,
        "estimated_tokens": 100,
    }


def _dispatch(client: DirectorWorkloadClient, *, publish_handoff: bool = True):
    return client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a"],
        correlation_id="corr-a",
        request_id="request-a",
        task_dependencies={"task-a": []},
        candidate_assignments=[_draft_candidate()],
        publish_handoff=publish_handoff,
    )


# ── Uncertain worker wave: block, reconcile, never publish ──────────────────


def test_uncertain_worker_wave_blocks_finalization_and_publish_handoff():
    client = _client()
    calls: list[str] = []

    def fake_authorized_post(path, body):
        calls.append(path)
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-draft"],
                "agents": {"agent-draft": {"task_id": "task-a", "status": "spawned"}},
            }
        if path.endswith("/worker-wave"):
            return {
                "wave_id": "wave-1",
                "status": "needs_reconciliation",
                "results": [{"agent_id": "agent-draft", "status": "timeout"}],
            }
        raise AssertionError(f"unexpected call {path}")

    client._authorized_post = fake_authorized_post

    result = _dispatch(client)

    assert not any(path.endswith("/advisory/finalize") for path in calls)
    assert not any(path.endswith("/publish/handoff") for path in calls)
    assert result["status"] == "reconciliation_required"
    assert result["stop_reason"] == "uncertain_worker_wave_requires_reconciliation"
    assert result["blocked_reason"] == "uncertain_worker_wave_requires_reconciliation"
    assert result["blocked_task_ids"] == ["task-a"]
    assert result["mission_finalization"] is None
    assert result["external_actions_permitted"] is False
    assert result["canonical_task_state_changed"] is False

    reconciliation = result["reconciliation"]
    assert reconciliation["required"] is True
    assert reconciliation["automatic_retry_permitted"] is False
    assert reconciliation["external_actions_permitted"] is False
    assert reconciliation["unresolved_agent_ids"] == ["agent-draft"]
    assert reconciliation["waves"][0]["wave_id"] == "wave-1"
    assert reconciliation["waves"][0]["recovery"] == "outcome_unknown"
    assert reconciliation["operator_action"]["bulk_path"].endswith(
        "/orchestration/worker-waves/reconcile-stale"
    )

    receipt = result["publish_handoff"]
    assert receipt["status"] == "blocked"
    assert receipt["reason"] == "mission_finalization_blocked_uncertain_worker_wave"
    assert receipt["blocked_reason"] == "uncertain_worker_wave_requires_reconciliation"
    assert receipt["mission_finalized"] is False
    assert receipt["publication_started"] is False
    assert receipt["external_actions_permitted"] is False


def test_uncertain_wave_reconciliation_is_idempotent_and_never_redispatches():
    client = _client()
    calls: list[str] = []
    assessment_count = 0

    def fake_authorized_post(path, body):
        nonlocal assessment_count
        calls.append(path)
        if path.endswith("/swarm/assess"):
            assessment_count += 1
            if assessment_count == 1:
                return {
                    "spawned_agents": ["agent-draft"],
                    "agents": {
                        "agent-draft": {"task_id": "task-a", "status": "spawned"}
                    },
                }
            # Durable state after the uncertain wave: the agent was claimed and
            # its adapter invocation outcome is unknown. It must never be
            # resubmitted to a new wave.
            return {
                "spawned_agents": [],
                "agents": {
                    "agent-draft": {"task_id": "task-a", "status": "outcome_unknown"}
                },
            }
        if path.endswith("/worker-wave"):
            return {
                "wave_id": "wave-1",
                "status": "outcome_unknown",
                "results": [{"agent_id": "agent-draft", "status": "outcome_unknown"}],
            }
        raise AssertionError(f"unexpected call {path}")

    client._authorized_post = fake_authorized_post

    first = _dispatch(client)
    second = _dispatch(client)

    assert calls.count("/director/missions/mission-a/orchestration/worker-wave") == 1
    assert not any(path.endswith("/advisory/finalize") for path in calls)
    assert not any(path.endswith("/publish/handoff") for path in calls)
    assert len(first["worker_waves"]) == 1
    for result in (first, second):
        assert result["status"] == "reconciliation_required"
        assert result["publish_handoff"]["status"] == "blocked"
        assert result["publish_handoff"]["external_actions_permitted"] is False
    assert second["worker_waves"] == []
    assert second["reconciliation"]["unresolved_agent_ids"] == ["agent-draft"]
    assert second["stop_reason"] == "uncertain_worker_wave_requires_reconciliation"


@pytest.mark.parametrize(
    "wave_status,agent_status",
    [
        ("needs_reconciliation", "timeout"),
        ("outcome_unknown", "outcome_unknown"),
        ("completed", "outcome_unknown"),
        ("unknown", "running"),
    ],
)
def test_every_uncertain_wave_state_blocks_publish(wave_status, agent_status):
    client = _client()
    calls: list[str] = []

    def fake_authorized_post(path, body):
        calls.append(path)
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-draft"],
                "agents": {"agent-draft": {"task_id": "task-a", "status": "spawned"}},
            }
        if path.endswith("/worker-wave"):
            return {
                "wave_id": "wave-1",
                "status": wave_status,
                "results": [{"agent_id": "agent-draft", "status": agent_status}],
            }
        raise AssertionError(f"unexpected call {path}")

    client._authorized_post = fake_authorized_post

    result = _dispatch(client)

    assert not any(path.endswith("/advisory/finalize") for path in calls)
    assert not any(path.endswith("/publish/handoff") for path in calls)
    assert result["status"] == "reconciliation_required"
    assert result["publish_handoff"]["status"] == "blocked"


# ── Publish handoff receipt contract ────────────────────────────────────────


def _happy_path_post(order: list[str]):
    assessment_count = 0

    def fake_authorized_post(path, body):
        nonlocal assessment_count
        order.append(path)
        if path.endswith("/swarm/assess"):
            assessment_count += 1
            if assessment_count == 1:
                return {
                    "spawned_agents": ["agent-draft"],
                    "agents": {
                        "agent-draft": {"task_id": "task-a", "status": "spawned"}
                    },
                }
            return {
                "spawned_agents": [],
                "agents": {
                    "agent-draft": {
                        "task_id": "task-a",
                        "status": "completed",
                        "contribution": {"status": "completed"},
                    }
                },
            }
        if path.endswith("/worker-wave"):
            return {
                "wave_id": "wave-1",
                "status": "completed",
                "results": [{"agent_id": "agent-draft", "status": "completed"}],
            }
        if path.endswith("/advisory/finalize"):
            return {
                "status": "partial",
                "phase": "review",
                "authority": "none",
                "external_actions_permitted": False,
                "publishing_authority_granted": False,
            }
        raise AssertionError(f"unexpected call {path}")

    return fake_authorized_post


def test_missing_handoff_receipt_is_explicit_and_cannot_publish():
    client = _client()
    order: list[str] = []
    client._authorized_post = _happy_path_post(order)
    client.handoff_publish = lambda *, mission_id, correlation_id: None

    result = _dispatch(client)

    assert any(path.endswith("/advisory/finalize") for path in order)
    receipt = result["publish_handoff"]
    assert receipt["status"] == "invalid"
    assert receipt["reason"] == "publish_handoff_receipt_missing"
    assert receipt["publication_started"] is False
    assert receipt["external_actions_permitted"] is False


def test_unrecognized_handoff_receipt_status_is_invalid():
    client = _client()
    order: list[str] = []
    client._authorized_post = _happy_path_post(order)
    client.handoff_publish = lambda *, mission_id, correlation_id: {
        "status": "probably_published",
        "external_actions_permitted": True,
    }

    result = _dispatch(client)

    receipt = result["publish_handoff"]
    assert receipt["status"] == "invalid"
    assert receipt["reason"] == "publish_handoff_receipt_unrecognized"
    assert receipt["external_actions_permitted"] is False


def test_queued_handoff_receipt_never_grants_external_action_authority():
    client = _client()
    order: list[str] = []
    client._authorized_post = _happy_path_post(order)
    client.handoff_publish = lambda *, mission_id, correlation_id: {
        "status": "queued_for_publication",
        "outbox_id": "obx-1",
        "provider_publication_confirmed": False,
        "external_actions_permitted": True,
    }

    result = _dispatch(client)

    receipt = result["publish_handoff"]
    assert receipt["status"] == "queued_for_publication"
    assert receipt["outbox_id"] == "obx-1"
    assert receipt["publication_started"] is True
    assert receipt["mission_finalized"] is True
    assert receipt["external_actions_permitted"] is False


@pytest.mark.parametrize(
    "outbox_status,queued,started,uncertain",
    [
        ("queued_for_publication", True, True, False),
        ("pending", True, True, False),
        ("processing", True, True, False),
        ("published", True, True, False),
        ("uncertain", False, True, True),
        ("failed", False, False, False),
        ("dead", False, False, False),
    ],
)
def test_handoff_outbox_replay_status_is_preserved(
    outbox_status, queued, started, uncertain
):
    client = _client()
    order: list[str] = []
    client._authorized_post = _happy_path_post(order)
    client.handoff_publish = lambda *, mission_id, correlation_id: {
        "status": outbox_status,
        "outbox_id": "obx-1",
        "idempotent_replay": True,
        "provider_publication_confirmed": False,
    }

    result = _dispatch(client)

    receipt = result["publish_handoff"]
    assert receipt["status"] == outbox_status
    assert receipt["outbox_id"] == "obx-1"
    assert receipt["publication_queued"] is queued
    assert receipt["publication_started"] is started
    assert receipt["provider_outcome_uncertain"] is uncertain
    assert receipt["external_actions_permitted"] is False
    if uncertain:
        assert receipt["reason"] == "publish_outbox_outcome_uncertain"
    if outbox_status in {"failed", "dead"}:
        assert receipt["reason"] == "publish_outbox_failed"


def test_publish_handoff_not_requested_is_explicit():
    client = _client()
    order: list[str] = []
    client._authorized_post = _happy_path_post(order)
    client.handoff_publish = lambda **_kwargs: pytest.fail("handoff must not run")

    result = _dispatch(client, publish_handoff=False)

    assert not any(path.endswith("/publish/handoff") for path in order)
    receipt = result["publish_handoff"]
    assert receipt["status"] == "not_requested"
    assert receipt["reason"] == "publish_handoff_not_requested"
    assert receipt["external_actions_permitted"] is False


@pytest.mark.parametrize(
    "finalization_receipt",
    [
        {"status": "failed", "external_actions_permitted": False},
        {"status": "partial", "external_actions_permitted": True},
        {"status": "partial", "publishing_authority_granted": True},
    ],
)
def test_unconfirmed_finalization_receipt_blocks_publish_handoff(finalization_receipt):
    client = _client()
    order: list[str] = []

    def fake_authorized_post(path, body):
        if path.endswith("/advisory/finalize"):
            return finalization_receipt
        return _happy_path_post(order)(path, body)

    client._authorized_post = fake_authorized_post
    client.handoff_publish = lambda **_kwargs: pytest.fail("handoff must not run")

    result = _dispatch(client)

    receipt = result["publish_handoff"]
    assert receipt["status"] == "blocked"
    assert receipt["reason"] == "mission_finalization_receipt_invalid"
    assert receipt["mission_finalized"] is True
    assert receipt["external_actions_permitted"] is False


def test_blocked_no_active_specialist_never_publishes():
    client = _client()
    calls: list[str] = []

    def fake_authorized_post(path, body):
        calls.append(path)
        if path.endswith("/swarm/assess"):
            return {"spawned_agents": [], "agents": {}}
        raise AssertionError(f"unexpected call {path}")

    client._authorized_post = fake_authorized_post
    client.handoff_publish = lambda **_kwargs: pytest.fail("handoff must not run")

    result = _dispatch(client)

    assert result["status"] == "blocked_no_active_specialist"
    assert result["publish_handoff"]["status"] == "blocked"
    assert result["publish_handoff"]["reason"] == "mission_finalization_not_confirmed"
    assert result["publish_handoff"]["external_actions_permitted"] is False


# ── Scheduled processor observability ──────────────────────────────────────


def _kb_content_proposal() -> dict:
    return {
        "proposal_id": "proposal-a",
        "request_id": "request-a",
        "correlation_id": "correlation-a",
        "trigger_source": "scheduled",
        "brand_id": "brand-a",
        "tasks": [
            {"task_id": "proposal-kb", "engine_id": "knowledge_base",
             "capability": "knowledge.retrieve_brand_material", "depends_on": []},
            {"task_id": "proposal-draft", "engine_id": "content_drafting",
             "capability": "content.draft_text", "depends_on": ["proposal-kb"]},
        ],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [
                {"agent_id": "agent-kb", "task_id": "proposal-kb",
                 "engine_id": "knowledge_base",
                 "capability": "knowledge.retrieve_brand_material",
                 "role": "Knowledge retriever", "priority": 10, "estimated_tokens": 500},
                {"agent_id": "agent-draft", "task_id": "proposal-draft",
                 "engine_id": "content_drafting", "capability": "content.draft_text",
                 "role": "Drafter", "priority": 8, "estimated_tokens": 500},
            ],
        },
    }


class _BrandQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=[
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ])


class _BrandSupabase:
    def table(self, name):
        assert name == "brands"
        return _BrandQuery([
            {"id": "brand-a", "workspace_id": "workspace-a", "status": "active"},
        ])


def _processor_with_dispatch(monkeypatch, dispatch_result):
    from services import director_workload_identity_client as client_module

    class FakeManager:
        def __init__(self):
            self.client = self
            self.calls = []

        def ensure_session(self):
            return True

        def dispatch_mission(self, **kwargs):
            self.calls.append(kwargs)
            return dispatch_result

    manager = FakeManager()
    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda **_kwargs: manager,
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False,
    )
    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(), supabase_client=_BrandSupabase()
    )
    return processor, manager


@pytest.mark.asyncio
async def test_processor_acknowledges_uncertain_wave_without_publishing(
    monkeypatch, caplog
):
    caplog.set_level(
        logging.INFO, logger="kanyoza.director.scheduled_mission_processor"
    )
    processor, manager = _processor_with_dispatch(
        monkeypatch,
        {
            "status": "reconciliation_required",
            "stop_reason": "uncertain_worker_wave_requires_reconciliation",
            "blocked_reason": "uncertain_worker_wave_requires_reconciliation",
            "blocked_task_ids": ["task-draft"],
            "follow_up_rounds": 0,
            "worker_waves": [
                {
                    "wave_id": "wave-1",
                    "status": "needs_reconciliation",
                    "results": [{"agent_id": "agent-draft", "status": "timeout"}],
                }
            ],
            "reconciliation": {
                "required": True,
                "blocked_reason": "uncertain_worker_wave_requires_reconciliation",
                "unresolved_agent_ids": ["agent-draft"],
                "waves": [{"wave_id": "wave-1", "status": "needs_reconciliation"}],
                "operator_action": {
                    "bulk_path": (
                        "/missions/mission-a/orchestration/worker-waves/reconcile-stale"
                    )
                },
                "automatic_retry_permitted": False,
                "external_actions_permitted": False,
            },
            "publish_handoff": {
                "status": "blocked",
                "reason": "mission_finalization_blocked_uncertain_worker_wave",
                "mission_finalized": False,
                "publication_started": False,
                "external_actions_permitted": False,
            },
            "external_actions_permitted": False,
            "canonical_task_state_changed": False,
        },
    )

    acknowledged = await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        proposal=_kb_content_proposal(),
    )

    assert acknowledged is True
    assert manager.calls[0]["publish_handoff"] is True
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "blocked on worker-wave reconciliation" in message
        and "blocked_reason=uncertain_worker_wave_requires_reconciliation" in message
        and "automatic_retry_permitted=False" in message
        for message in messages
    )
    assert any(
        "status=blocked" in message
        and "reason=mission_finalization_blocked_uncertain_worker_wave" in message
        and "external_actions_permitted=False" in message
        for message in messages
    )
    assert not any("queued_for_publication" in message for message in messages)


@pytest.mark.asyncio
async def test_proposal_only_manual_trigger_does_not_request_publish_handoff(
    monkeypatch,
):
    dispatch_result = {
        "status": "dispatched",
        "stop_reason": "follow_up_limit_reached",
        "follow_up_rounds": 0,
        "worker_waves": [{"wave_id": "wave-1", "status": "completed", "results": []}],
        "publish_handoff": {
            "status": "not_requested",
            "reason": "publish_handoff_not_requested",
            "mission_finalized": True,
            "publication_queued": False,
            "publication_started": False,
            "external_actions_permitted": False,
        },
        "external_actions_permitted": False,
        "canonical_task_state_changed": False,
    }
    processor, manager = _processor_with_dispatch(monkeypatch, dispatch_result)
    proposal = _kb_content_proposal()
    proposal["trigger_source"] = "manual"

    acknowledged = await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        proposal=proposal,
    )

    assert acknowledged is True
    assert "publish_handoff" not in manager.calls[0]


@pytest.mark.asyncio
async def test_explicit_manual_publication_intent_can_request_governed_handoff(
    monkeypatch,
):
    dispatch_result = {
        "status": "dispatched",
        "stop_reason": "follow_up_limit_reached",
        "follow_up_rounds": 0,
        "worker_waves": [{"wave_id": "wave-1", "status": "completed", "results": []}],
        "publish_handoff": {
            "status": "not_requested",
            "reason": "publish_handoff_not_requested",
            "mission_finalized": True,
            "publication_queued": False,
            "publication_started": False,
            "external_actions_permitted": False,
        },
        "external_actions_permitted": False,
        "canonical_task_state_changed": False,
    }
    processor, manager = _processor_with_dispatch(monkeypatch, dispatch_result)
    proposal = _kb_content_proposal()
    proposal["trigger_source"] = "manual"
    proposal["publication_intent"] = True

    acknowledged = await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        proposal=proposal,
    )

    assert acknowledged is True
    assert manager.calls[0]["publish_handoff"] is True


@pytest.mark.asyncio
async def test_processor_treats_missing_publish_handoff_receipt_as_invalid(
    monkeypatch, caplog
):
    caplog.set_level(logging.ERROR, logger="kanyoza.director.scheduled_mission_processor")
    processor, _ = _processor_with_dispatch(
        monkeypatch,
        {
            "status": "dispatched",
            "stop_reason": "follow_up_limit_reached",
            "follow_up_rounds": 0,
            "worker_waves": [{"wave_id": "wave-1", "status": "completed", "results": []}],
            "publish_handoff": None,
            "external_actions_permitted": False,
            "canonical_task_state_changed": False,
        },
    )

    acknowledged = await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        proposal=_kb_content_proposal(),
    )

    assert acknowledged is True
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "status=invalid" in message
        and "reason=publish_handoff_receipt_missing" in message
        and "publish_permitted=false" in message
        for message in messages
    )


# ── WP-04 verification trust boundary stays blocked ─────────────────────────


def _evidence(registry, *, ref="evidence:1", workspace_id="workspace-a", **overrides):
    values = {
        "evidence_id": ref,
        "workspace_id": workspace_id,
        "mission_id": "mission-a",
        "task_id": "task-a",
        "source": "persisted_worker_contribution",
        "source_type": "producer_self_report",
        "content": {"summary": "worker output"},
        "trust_class": "verified_primary",
    }
    values.update(overrides)
    record = build_evidence_record(**values)
    registry.add_evidence(record)
    return record


def test_absent_trusted_public_keys_fail_closed():
    authority = VerificationAuthority()
    assert authority.has_trusted_verifiers is False
    assert authority.trust_boundary == "unconfigured_local_only"

    refs = ("evidence:1",)
    record = build_verification_record(
        verification_id="verification:1",
        workspace_id="workspace-a",
        mission_id="mission-a",
        task_id="task-a",
        verifier_id="independent-reviewer",
        producer_id="agent-draft",
        method="independent_review",
        independent=True,
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        result="PASS",
        reason="reviewed",
    )
    assert authority.is_issued(record) is False
    assert authority.completion_allowed(record) is False
    with pytest.raises(Exception, match="verification_authority_unconfigured"):
        authority.issue(record)


def test_producer_evidence_without_independent_pass_is_rejected():
    registry = EvidenceRegistry(verification_authority=VerificationAuthority())
    _evidence(registry)

    with pytest.raises(
        EvidenceContractError, match="evidence_ref_not_independently_verified"
    ):
        registry.validate_refs(
            ("evidence:1",),
            workspace_id="workspace-a",
            mission_id="mission-a",
            task_id="task-a",
        )


def test_evidence_from_another_workspace_is_rejected():
    registry = EvidenceRegistry(verification_authority=VerificationAuthority())
    _evidence(registry, workspace_id="workspace-b")

    with pytest.raises(EvidenceContractError, match="evidence_ref_workspace_mismatch"):
        registry.validate_refs(
            ("evidence:1",),
            workspace_id="workspace-a",
            mission_id="mission-a",
            task_id="task-a",
        )


def test_untrusted_evidence_class_is_rejected():
    registry = EvidenceRegistry(verification_authority=VerificationAuthority())
    _evidence(registry, trust_class="unverified")

    with pytest.raises(
        EvidenceContractError, match="evidence_ref_trust_class_insufficient"
    ):
        registry.validate_refs(
            ("evidence:1",),
            workspace_id="workspace-a",
            mission_id="mission-a",
            task_id="task-a",
        )


def test_producer_self_attestation_is_rejected():
    with pytest.raises(
        VerificationContractError, match="independent_verifier_matches_producer"
    ):
        build_verification_record(
            verification_id="verification:1",
            workspace_id="workspace-a",
            mission_id="mission-a",
            task_id="task-a",
            verifier_id="agent-draft",
            producer_id="agent-draft",
            method="self_review",
            independent=True,
            evidence_refs=("evidence:1",),
            checked_evidence_hashes=("sha256:" + "0" * 64,),
            result="PASS",
            reason="self attested",
        )


def test_runtime_reports_evidence_source_unavailable_without_registry():
    store = MemoryMissionStore()
    adapters = AdapterRegistry()
    adapters.register(FakeNativeAdapter("content_intelligence", "advisory"))
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=adapters,
        task_state_callback=lambda *args: None,
        verification_authority=VerificationAuthority(),
        evidence_registry=None,
    )

    with pytest.raises(
        MissionTransitionRejected, match="verification_evidence_source_unavailable"
    ):
        runtime._validate_evidence_refs(
            ("evidence:1",),
            workspace_id=store.workspace_id,
            mission_id=store.mission_id,
            task_id=store.task_id,
        )


@pytest.mark.asyncio
async def test_uncertain_agent_blocks_advisory_finalization():
    store = MemoryMissionStore()
    adapters = AdapterRegistry()
    adapters.register(FakeNativeAdapter("content_intelligence", "advisory"))
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=adapters,
        task_state_callback=lambda *args: None,
        verification_authority=VerificationAuthority(),
        evidence_registry=None,
    )
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="agent-draft",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="researcher",
        idempotency_key="spawn-1",
        correlation_id="corr-1",
    )
    await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-draft",
        status="outcome_unknown",
        idempotency_key="agent-outcome-unknown",
        correlation_id="corr-1",
        reason="adapter timeout",
        director_id="director",
    )

    with pytest.raises(
        MissionTransitionRejected, match="advisory_mission_has_active_agents"
    ):
        await runtime.finalize_advisory_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="finalize-1",
            correlation_id="corr-1",
        )
