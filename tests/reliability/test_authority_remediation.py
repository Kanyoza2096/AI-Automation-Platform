"""Authority-path regression tests for architect remediation.

Local deterministic only: no providers, workers, live database or autonomy.
"""
from __future__ import annotations

import pytest

from core.decision_gate import (
    DecisionGate,
    DecisionGateError,
    DecisionSource,
    PlatformSystemIssuer,
)
from core.request_context import RequestContext


def _human(*, platform=False, role="operator", workspace_id="ws-a"):
    return RequestContext(
        principal_id="human-1",
        workspace_id=workspace_id,
        role=role,
        principal_type="human",
        auth_method="supabase_jwt",
        platform_role="super_admin" if platform else "",
        platform_permissions=("platform:authorize",) if platform else (),
        metadata=(
            {"authority_source": "verified_kcpg_hmac", "platform_role_source": "verified_kcpg_hmac"}
            if platform else {}
        ),
    )


def test_governance_cannot_issue_an_approved_decision():
    gate = DecisionGate()
    with pytest.raises(DecisionGateError, match="advisory and cannot issue"):
        gate.issue(
            source=DecisionSource.GOVERNANCE,
            workspace_id="ws-a",
            action_name="publish",
            approved=True,
        )


def test_platform_scope_requires_authenticated_platform_principal():
    gate = DecisionGate()
    with pytest.raises(DecisionGateError, match="Platform-scope decision requires"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="platform",
            action_name="publish",
            approved=True,
        )
    with pytest.raises(DecisionGateError, match="Platform-scope decision requires"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="platform",
            action_name="publish",
            approved=True,
            platform_principal=RequestContext(
                principal_id="machine-1",
                workspace_id="platform",
                role="admin",
                principal_type="machine",
                auth_method="service_key",
            ),
        )
    issued = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        platform_principal=_human(platform=True),
        target_workspace_ids=["ws-any"],
    )
    assert issued.metadata["platform_authorized"] is True
    assert issued.metadata["platform_authorization"] == "authenticated_platform_principal"
    # Platform scope may be consumed by a tenant action only with issuance proof.
    assert gate.require_for_action(
        issued.decision_id, action_name="publish", workspace_id="ws-any"
    ).decision_id == issued.decision_id
    with pytest.raises(DecisionGateError, match="does not authorize this workspace"):
        gate.require_for_action(
            issued.decision_id, action_name="publish", workspace_id="ws-other"
        )


def test_platform_scope_decision_without_issuance_evidence_is_rejected():
    gate = DecisionGate()
    issued = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        trusted_system_issuer=PlatformSystemIssuer(
            "publish_authorization.issue_internal_publish_decision"
        ),
        target_workspace_ids=["ws-any"],
    )
    issued.metadata["platform_authorized"] = False
    with pytest.raises(DecisionGateError, match="lacks authenticated issuance evidence"):
        gate.require_for_action(
            issued.decision_id, action_name="publish", workspace_id="ws-any"
        )


def test_platform_issuer_cannot_be_attached_to_workspace_scope():
    gate = DecisionGate()
    with pytest.raises(DecisionGateError, match="cannot be attached"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-a",
            action_name="publish",
            approved=True,
            trusted_system_issuer=PlatformSystemIssuer(
                "publish_authorization.issue_internal_publish_decision"
            ),
        )


@pytest.mark.asyncio
async def test_synapse_low_risk_path_cannot_mint_director_approval():
    from core.synapses import SynapseMatrix
    from core.decision_gate import decision_gate as global_gate

    class Bus:
        def __init__(self):
            self.events = []

        async def publish(self, event_name, payload, **kwargs):
            self.events.append((event_name, payload, kwargs))

    bus = Bus()
    matrix = SynapseMatrix(event_bus=bus)
    await matrix._on_action_proposed({
        "workspace_id": "ws-synapse",
        "action_name": "wp_synapse_test_action",
        "risk_level": "low",
        "correlation_id": "corr-synapse",
    })
    name, payload, kwargs = bus.events[-1]
    assert name == "governance.decided"
    assert payload["approved"] is False
    assert payload["advisory_only"] is True
    assert payload["source"] == "advisory"
    with pytest.raises(DecisionGateError):
        global_gate.require_for_action(
            payload["decision_id"],
            action_name="wp_synapse_test_action",
            workspace_id="ws-synapse",
        )


@pytest.mark.asyncio
async def test_synapse_governance_path_is_advisory_only():
    from core.synapses import SynapseMatrix

    matrix = SynapseMatrix()
    result = await matrix._deliberate_governance(
        {"proposal_id": "prop-synapse"},
        "ws-synapse",
        "corr-synapse",
        "wp_synapse_test_action",
        "high",
    )
    assert result["approved"] is False
    assert result["advisory_only"] is True


@pytest.mark.asyncio
async def test_canonical_publish_governance_never_mints_execution_authorization():
    from domain.publishing.canonical_pipeline import _director_deliberate

    result = await _director_deliberate(
        "ws-publish",
        {"caption": "test", "platform": "facebook", "topic": "test"},
        require=True,
        risk_level=None,
    )
    assert result.get("decision_id") is None
    if result.get("status") == "ok":
        assert result["advisory_only"] is True
        assert result["governance_verdict"] in {"approved", "not_approved"}


def test_legacy_event_consumer_never_runs_direct_recovery(monkeypatch):
    import services.recovery_guardian as recovery_module
    from core.event_consumer import EventConsumer

    class Bomb:
        def __init__(self, *args, **kwargs):
            raise AssertionError("legacy consumer must not construct a recovery executor")

    monkeypatch.setattr(recovery_module, "GuardianRecovery", Bomb)
    monkeypatch.setattr(recovery_module, "build_internal_recovery_executor", Bomb)
    consumer = EventConsumer()
    accepted = consumer._handle_heal_command({
        "action": "restart",
        "engine": "scheduler",
        "workspace_id": "ws-a",
    })
    assert accepted is True


@pytest.mark.asyncio
async def test_canonical_heal_consumer_is_advisory_when_governed_contract_absent():
    from services.workforce.consumers.heal_command_consumer import HealCommandConsumer

    class Bus:
        async def subscribe(self, *args, **kwargs):
            return None

    consumer = HealCommandConsumer(bus=Bus())

    async def forbidden_dispatch(*args, **kwargs):
        raise AssertionError("self-heal must not attempt a nonexistent governed dispatch")

    consumer._dispatch = forbidden_dispatch
    event = {
        "engine": "scheduler",
        "reason": "degraded",
        "workspace_id": "ws-a",
        "correlation_id": "corr-heal",
    }
    await consumer._on_heal_command(event)
    await consumer._on_heal_command(event)

    status = consumer.get_status()
    assert status["events_handled"] == 0
    assert status["events_failed"] == 1
    assert status["self_heal_available"] is False
    assert status["self_heal_unavailable_reason"] == "governed_self_heal_contract_not_registered"


@pytest.mark.asyncio
async def test_canonical_heal_consumer_missing_workspace_never_dispatches():
    from services.workforce.consumers.heal_command_consumer import HealCommandConsumer

    class Bus:
        async def subscribe(self, *args, **kwargs):
            return None

    consumer = HealCommandConsumer(bus=Bus())
    dispatched = []

    async def dispatch(*args, **kwargs):
        dispatched.append((args, kwargs))
        return {"ok": True, "transaction_id": "tx-1"}

    consumer._dispatch = dispatch
    await consumer._on_heal_command({"engine": "scheduler", "reason": "degraded"})
    assert dispatched == []
    assert consumer.get_status()["events_ignored"] == 1


@pytest.mark.asyncio
async def test_lifecycle_wired_synapse_is_advisory_only(monkeypatch):
    import core.synapses as synapses

    class Bus:
        def __init__(self):
            self.handlers = {}
            self.published = []

        async def subscribe(self, name, handler):
            self.handlers[name] = handler

        async def publish(self, name, payload, **kwargs):
            self.published.append((name, payload, kwargs))

    class Container:
        def try_resolve(self, _type):
            return None

    bus = Bus()
    matrix = await synapses.wire_synapses(Container(), bus)
    assert bus.handlers["action.proposed"] == matrix._on_action_proposed

    await bus.handlers["action.proposed"]({
        "action_name": "publish",
        "risk_level": "low",
        "workspace_id": "ws-a",
        "correlation_id": "corr-1",
    })
    decided = [item for item in bus.published if item[0] == "governance.decided"]
    assert decided
    payload = decided[0][1]
    assert payload["approved"] is False
    assert payload["advisory_only"] is True
    assert payload["authority_owner"] == "director"


def test_direct_species_override_issuance_is_rejected():
    gate = DecisionGate()
    with pytest.raises(DecisionGateError, match="authenticated override token"):
        gate.issue(
            source=DecisionSource.SPECIES_OVERRIDE,
            workspace_id="ws-a",
            action_name="publish",
            approved=True,
        )
    with pytest.raises(DecisionGateError, match="authenticated override token"):
        gate.issue(
            source=DecisionSource.SPECIES_OVERRIDE,
            workspace_id="ws-a",
            action_name="publish",
            approved=False,
        )


def test_forged_species_override_prefix_is_rejected(monkeypatch):
    gate = DecisionGate()
    monkeypatch.delenv("SPECIES_OVERRIDE_SECRET", raising=False)
    assert gate.get("species_override:any:reason") is None
    monkeypatch.setenv("SPECIES_OVERRIDE_SECRET", "real-secret")
    assert gate.get("species_override:wrong:reason") is None
    assert gate.get("species_override:real-secret:reason") is not None


def test_valid_species_override_token_is_the_only_override_path(monkeypatch):
    gate = DecisionGate()
    monkeypatch.setenv("SPECIES_OVERRIDE_SECRET", "real-secret")
    decision = gate.get("species_override:real-secret:approved")
    assert decision is not None
    assert decision.source is DecisionSource.SPECIES_OVERRIDE
    assert decision.metadata["override_authenticated"] is True
    assert gate.require_for_action(
        "species_override:real-secret:approved",
        action_name="publish",
        workspace_id="ws-a",
    ).decision_id == decision.decision_id


@pytest.mark.parametrize(
    "source",
    [
        DecisionSource.LEGACY,
        DecisionSource.GOVERNANCE,
        DecisionSource.REFLEX_ALLOW,
        DecisionSource.ADVISORY,
    ],
)
def test_non_authoritative_approved_source_cannot_execute(source):
    from core.decision_gate import Decision

    gate = DecisionGate()
    decision = Decision(
        decision_id=f"dec-{source.value}",
        source=source,
        workspace_id="ws-a",
        action_name="publish",
        approved=True,
        correlation_id="corr-1",
    )
    gate._decisions[decision.decision_id] = decision
    with pytest.raises(DecisionGateError, match="cannot authorize execution"):
        gate.require_for_action(
            decision.decision_id, action_name="publish", workspace_id="ws-a"
        )


def test_legacy_publish_compatibility_is_disabled_by_default(monkeypatch):
    gate = DecisionGate()
    monkeypatch.delenv("KDO_ENABLE_LEGACY_PUBLISH_DECISIONS", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(DecisionGateError, match="Legacy publish compatibility is disabled"):
        gate.require_for_publish(None, workspace_id="ws-a", strict=False)
    with pytest.raises(DecisionGateError, match="Legacy publish compatibility is disabled"):
        gate.require_for_publish("missing", workspace_id="ws-a", strict=False)


def test_production_issue_fails_closed_without_durable_store(monkeypatch):
    gate = DecisionGate()
    gate._get_db = lambda: None
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with pytest.raises(RuntimeError, match="Durable decision store unavailable"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-a",
            action_name="publish",
            approved=True,
        )
    assert gate._decisions == {}


@pytest.mark.parametrize("method", ["require_for_action", "require_for_publish"])
def test_persisted_dec_row_with_species_source_is_not_override_proof(method):
    from core.decision_gate import Decision

    gate = DecisionGate()
    decision = Decision(
        decision_id="dec_persisted_species",
        source=DecisionSource.SPECIES_OVERRIDE,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        correlation_id="corr-species",
        metadata={"override_authenticated": True},
    )
    gate._decisions[decision.decision_id] = decision
    with pytest.raises(DecisionGateError, match="authenticated token"):
        if method == "require_for_action":
            gate.require_for_action(
                decision.decision_id, action_name="publish", workspace_id="ws-a"
            )
        else:
            gate.require_for_publish(decision.decision_id, workspace_id="ws-a")


def test_parameter_bound_decision_rejects_tampered_payload():
    gate = DecisionGate()
    digest = DecisionGate.canonical_parameter_digest({"to": "a@example.com", "body": "hello"})
    decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-a",
        action_name="send_email",
        approved=True,
        parameter_digest=digest,
    )
    assert gate.require_for_action(
        decision.decision_id,
        action_name="send_email",
        workspace_id="ws-a",
        parameters={"to": "a@example.com", "body": "hello", "decision_id": decision.decision_id},
    )
    with pytest.raises(DecisionGateError, match="parameter binding"):
        gate.require_for_action(
            decision.decision_id,
            action_name="send_email",
            workspace_id="ws-a",
            parameters={"to": "attacker@example.com", "body": "hello"},
        )


@pytest.mark.asyncio
async def test_public_outcome_route_cannot_self_certify(monkeypatch):
    from types import SimpleNamespace

    from api.timeline_routes import OutcomeBody, post_outcome
    import core.outcome_feedback as feedback

    captured = {}

    async def fake_record(**kwargs):
        captured.update(kwargs)
        return {"ok": False, "verified": False}

    monkeypatch.setattr(feedback, "record_action_outcome", fake_record)
    request = SimpleNamespace(
        state=SimpleNamespace(auth_identity=SimpleNamespace(user_id="u1", workspace_id="ws-a"))
    )
    body = OutcomeBody(
        outcome="success",
        workspace_id="ws-a",
        evidence_refs=["fake:evidence"],
        intent_id="fake-intent",
        execution_id="fake-execution",
        mission_id="fake-mission",
    )
    await post_outcome(body, request)

    assert captured["verified"] is False
    assert captured["evidence_refs"] == ()
    assert captured["provenance"] is None
    assert captured["metadata"]["verification"] == "not_performed_client_report"


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        return type("R", (), {"data": self._rows})()


class _Db:
    def __init__(self, rows):
        self._rows = rows

    def table(self, name):
        return _Query(self._rows.get(name, []))


def _ledger_evidence(**overrides):
    evidence = {
        "intent_id": "intent-1",
        "decision_id": "dec-1",
        "correlation_id": "corr-1",
        "action_type": "send_email",
        "execution_id": "exec-1",
        "idempotency_key": "idem-1",
        "provider_object_id": "provider-obj-1",
        "status": "succeeded",
        "receipt_verified": True,
    }
    evidence.update(overrides)
    return evidence


def _outbox_row():
    return [{
        "intent_id": "intent-1",
        "workspace_id": "ws-a",
        "decision_id": "dec-1",
        "correlation_id": "corr-1",
        "action_type": "send_email",
        "status": "succeeded",
        "execution_id": "exec-1",
        "idempotency_key": "idem-1",
    }]


def _ledger_row():
    return {
        "workspace_id": "ws-a",
        "execution_id": "exec-1",
        "action": "action.send_email",
        "idempotency_key": "idem-1",
        "status": "succeeded",
        "provider_object_id": "provider-obj-1",
        "evidence": _ledger_evidence(),
    }


@pytest.mark.asyncio
async def test_server_verifier_rejects_missing_receipt_and_accepts_durable_receipt(monkeypatch):
    import services.outcome_verification as verification

    calls = []

    async def fake_record(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "verified": True}

    monkeypatch.setattr(verification, "record_action_outcome", fake_record)
    with pytest.raises(verification.OutcomeVerificationError, match="ledger_receipt"):
        await verification.verify_and_record_outcome(
            db=_Db({"action_outbox": _outbox_row()}),
            workspace_id="ws-a",
            intent_id="intent-1",
            outcome="success",
        )
    assert calls == []

    db = _Db({
        "action_outbox": _outbox_row(),
        "external_execution_ledger": [_ledger_row()],
    })
    result = await verification.verify_and_record_outcome(
        db=db,
        workspace_id="ws-a",
        intent_id="intent-1",
        outcome="success",
        decision_id="dec-1",
    )
    assert result["verified"] is True
    assert calls[0]["evidence_refs"] == (
        "action_outbox:intent-1",
        "execution_ledger:exec-1",
    )
    assert result["trusted_record"].provider_object_id == "provider-obj-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation,reason",
    [
        ({"workspace_id": "ws-b"}, "ledger_workspace_mismatch"),
        ({"action": "other_action"}, "ledger_action_mismatch"),
        ({"provider_object_id": ""}, "provider_object_id_missing"),
        ({"idempotency_key": ""}, "ledger_idempotency_missing"),
        ({"idempotency_key": "idem-other"}, "ledger_idempotency_mismatch"),
        ({"evidence": _ledger_evidence(intent_id="intent-other")},
         "ledger_intent_lineage_mismatch"),
        ({"evidence": _ledger_evidence(decision_id="dec-other")},
         "ledger_decision_lineage_mismatch"),
        ({"evidence": _ledger_evidence(correlation_id="corr-other")},
         "ledger_correlation_lineage_mismatch"),
        ({"evidence": _ledger_evidence(status="failed")},
         "provider_receipt_not_successful"),
        ({"evidence": _ledger_evidence(receipt_verified=False)},
         "provider_receipt_not_verified"),
        ({"evidence": _ledger_evidence(action_type="other_action")},
         "ledger_action_type_lineage_mismatch"),
        ({"evidence": _ledger_evidence(execution_id="exec-other")},
         "ledger_execution_id_lineage_mismatch"),
        ({"evidence": _ledger_evidence(idempotency_key="idem-other")},
         "ledger_idempotency_lineage_mismatch"),
        ({"evidence": _ledger_evidence(provider_object_id="provider-obj-other")},
         "provider_object_id_mismatch"),
    ],
)
async def test_server_verifier_rejects_incomplete_ledger_lineage(monkeypatch, mutation, reason):
    import services.outcome_verification as verification

    calls = []

    async def fake_record(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "verified": True}

    monkeypatch.setattr(verification, "record_action_outcome", fake_record)
    ledger = _ledger_row()
    ledger.update(mutation)
    with pytest.raises(verification.OutcomeVerificationError, match=reason):
        await verification.verify_and_record_outcome(
            db=_Db({"action_outbox": _outbox_row(), "external_execution_ledger": [ledger]}),
            workspace_id="ws-a",
            intent_id="intent-1",
            outcome="success",
        )
    assert calls == []


@pytest.mark.asyncio
async def test_server_verifier_fails_closed_without_full_receipt_evidence(monkeypatch):
    """Legacy or partial evidence is explicitly unverified, never guessed."""
    import services.outcome_verification as verification

    calls = []

    async def fake_record(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "verified": True}

    monkeypatch.setattr(verification, "record_action_outcome", fake_record)
    ledger = _ledger_row()
    ledger["evidence"] = {
        "intent_id": "intent-1",
        "decision_id": "dec-1",
        "correlation_id": "corr-1",
        "source": "kdo_engineering_vertical",
    }
    with pytest.raises(
        verification.OutcomeVerificationError, match="provider_receipt_not_successful"
    ):
        await verification.verify_and_record_outcome(
            db=_Db({"action_outbox": _outbox_row(), "external_execution_ledger": [ledger]}),
            workspace_id="ws-a",
            intent_id="intent-1",
            outcome="success",
        )
    assert calls == []


def test_platform_publish_scope_matrix():
    from core.decision_gate import Decision, PlatformSystemIssuer

    gate = DecisionGate()
    issued = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        trusted_system_issuer=PlatformSystemIssuer("publish_authorization.issue_internal_publish_decision"),
        target_workspace_ids=("ws-a",),
    )
    assert gate.require_for_publish(issued.decision_id, workspace_id="ws-a").decision_id == issued.decision_id
    with pytest.raises(DecisionGateError, match="does not bind|does not authorize"):
        gate.require_for_publish(issued.decision_id, workspace_id="ws-b")

    unbound = Decision(
        decision_id="dec_unbound_platform",
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        correlation_id="corr-unbound",
        metadata={},
    )
    gate._decisions[unbound.decision_id] = unbound
    with pytest.raises(DecisionGateError, match="explicit platform authorization"):
        gate.require_for_publish(unbound.decision_id, workspace_id="ws-a")

    global_decision = gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="platform",
        action_name="publish",
        approved=True,
        trusted_system_issuer=PlatformSystemIssuer("publish_authorization.issue_internal_publish_decision"),
        platform_global_action=True,
    )
    published = gate.require_for_publish(
        global_decision.decision_id, workspace_id="ws-b"
    )
    assert published.decision_id == global_decision.decision_id


def test_platform_principal_requires_verified_kcpg_metadata():
    from types import SimpleNamespace

    from core.decision_gate import _authorized_platform_principal

    def principal(meta):
        return SimpleNamespace(
            principal_type="human",
            auth_method="supabase_jwt",
            species_privileges=False,
            platform_role="super_admin",
            metadata=meta,
            has_permission=lambda permission: permission == "platform:authorize",
        )

    assert not _authorized_platform_principal(principal({}))
    assert not _authorized_platform_principal(principal({"authority_source": "verified_kcpg_hmac"}))
    assert _authorized_platform_principal(
        principal({
            "authority_source": "verified_kcpg_hmac",
            "platform_role_source": "verified_kcpg_hmac",
        })
    )


@pytest.mark.parametrize("source", [DecisionSource.GOVERNANCE, DecisionSource.REFLEX_ALLOW, DecisionSource.LEGACY])
def test_persisted_non_authoritative_source_cannot_publish(source):
    from core.decision_gate import Decision

    gate = DecisionGate()
    decision = Decision(
        decision_id=f"dec_{source.value}",
        source=source,
        workspace_id="ws-a",
        action_name="publish",
        approved=True,
        correlation_id="corr",
    )
    gate._decisions[decision.decision_id] = decision
    with pytest.raises(DecisionGateError, match="cannot authorize publish"):
        gate.require_for_publish(decision.decision_id, workspace_id="ws-a")


def test_high_risk_action_kernel_rejects_unbound_decision_and_accepts_bound_payload():
    from core.decision_gate import Decision
    from services.action_kernel import ActionContract, ActionKernel

    decision = Decision(
        decision_id="dec_bound",
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id="ws-a",
        action_name="send_email",
        approved=True,
        correlation_id="corr",
    )
    gate = DecisionGate()
    gate.require_for_action = lambda *a, **k: decision
    kernel = ActionKernel(None, allow_in_memory=True, decision_gate=gate)
    contract = ActionContract(action_type="send_email", risk_level="high")

    with pytest.raises(DecisionGateError, match="parameter-bound"):
        kernel._require_durable_decision(
            decision_id="dec_bound", contract=contract, action_type="send_email",
            workspace_id="ws-a", parameters={"recipient": "a@example.com"},
            risk_level="high",
        )

    decision.metadata["action_parameter_digest"] = gate.canonical_parameter_digest(
        {"recipient": "a@example.com"}
    )
    kernel._require_durable_decision(
        decision_id="dec_bound", contract=contract, action_type="send_email",
        workspace_id="ws-a", parameters={"recipient": "a@example.com"},
        risk_level="high",
    )
    gate._decisions[decision.decision_id] = decision
    with pytest.raises(DecisionGateError, match="parameter"):
        DecisionGate.require_for_action(
            gate, "dec_bound", action_name="send_email", workspace_id="ws-a",
            parameters={"recipient": "attacker@example.com"},
        )
