"""HTTP-level tests for the operational-attention routes."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.request_context import RequestContext
from core.security.deps import require_auth_context
from routes.operational_attention_routes import router
from services.operational_attention_contracts import SourceHealth, SourceStatus, TenantScope
from services.operational_attention_sources import ResolvedSources, StaticAttentionSourceResolver


NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def _health(source, count, scope=TenantScope.WORKSPACE.value):
    return SourceHealth(source, SourceStatus.LIVE.value, count, NOW.isoformat(), scope, None)


def _sources(workspace: str = "ws-1") -> ResolvedSources:
    return ResolvedSources(
        workspace_id=workspace,
        decisions=[
            {
                "decision_id": "d1",
                "workspace_id": workspace,
                "action_name": "publish_post",
                "approved": False,
                "risk_level": "high",
                "created_at": (NOW - timedelta(seconds=30)).isoformat(),
            }
        ],
        action_outbox=[
            {
                "intent_id": "i1",
                "workspace_id": workspace,
                "action_type": "publish_post",
                "risk_level": "high",
                "decision_id": "d1",
                "status": "pending",
                "created_at": (NOW - timedelta(seconds=30)).isoformat(),
                "updated_at": (NOW - timedelta(seconds=10)).isoformat(),
            }
        ],
        director_tasks=[
            {
                "id": "t1",
                "workspace_id": workspace,
                "status": "approval_required",
                "payload": {"capability": "launch_campaign", "risk": "high"},
                "created_at": (NOW - timedelta(seconds=60)).isoformat(),
                "updated_at": (NOW - timedelta(seconds=60)).isoformat(),
            }
        ],
        recommendations=[
            {
                "recommendation_id": "r1",
                "workspace_id": workspace,
                "domain": "growth",
                "title": "Try reels",
                "rationale": "engagement up",
                "confidence": "HIGH",
                "risk": "medium",
                "capability": "content.reels",
                "state": "ADVISORY",
                "evidence": [{"source": "metrics", "referenceId": "m-1"}],
                "created_at": (NOW - timedelta(minutes=5)).isoformat(),
                "updated_at": (NOW - timedelta(minutes=5)).isoformat(),
            }
        ],
        health=[
            _health("governed_decisions", 1),
            _health("action_outbox", 1),
            _health("director_tasks", 1),
            _health("director_recommendations", 1),
        ],
    )


@dataclass
class FakeEntry:
    event_id: str
    event_name: str
    payload: dict
    sequence_number: int
    published_at: datetime
    source_engine: str = "test"
    workspace_id: str | None = None


class FakeBus:
    def __init__(self, entries):
        self._event_store = list(entries)
        self._sequence_number = max((entry.sequence_number for entry in entries), default=0)


def _ctx(role: str = "operator", workspace: str = "ws-1") -> RequestContext:
    return RequestContext(
        principal_id="user-1",
        workspace_id=workspace,
        role=role,
        permissions=(),
        principal_type="human",
        auth_method="supabase_jwt",
    )


def _app(role: str = "operator", workspace: str = "ws-1", sources: ResolvedSources | None = None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth_context] = lambda: _ctx(role, workspace)
    app.state.operational_attention_source_resolver = StaticAttentionSourceResolver(sources or _sources(workspace))
    return app


def test_endpoint_requires_authentication():
    app = FastAPI()
    app.include_router(router)
    app.state.operational_attention_source_resolver = StaticAttentionSourceResolver(_sources())
    response = TestClient(app).get("/api/v1/operational-attention")
    assert response.status_code == 401


def test_workspace_scoped_response_carries_authority_contract():
    response = TestClient(_app()).get("/api/v1/operational-attention")
    assert response.status_code == 200
    payload = response.json()
    assert payload["workspaceId"] == "ws-1"
    assert payload["authority"]["readOnly"] is True
    assert payload["authority"]["actionAuthorityGranted"] is False
    assert payload["evidenceProvenance"]["source"] == "kdo.operational_attention"


def test_cross_workspace_snapshot_is_rejected():
    app = _app(workspace="ws-1", sources=_sources("ws-2"))
    response = TestClient(app).get("/api/v1/operational-attention")
    assert response.status_code == 403


def test_decision_queue_requires_operator():
    response = TestClient(_app(role="viewer")).get("/api/v1/operational-attention/decision-queue")
    assert response.status_code == 403


def test_decision_queue_references_authoritative_records_only():
    response = TestClient(_app(role="operator")).get("/api/v1/operational-attention/decision-queue")
    assert response.status_code == 200
    payload = response.json()
    assert payload["authority"]["secondApprovalAuthorityCreated"] is False
    tables = {entry["authoritativeTable"] for entry in payload["entries"]}
    assert "decisions" in tables
    assert "director_tasks" in tables
    for entry in payload["entries"]:
        assert entry["authoritativeId"]
        assert entry["actionAuthorityGranted"] is False


def test_recommendations_are_advisory_only_over_http():
    response = TestClient(_app()).get("/api/v1/operational-attention/recommendations")
    assert response.status_code == 200
    payload = response.json()
    assert payload["authority"]["advisoryOnly"] is True
    for recommendation in payload["recommendations"]:
        assert recommendation["advisoryOnly"] is True
        assert all(value is False for value in recommendation["executionSemantics"].values())


def test_source_unavailability_degrades_response_not_500():
    degraded = ResolvedSources(
        workspace_id="ws-1",
        health=[
            SourceHealth(
                "governed_decisions",
                SourceStatus.LIVE.value,
                0,
                NOW.isoformat(),
                TenantScope.WORKSPACE.value,
                None,
            ),
            SourceHealth(
                "action_outbox",
                SourceStatus.UNAVAILABLE.value,
                0,
                NOW.isoformat(),
                TenantScope.WORKSPACE.value,
                "action_outbox:RuntimeError",
            ),
        ],
    )
    app = _app()
    app.state.operational_attention_source_resolver = StaticAttentionSourceResolver(degraded)
    response = TestClient(app).get("/api/v1/operational-attention")
    assert response.status_code == 200
    payload = response.json()
    assert payload["state"] == "DEGRADED"
    statuses = {source["source"]: source["status"] for source in payload["sources"]}
    assert statuses["action_outbox"] == "UNAVAILABLE"
    assert payload["items"] == []


def test_attention_filters_are_applied_over_http():
    response = TestClient(_app()).get(
        "/api/v1/operational-attention",
        params=[("kind", "command_approval"), ("kind", "director_task")],
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["items"]
    assert {item["kind"] for item in payload["items"]} <= {"command_approval", "director_task"}
    assert payload["pagination"]["filters"]["kind"] == ["command_approval", "director_task"]


def test_pagination_cursor_round_trips_over_http():
    client = TestClient(_app())
    first = client.get("/api/v1/operational-attention", params={"limit": 1})
    assert first.status_code == 200
    cursor = first.json()["pagination"]["nextCursor"]
    assert cursor
    second = client.get("/api/v1/operational-attention", params={"limit": 1, "cursor": cursor})
    assert second.status_code == 200
    assert second.json()["items"][0]["itemId"] != first.json()["items"][0]["itemId"]


def test_etag_makes_repeated_reads_idempotent():
    client = TestClient(_app())
    first = client.get("/api/v1/operational-attention")
    assert first.status_code == 200
    etag = first.headers["ETag"]
    second = client.get("/api/v1/operational-attention", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.headers["ETag"] == etag


def test_invalid_cursor_returns_400():
    response = TestClient(_app()).get("/api/v1/operational-attention", params={"cursor": "not-a-cursor"})
    assert response.status_code == 400
    assert "invalid_cursor" in response.json()["detail"]


def test_events_endpoint_replays_workspace_events():
    app = _app()
    app.state.event_bus = FakeBus(
        [
            FakeEntry(
                "e1",
                "action_outbox.created",
                {"workspace_id": "ws-1", "status": "pending"},
                1,
                NOW,
                workspace_id="ws-1",
            ),
            FakeEntry(
                "e2",
                "action_outbox.created",
                {"workspace_id": "ws-2", "status": "pending"},
                2,
                NOW,
                workspace_id="ws-2",
            ),
        ]
    )
    response = TestClient(app).get("/api/v1/operational-attention/events")
    assert response.status_code == 200
    payload = response.json()
    assert [event["eventId"] for event in payload["events"]] == ["e1"]
    assert payload["cursor"]["headSequence"] == 2


def test_source_unavailable_returns_safe_503(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth_context] = lambda: _ctx("operator", "ws-1")
    monkeypatch.setattr("routes.operational_attention_routes._db", lambda: None)
    response = TestClient(app).get("/api/v1/operational-attention")
    assert response.status_code == 503
    assert "operational_attention_unavailable" in response.json()["detail"]


def test_response_does_not_echo_other_workspace_data():
    app = _app(workspace="ws-1", sources=_sources("ws-1"))
    response = TestClient(app).get("/api/v1/operational-attention")
    assert response.status_code == 200
    body = response.text
    assert "ws-2" not in body
