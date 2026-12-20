"""Read and resolve the durable colony board through the authenticated API."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient


class FakeColonyStore:
    def __init__(self):
        self.calls = []
        self.board = {
            "artifacts": [
                {
                    "entry_id": "e" * 64,
                    "kind": "finding",
                    "task_id": "task-a",
                    "author_role": "research",
                    "author_agent_id": "agent-a",
                    "version": 1,
                    "content_ref": "agent://agent-a/finding/abc",
                    "content_summary": "bounded finding",
                    "content_digest": "d" * 64,
                    "supersedes": "",
                    "provenance": ["agent:agent-a"],
                    "created_at": "2026-12-20T12:00:00+00:00",
                }
            ],
            "signals": [
                {
                    "signal_id": "s" * 64,
                    "kind": "blocker",
                    "task_id": "task-a",
                    "author_role": "research",
                    "author_agent_id": "agent-a",
                    "summary": "source missing",
                    "resolves_signal_id": "",
                    "evidence_ref": "",
                    "created_at": "2026-12-20T12:01:00+00:00",
                }
            ],
            "claims": [
                {
                    "claim_id": "claim-1",
                    "task_id": "task-a",
                    "work_key": "task-a:research",
                    "owner_id": "agent-a",
                    "status": "active",
                    "lease_expires_at": "2026-12-20T12:03:00+00:00",
                    "created_at": "2026-12-20T12:00:00+00:00",
                }
            ],
        }
        self.expired = [
            {
                "claim_id": "claim-old",
                "task_id": "task-b",
                "work_key": "task-b:writing",
                "owner_id": "agent-b",
                "lease_expires_at": "2026-12-20T11:00:00+00:00",
                "recovery_classification": "claim_expired_work_unresolved",
                "automatic_retry_permitted": False,
            }
        ]

    async def read_colony_board(self, **kwargs):
        self.calls.append(("board", kwargs))
        return self.board

    async def assess_expired_colony_claims(self, **kwargs):
        self.calls.append(("expired", kwargs))
        return self.expired

    async def publish_colony_signal(self, **kwargs):
        self.calls.append(("publish_signal", kwargs))
        return {"signal_id": kwargs["signal_id"], "replayed": False}


def _app(monkeypatch, store, *, machine=False):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("KDO_DIRECTOR_COLONY_OBSERVABILITY_ENABLED", "1")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    async def load_snapshot(**kwargs):
        return SimpleNamespace(state_snapshot={})

    app.state.director_mission_runtime = SimpleNamespace(
        store=store, load_snapshot=load_snapshot
    )

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a",
            principal_id="agent-1" if machine else "trusted-operator",
            role="operator",
            species_privileges=False,
            principal_type="agent" if machine else "human",
            auth_method="workload_token" if machine else "supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        request.state.workload_principal = (
            SimpleNamespace(agent_id="agent-1", scopes=frozenset({"advisory"})) if machine else None
        )
        return await call_next(request)

    return app


def test_colony_board_is_read_only_and_workspace_scoped(monkeypatch):
    store = FakeColonyStore()
    client = TestClient(_app(monkeypatch, store))

    response = client.get(
        "/missions/mission-a/orchestration/colony",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["workspace_id"] == "workspace-a"
    assert body["artifacts"][0]["content_summary"] == "bounded finding"
    assert body["signals"][0]["kind"] == "blocker"
    assert body["claims"][0]["work_key"] == "task-a:research"
    assert body["expired_claims"][0]["automatic_retry_permitted"] is False
    assert body["read_only"] is True
    assert body["external_action_authority_granted"] is False
    assert ("board", {"workspace_id": "workspace-a", "mission_id": "mission-a", "limit": 200}) in store.calls


def test_colony_board_is_disabled_without_the_flag(monkeypatch):
    store = FakeColonyStore()
    app = _app(monkeypatch, store)
    monkeypatch.delenv("KDO_DIRECTOR_COLONY_OBSERVABILITY_ENABLED")
    client = TestClient(app)

    response = client.get(
        "/missions/mission-a/orchestration/colony",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 404
    assert store.calls == []


def test_operator_can_resolve_a_blocker_but_machine_identity_cannot(monkeypatch):
    store = FakeColonyStore()
    client = TestClient(_app(monkeypatch, store))

    resolved = client.post(
        "/missions/mission-a/orchestration/colony/signals/" + "s" * 64 + "/resolve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"reason": "source supplied by operator"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["resolved"] is True
    publish = [call for call in store.calls if call[0] == "publish_signal"]
    assert publish
    kwargs = publish[0][1]
    assert kwargs["kind"] == "resolution"
    assert kwargs["resolves_signal_id"] == "s" * 64
    assert kwargs["workspace_id"] == "workspace-a"
    assert kwargs["mission_id"] == "mission-a"

    machine_client = TestClient(_app(monkeypatch, FakeColonyStore(), machine=True))
    denied = machine_client.post(
        "/missions/mission-a/orchestration/colony/signals/" + "s" * 64 + "/resolve",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"reason": "machine should not resolve"},
    )
    assert denied.status_code == 403
