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
    )


def test_council_cannot_issue_an_approved_decision():
    gate = DecisionGate()
    with pytest.raises(DecisionGateError, match="advisory and cannot issue"):
        gate.issue(
            source=DecisionSource.COUNCIL,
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
    assert name == "council.decided"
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
async def test_synapse_council_path_is_advisory_only():
    from core.synapses import SynapseMatrix

    matrix = SynapseMatrix()
    result = await matrix._deliberate_council(
        {"proposal_id": "prop-synapse"},
        "ws-synapse",
        "corr-synapse",
        "wp_synapse_test_action",
        "high",
    )
    assert result["approved"] is False
    assert result["advisory_only"] is True


@pytest.mark.asyncio
async def test_canonical_publish_council_never_mints_execution_authorization():
    from domain.publishing.canonical_pipeline import _council_deliberate

    result = await _council_deliberate(
        "ws-publish",
        {"caption": "test", "platform": "facebook", "topic": "test"},
        None,
        require=True,
    )
    assert result.get("decision_id") is None
    if result.get("status") == "ok":
        assert result["advisory_only"] is True
        assert result["council_verdict"] in {"approved", "not_approved"}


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
async def test_canonical_heal_consumer_enqueues_one_governed_command():
    from services.workforce.consumers.heal_command_consumer import HealCommandConsumer

    class Bus:
        async def subscribe(self, *args, **kwargs):
            return None

    consumer = HealCommandConsumer(bus=Bus())
    dispatched = []

    async def dispatch(command_id, body):
        dispatched.append((command_id, body))
        return {"ok": True, "transaction_id": "tx-1"}

    consumer._dispatch = dispatch
    event = {
        "engine": "scheduler",
        "reason": "degraded",
        "workspace_id": "ws-a",
        "correlation_id": "corr-heal",
    }
    await consumer._on_heal_command(event)
    await consumer._on_heal_command(event)
    assert len(dispatched) == 1
    assert dispatched[0][0] == "scheduler.restart"
    assert dispatched[0][1]["workspace_id"] == "ws-a"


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
    decided = [item for item in bus.published if item[0] == "council.decided"]
    assert decided
    payload = decided[0][1]
    assert payload["approved"] is False
    assert payload["advisory_only"] is True
    assert payload["authority_owner"] == "director"
