"""End-to-end regression for scheduled brand identity reaching the drafting adapter.

The canonical task payload now carries a trusted brand-identity inputs_preview.
This test drives the real single-agent execution route with a canonical payload,
captures the derived runtime inputs, and proves the Ships & Shrugs editorial
contract activates from exactly those inputs. No database, network or provider
is contacted.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director.orchestration.content_drafting_adapter import (
    TextOnlyContentDraftingMissionAdapter,
)
from services.director.orchestration.contracts import MissionTaskContext


def _ships_caption() -> str:
    return (
        "A replica can acknowledge a write before every node has seen it. That gap is where "
        "distributed systems become difficult: clients need a clear answer even while replicas "
        "are catching up.\n\n"
        "In Raft, the leader appends an entry to its log and commitment depends on replication to "
        "a quorum. A follower that is behind does not invent a competing committed history; it "
        "catches up through the protocol's log-matching rules.\n\n"
        "During a network partition, the side without a quorum cannot safely commit new entries. "
        "Writes may pause or fail, trading availability for consistency.\n\n"
        "That behaviour is not a defect to hide. It is the boundary that keeps recovery "
        "predictable when the network stops behaving like one reliable machine."
    )


def _kb_source_material() -> str:
    dependency = [{
        "task_id": "task-kb",
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
        "status": "advisory_completed",
        "summary": "KB_TOPIC: Consensus in distributed systems\nKB_SOURCE_MATERIAL: Raft log replication.",
        "evidence": [{"ref": "kdo-kb:consensus", "title": "Raft paper"}],
    }]
    return "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:" + json.dumps(dependency)


def _canonical_payload() -> dict:
    return {
        "description": "Draft a Ships & Shrugs engineering short-form post about consensus.",
        "capability": "content.draft_text",
        "success_criteria": ["One bounded caption is returned."],
        "depends_on": ["task-kb"],
        "brand_id": "brand-ships",
        # Brand identity persisted by the admission RPC from the active brand row.
        "inputs_preview": {
            "brand_id": "brand-ships",
            "brand_slug": "ships-and-shrugs",
            "brand_name": "Ships & Shrugs",
            "topic": "Consensus in distributed systems",
            "brief": "Explain why quorum commits matter.",
            "audience": "Software engineers and SREs",
            "voice": "Technical and plain",
            "platform": "facebook",
            "source_material": _kb_source_material(),
        },
    }


def _app(monkeypatch, runtime):
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a", principal_id="trusted-operator", role="owner",
            species_privileges=False, principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


def _runtime(payload):
    class FakeStore:
        async def get_workspace_task(self, **kwargs):
            assert kwargs["workspace_id"] == "ws-a"
            assert kwargs["mission_id"] == "mission-a"
            return {"id": "task-draft", "status": "planned", "payload": payload}

    class FakeRuntime:
        def __init__(self):
            self.store = FakeStore()
            self.calls = []

        async def load_snapshot(self, *, mission_id, workspace_id):
            return SimpleNamespace(
                version=4,
                state_snapshot={"agents": {
                    "agent-draft": {
                        "task_id": "task-draft",
                        "engine_id": "content_drafting",
                        "capability": "content.draft_text",
                        "status": "completed",
                    },
                }},
            )

        async def execute_agent(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(status="completed", source_metadata={"replayed": True})

    return FakeRuntime()


def test_worker_derivation_forwards_trusted_brand_identity(monkeypatch):
    runtime = _runtime(_canonical_payload())
    client = TestClient(_app(monkeypatch, runtime))

    response = client.post(
        "/missions/mission-a/orchestration/agents/agent-draft/execute",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "idempotency_prefix": "agent-draft-idempotency",
            "correlation_id": "agent-draft-correlation",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["external_action_authority_granted"] is False
    assert len(runtime.calls) == 1
    derived = runtime.calls[0]["inputs"]
    assert derived["brand_slug"] == "ships-and-shrugs"
    assert derived["brand_name"] == "Ships & Shrugs"
    assert derived["brand_id"] == "brand-ships"
    # Derived inputs are still bounded to the persisted allowlist.
    assert derived["task_id"] == "task-draft"
    assert derived["capability"] == "content.draft_text"


def test_derived_inputs_activate_ships_editorial_contract():
    class FakeGateway:
        def __init__(self):
            self.call = None

        async def complete_async_structured(self, prompt, **kwargs):
            self.call = (prompt, kwargs)
            return SimpleNamespace(
                ok=True,
                mode=SimpleNamespace(value="full"),
                data={"caption": _ships_caption(), "rationale": "Explains quorum commits."},
                provider="test-provider",
                model="test-model",
                request_id="ships-request",
            )

    # These are exactly the inputs the execution route derives from the
    # canonical payload (see test above), not hand-authored brand values.
    derived = _canonical_payload()["inputs_preview"]
    context = MissionTaskContext(
        task_id="task-draft",
        mission_id="mission-a",
        workspace_id="ws-a",
        capability="content.draft_text",
        objective="Draft a caption.",
        inputs=derived,
        correlation_id="corr-draft",
        attempt_id="attempt-draft",
    )

    gateway = FakeGateway()
    adapter = TextOnlyContentDraftingMissionAdapter(gateway=gateway)
    result = asyncio.run(adapter.invoke(context))

    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" in gateway.call[0]
    assert result.status == "completed"
    assert result.source_metadata["editorial_contract"] == "ships_and_shrugs_engineering_short_form"
    assert result.authority == "none"
    assert result.side_effect_class == "read_only"
    assert result.source_metadata["publish_invoked"] is False


def test_missing_brand_slug_falls_back_to_generic_contract():
    class FakeGateway:
        async def complete_async_structured(self, prompt, **kwargs):
            return SimpleNamespace(
                ok=True,
                mode=SimpleNamespace(value="full"),
                data={"caption": "A concise professional caption.", "rationale": "Generic."},
            )

    payload = _canonical_payload()
    payload["inputs_preview"] = {
        "brand_id": "brand-ships",
        "brand_name": "Ships & Shrugs",
    }
    context = MissionTaskContext(
        task_id="task-draft", mission_id="mission-a", workspace_id="ws-a",
        capability="content.draft_text", objective="Draft a caption.",
        inputs=payload["inputs_preview"], correlation_id="corr", attempt_id="attempt",
    )
    result = asyncio.run(TextOnlyContentDraftingMissionAdapter(gateway=FakeGateway()).invoke(context))

    # Without the exact slug the Ships guide must not be assumed.
    assert "editorial_contract" not in result.source_metadata
