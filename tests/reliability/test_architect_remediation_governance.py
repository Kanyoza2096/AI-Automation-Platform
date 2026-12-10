"""Focused regression tests for the independent architect remediation.

These are local deterministic tests. They do not call providers, start
workers, mutate a database, or grant autonomy.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from types import SimpleNamespace

import pytest

from core.decision_gate import (
    DecisionGate,
    DecisionGateError,
    DecisionSource,
    PlatformSystemIssuer,
)
from core.plugin_execution import PluginExecutionDenied, run_governed_plugin
from core.request_context import RequestContext
from services.v71_3_agent_memory import AgentMemoryRegistry, MemoryKind
from services.v71_1_agent_identity import AgentIdentityRegistry, AgentStatus
from services.v71_17_durable_workforce_execution import WorkforceExecutionResult
from services.v71_9_bounded_autonomous_operations import _normalize_automation_result
from services.v82_tenant_workspace_isolation import IsolationViolation, TenantWorkspaceIsolation


def _verified_platform_human(monkeypatch, *, workspace_id="ws-a"):
    """Build the real gateway-bound platform context, not a synthesized one."""
    from core.request_context import clear_request_context
    from core.security.deps import _bind_verified_gateway_human_context

    secret = "k" * 32
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    timestamp = str(int(time.time() * 1000))
    request_id = "req-verified-1"
    actor_id = "human-platform-1"
    actor_role = "owner"
    platform_role = "super_admin"
    canonical = "|".join(
        (timestamp, request_id, workspace_id, actor_id, actor_role, platform_role)
    )
    signature = hmac.new(
        secret.encode(), canonical.encode(), hashlib.sha256
    ).hexdigest()
    request = SimpleNamespace(
        headers={
            "x-kcpg-context-timestamp": timestamp,
            "x-kcpg-context-request-id": request_id,
            "x-kcpg-context-workspace-id": workspace_id,
            "x-kcpg-context-actor-id": actor_id,
            "x-kcpg-context-actor-role": actor_role,
            "x-kcpg-context-platform-role": platform_role,
            "x-kcpg-context-signature": signature,
            "X-Workspace-ID": workspace_id,
        },
        state=SimpleNamespace(),
    )
    machine = RequestContext(
        principal_id="gateway",
        workspace_id=workspace_id,
        role="admin",
        principal_type="machine",
        auth_method="service_key",
        species_privileges=True,
    )
    context = _bind_verified_gateway_human_context(request, machine, request_id)
    assert context is not None
    clear_request_context()
    return context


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


def test_platform_scope_requires_authenticated_platform_principal(monkeypatch):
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
        platform_principal=_verified_platform_human(monkeypatch),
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


def test_synthesized_platform_context_is_rejected(monkeypatch):
    gate = DecisionGate()
    synthesized = RequestContext(
        principal_id="human-1",
        workspace_id="ws-a",
        role="owner",
        principal_type="human",
        auth_method="supabase_jwt",
        platform_role="super_admin",
        platform_permissions=("platform:authorize",),
        metadata={"authority_source": "self_asserted"},
    )
    with pytest.raises(DecisionGateError, match="Platform-scope decision requires"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="platform",
            action_name="publish",
            approved=True,
            platform_principal=synthesized,
            target_workspace_ids=["ws-any"],
        )
    unverified = RequestContext(
        principal_id="human-1",
        workspace_id="ws-a",
        role="owner",
        principal_type="human",
        auth_method="supabase_jwt",
        platform_role="super_admin",
        platform_permissions=("platform:authorize",),
        metadata={},
    )
    with pytest.raises(DecisionGateError, match="Platform-scope decision requires"):
        gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="platform",
            action_name="publish",
            approved=True,
            platform_principal=unverified,
            target_workspace_ids=["ws-any"],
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
async def test_governed_plugin_requires_authenticated_context_and_decision():
    calls = []

    class Kernel:
        async def execute(self, **kwargs):
            calls.append(kwargs)
            return {"status": "succeeded"}

    with pytest.raises(PluginExecutionDenied, match="authenticated RequestContext"):
        await run_governed_plugin(
            Kernel(),
            command="send",
            action_type="plugin.send",
            decision_id="dec-1",
            idempotency_key="idem-1",
        )
    with pytest.raises(PluginExecutionDenied, match="capability"):
        await run_governed_plugin(
            Kernel(),
            ctx=_human(role="viewer"),
            command="send",
            action_type="plugin.send",
            decision_id="dec-1",
            idempotency_key="idem-1",
        )
    with pytest.raises(PluginExecutionDenied, match="decision_id"):
        await run_governed_plugin(
            Kernel(),
            ctx=_human(role="admin"),
            command="send",
            action_type="plugin.send",
            decision_id="",
            idempotency_key="idem-1",
        )
    result = await run_governed_plugin(
        Kernel(),
        ctx=_human(role="admin"),
        command="send",
        action_type="plugin.send",
        decision_id="dec-1",
        idempotency_key="idem-1",
        params={"workspace_id": "ws-attacker", "body": "hello"},
    )
    assert result["status"] == "succeeded"
    assert calls[0]["workspace_id"] == "ws-a"
    assert "workspace_id" not in calls[0]["parameters"]
    assert calls[0]["decision_id"] == "dec-1"


def test_memory_context_is_workspace_scoped_and_provenanced():
    identities = AgentIdentityRegistry("ws-a")
    identities.register(agent_id="agent-1", name="Agent One", purpose="test memory")
    identities.transition(agent_id="agent-1", status=AgentStatus.ACTIVE)
    registry = AgentMemoryRegistry("ws-a", identities)
    memory = registry.remember(
        memory_id="mem-1",
        agent_id="agent-1",
        kind=MemoryKind.PREFERENCE,
        subject="customer",
        content="prefers email",
        source="verified_task:task-1",
        confidence=0.9,
    )
    context = registry.usable_context(agent_id="agent-1", subject="customer")
    assert len(context) == 1
    assert context[0]["workspace_id"] == "ws-a"
    assert context[0]["memory_id"] == memory.memory_id
    assert context[0]["provenance"]["source"] == "verified_task:task-1"
    assert context[0]["advisory"] is True
    with pytest.raises(ValueError, match="tenant_mismatch"):
        AgentMemoryRegistry("ws-b", identities)


def test_isolation_uses_keyed_integrity():
    iso = TenantWorkspaceIsolation()
    binding = iso.bind("mission", "mission-1", "tenant-a", "ws-a")
    assert binding.fingerprint
    assert iso.integrity_mode in {"hmac_sha256", "process_ephemeral"}
    iso._db.execute(
        "UPDATE isolation_bindings SET tenant_id='tenant-b' WHERE resource_id='mission-1'"
    )
    iso._db.commit()
    with pytest.raises(IsolationViolation, match="tampered"):
        iso.assert_access("mission", "mission-1", "tenant-b", "ws-a")
    iso.close()


def test_workforce_status_alone_is_not_verification():
    completed = WorkforceExecutionResult(
        "run-1", "ws-a", "completed", "execution_candidate", True, True
    )
    assert "verified_outcome" not in completed.to_dict()

    unverified = WorkforceExecutionResult(
        "run-1", "ws-a", "completed", "execution_candidate", True, True,
        verification={"authoritative": False, "decision_id": "dec-1", "evidence_refs": ["x"]},
    )
    assert "verified_outcome" not in unverified.to_dict()

    adversarial = WorkforceExecutionResult(
        "run-1", "ws-a", "completed", "execution_candidate", True, True,
        verification={
            "authoritative": True,
            "outcome": "success",
            "score": 1.0,
            "decision_id": "dec-1",
            "execution_id": "exe-1",
            "intent_id": "intent-1",
            "evidence_refs": ["outbox:act-1"],
        },
    )
    assert "verified_outcome" not in adversarial.to_dict()

    from services.outcome_verification import TrustedOutcomeVerification

    verified = WorkforceExecutionResult(
        "run-1", "ws-a", "completed", "execution_candidate", True, True,
        verification=TrustedOutcomeVerification(
            outcome="success",
            decision_id="dec-1",
            correlation_id="corr-1",
            intent_id="intent-1",
            execution_id="exe-1",
            evidence_refs=("action_outbox:intent-1", "execution_ledger:exe-1"),
            provider_object_id="provider-obj-1",
            score=1.0,
        ),
    )
    payload = verified.to_dict()
    assert payload["verified_outcome"] is True
    assert payload["outcome_evidence"]["decision_id"] == "dec-1"


def test_automation_result_normalization_never_infers_success():
    class Row:
        def __init__(self, status):
            self.status = status

    assert _normalize_automation_result([Row("completed")]) == "completed"
    assert _normalize_automation_result([Row("completed"), Row("failed")]) == "failed"
    assert _normalize_automation_result([Row("uncertain")]) == "uncertain"
    assert _normalize_automation_result([Row("approval_required")]) == "approval_required"
    assert _normalize_automation_result([Row("in_progress")]) == "in_progress"
    assert _normalize_automation_result([Row("dry_run")]) == "dry_run"
    assert _normalize_automation_result([Row("replayed")]) == "replayed"
    assert _normalize_automation_result([Row("dry_run"), Row("completed")]) == "unknown"
    assert _normalize_automation_result([]) == "empty"
    assert _normalize_automation_result([Row("mystery")]) == "unknown"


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


def test_onboarding_persists_canonical_agent_identity_fingerprint():
    from types import SimpleNamespace
    from services.business_onboarding import BusinessOnboardingKernel
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    class Query:
        def __init__(self, store, table):
            self.store = store
            self.table = table
            self.payload = None

        def select(self, *args, **kwargs):
            return self

        def eq(self, *args, **kwargs):
            return self

        def maybe_single(self):
            return self

        def insert(self, row):
            self.payload = row
            return self

        def upsert(self, row, on_conflict=None):
            self.payload = row
            return self

        def update(self, row):
            self.payload = row
            return self

        def execute(self):
            if self.payload is not None:
                rows = self.store.setdefault(self.table, [])
                if self.table == "agent_identities" and self.payload in rows:
                    raise ValueError("duplicate_agent_identity")
                if self.table == "agent_identities" and any(
                    row.get("workspace_id") == self.payload.get("workspace_id")
                    and row.get("agent_id") == self.payload.get("agent_id")
                    for row in rows
                ):
                    raise ValueError("duplicate_agent_identity")
                rows.append(self.payload)
            return SimpleNamespace(data=None)

    class DB:
        def __init__(self):
            self.store = {}

        def table(self, name):
            return Query(self.store, name)

    db = DB()
    plan = {
        "plan_id": "plan-1",
        "business_profile": {"business_type": "cafe", "audience": "locals"},
        "content_pillars": [],
        "workers": [{
            "role": "content_writer",
            "purpose": "write posts",
            "capabilities": ["content.write"],
        }],
        "rules": [],
        "connectors": [],
    }
    result = BusinessOnboardingKernel(db).provision("ws-onboard", plan)
    assert result["status"] == "ready"
    row = db.store["agent_identities"][0]
    assert row["identity_fingerprint"] != "onboarding-provisioned"
    identity = AgentIdentity(
        agent_id=row["agent_id"],
        workspace_id=row["workspace_id"],
        name=row["name"],
        purpose=row["purpose"],
        agent_class=row["agent_class"],
        version=row["version"],
        status=AgentStatus(row["status"]),
        declared_capabilities=tuple(row["declared_capabilities"]),
        metadata=row["metadata"],
        identity_fingerprint=row["identity_fingerprint"],
    )
    registry = AgentIdentityRegistry("ws-onboard")
    registry.assert_integrity(identity)
    assert identity.status is AgentStatus.PROPOSED

    # A second onboarding plan must not overwrite an existing workspace agent.
    duplicate_plan = {**plan, "plan_id": "plan-2"}
    original_row = dict(row)
    with pytest.raises(ValueError, match="duplicate_agent_identity"):
        BusinessOnboardingKernel(db).provision("ws-onboard", duplicate_plan)
    assert db.store["agent_identities"][0] == original_row
    assert len(db.store["agent_identities"]) == 1



def test_business_onboarding_resumes_after_partial_provisioning_without_duplicates():
    from types import SimpleNamespace
    from services.business_onboarding import BusinessOnboardingKernel

    class Query:
        def __init__(self, db, table):
            self.db, self.table = db, table
            self.filters, self.payload, self.operation = [], None, "select"

        def select(self, *args, **kwargs):
            self.operation = "select"
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def maybe_single(self):
            return self

        def insert(self, row):
            self.operation, self.payload = "insert", dict(row)
            return self

        def update(self, row):
            self.operation, self.payload = "update", dict(row)
            return self

        def execute(self):
            rows = self.db.rows.setdefault(self.table, [])
            matches = [row for row in rows if all(row.get(k) == v for k, v in self.filters)]
            if self.operation == "select":
                return SimpleNamespace(data=dict(matches[0]) if matches else None)
            if self.operation == "insert":
                if self.db.fail_table == self.table:
                    self.db.fail_table = None
                    raise RuntimeError("injected_interruption")
                unique = {
                    "business_onboarding_plans": ("plan_id",),
                    "brands": ("id",),
                    "agent_identities": ("workspace_id", "agent_id"),
                    "business_automation_rules": ("rule_id",),
                }.get(self.table, ())
                if unique and any(all(row.get(k) == self.payload.get(k) for k in unique) for row in rows):
                    raise ValueError("duplicate_resource")
                rows.append(dict(self.payload))
                return SimpleNamespace(data=dict(self.payload))
            if self.operation == "update":
                for row in matches:
                    row.update(self.payload)
                return SimpleNamespace(data=matches)
            raise AssertionError(self.operation)

    class DB:
        def __init__(self):
            self.rows = {}
            self.fail_table = "agent_identities"

        def table(self, name):
            return Query(self, name)

    db = DB()
    plan = {
        "plan_id": "plan-resume-1",
        "business_profile": {"business_type": "coffee_shop", "audience": "local customers"},
        "content_pillars": ["coffee"],
        "workers": [{"role": "content_writer", "purpose": "write posts", "capabilities": ["content.write"]}],
        "rules": [{"id": "daily-post", "name": "Daily post", "trigger": "schedule",
                   "action": "draft_content", "risk": "low"}],
        "connectors": [],
    }
    kernel = BusinessOnboardingKernel(db)
    with pytest.raises(RuntimeError, match="injected_interruption"):
        kernel.provision("ws-resume", plan)

    plan_row = db.rows["business_onboarding_plans"][0]
    assert plan_row["status"] == "failed"
    assert plan_row["provisioned"]["brand"].startswith("onboard_")
    assert len(db.rows["brands"]) == 1
    assert "agent_identities" not in db.rows

    result = kernel.provision("ws-resume", plan)
    assert result["status"] == "ready"
    assert len(db.rows["brands"]) == 1
    assert len(db.rows["agent_identities"]) == 1
    assert len(db.rows["business_automation_rules"]) == 1
    assert db.rows["business_automation_rules"][0]["enabled"] is False
    assert db.rows["business_onboarding_plans"][0]["status"] == "ready"

def test_advisory_swarm_plan_is_bounded_and_never_authorizes_execution():
    from services.director.orchestration.advisory_plan import build_advisory_swarm_plan

    agents = [
        {"agent_id": f"agent-{i}", "workspace_id": "ws-a", "capabilities": ["review"]}
        for i in range(10)
    ]
    agents.append({"agent_id": "other-tenant", "workspace_id": "ws-b", "capabilities": ["review"]})
    plan = build_advisory_swarm_plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        objective="review the launch plan and identify blockers",
        available_agents=agents,
        required_capabilities=["review"],
    ).to_dict()
    assert plan["authority"] == "advisory_only"
    assert plan["execution_authorized"] is False
    assert plan["decision_gate_required"] is True
    assert plan["action_kernel_required"] is True
    assert len(plan["selected_agent_ids"]) <= 4
    assert "other-tenant" not in plan["selected_agent_ids"]
    assert all(step["advisory"] is True for step in plan["steps"])
    assert "governance_blocked" in plan["stop_criteria"]
    with pytest.raises(ValueError, match="no_eligible_specialist"):
        build_advisory_swarm_plan(
            mission_id="mission-1",
            workspace_id="ws-a",
            objective="review",
            available_agents=agents,
            required_capabilities=["does-not-exist"],
        )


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


def test_mission_control_lifecycle_never_fabricates_progress():
    from services.director.orchestration.mission_control_projection import (
        summarize_execution_lifecycle,
    )

    empty = summarize_execution_lifecycle({"task_status": {"t1": "completed"}})
    assert empty["stages"]["request"]["status"] == "unavailable"
    assert empty["stages"]["admission"]["status"] == "unavailable"
    assert empty["stages"]["authorization"]["status"] == "unavailable"
    assert empty["stages"]["execution"]["status"] == "unavailable"
    assert empty["stages"]["evidence"]["status"] == "unavailable"
    assert empty["progress_is_never_inferred_from_later_stage"] is True

    partial = summarize_execution_lifecycle({
        "mission_request": {"request_id": "req-1"},
        "mission_admission": {"admission_id": "adm-1", "mission_id": "m-1"},
        "authorization": {"decision_id": "dec-1", "approved": True, "source": "director_auto"},
    })
    assert partial["stages"]["request"]["status"] == "recorded"
    assert partial["stages"]["admission"]["status"] == "recorded"
    assert partial["stages"]["authorization"]["decision_id"] == "dec-1"
    assert partial["stages"]["execution"]["status"] == "unavailable"
    assert partial["stages"]["evidence"]["status"] == "unavailable"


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
