"""HTTP-level tests for the evidence-backed AI Brain read API."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.request_context import RequestContext
from core.security.deps import require_auth_context
from routes.intelligence_brain_routes import router
from services.intelligence_brain_read_model import (
    STATE_UNAVAILABLE,
    BrainRepositories,
    IntelligenceBrainReadModel,
    SupabaseTableSource,
)


NOW = datetime.now(timezone.utc).isoformat()


class _Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    def __init__(self, rows):
        self.rows = list(rows)
        self.filters = []
        self._order = None
        self._range = None
        self._limit = None
        self._count = None

    def select(self, _columns, count=None):
        self._count = count
        return self

    def eq(self, column, value):
        self.filters.append((column, value))
        return self

    def gte(self, _column, _value):
        return self

    def lte(self, _column, _value):
        return self

    def order(self, column, desc=False):
        self._order = (column, desc)
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def limit(self, value):
        self._limit = value
        return self

    def execute(self):
        rows = [
            row
            for row in self.rows
            if all(row.get(column) == value for column, value in self.filters)
        ]
        total = len(rows)
        if self._order:
            column, desc = self._order
            rows.sort(key=lambda row: str(row.get(column) or ""), reverse=desc)
        if self._range:
            start, end = self._range
            rows = rows[start : end + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return _Result(rows, total if self._count == "exact" else None)


class _FakeDB:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return _Query(self.tables.get(name, []))


def _ctx(workspace_id="ws-a", *, species=False):
    return RequestContext(
        principal_id="operator-1",
        workspace_id=workspace_id,
        role="owner",
        species_privileges=species,
        auth_method="supabase_jwt",
    )


def _app(model_factory, ctx=None):
    app = FastAPI()
    app.include_router(router)
    app.state.intelligence_brain_model_factory = model_factory
    if ctx is not None:
        app.dependency_overrides[require_auth_context] = lambda: ctx
    return app


def _model_with_attempts(workspace_id="ws-a"):
    attempt = {
        "attempt_id": "attempt-1",
        "workspace_id": workspace_id,
        "run_id": "run-1",
        "stage_key": "consultation:guardian",
        "request_fingerprint": "a" * 64,
        "state": "result_persisted",
        "result_payload": {
            "ok": True,
            "attempted": ["provider-b:model-b", "provider-a:model-a"],
            "latency_ms": 42.5,
            "usage": {"total_tokens": 9},
            "text": "must be redacted",
        },
        "provider": "provider-a",
        "model": "model-a",
        "provider_request_id": "pr-1",
        "error_code": None,
        "started_at": NOW,
        "result_persisted_at": NOW,
    }
    governance_row = {
        "id": "governance-1",
        "workspace_id": workspace_id,
        "topic": "Launch",
        "decision": "approved",
        "approved": True,
        "created_at": NOW,
        "action_name": "publish_post",
        "decision_ref": "ref-1",
    }
    db = _FakeDB(
        {
            "council_decisions": [governance_row],
            "director_decisions": [],
            "agent_workforce_events": [],
            "director_observations": [],
            "director_collaboration_attempt_receipts": [attempt],
        }
    )
    return IntelligenceBrainReadModel(
        workspace_id,
        decision_source=SupabaseTableSource(
            db,
            "council_decisions",
            "id,topic,decision,approved,created_at,action_name,decision_ref",
            "created_at",
        ),
        director_decision_source=SupabaseTableSource(
            db, "director_decisions", "id,payload,timestamp", "timestamp"
        ),
        workforce_source=SupabaseTableSource(
            db,
            "agent_workforce_events",
            "event_id,event_type,actor_type,actor_id,payload_json,occurred_at",
            "occurred_at",
            id_column="event_id",
        ),
        observation_source=SupabaseTableSource(
            db, "director_observations", "id,payload,timestamp", "timestamp"
        ),
        attempt_source=SupabaseTableSource(
            db,
            "director_collaboration_attempt_receipts",
            "attempt_id,workspace_id,run_id,stage_key,request_fingerprint,state,result_payload,"
            "provider,model,provider_request_id,error_code,started_at,result_persisted_at,updated_at",
            "started_at",
            id_column="attempt_id",
        ),
        repositories=BrainRepositories(),
    )


# ── auth + workspace isolation ──────────────────────────────────────────


def test_authentication_is_mandatory():
    app = _app(lambda workspace_id: IntelligenceBrainReadModel(workspace_id))
    client = TestClient(app)
    response = client.get("/api/v1/intelligence/brain/overview")
    assert response.status_code == 401


def test_workspace_scope_ignores_client_hint_for_tenant_principal():
    seen = []

    def factory(workspace_id):
        seen.append(workspace_id)
        return IntelligenceBrainReadModel(workspace_id)

    client = TestClient(_app(factory, _ctx("ws-a")))
    response = client.get(
        "/api/v1/intelligence/brain/overview", params={"workspace_id": "ws-b"}
    )
    assert response.status_code == 200
    assert response.json()["workspace_id"] == "ws-a"
    assert seen == ["ws-a"]


def test_species_principal_may_select_an_authorised_workspace():
    seen = []

    def factory(workspace_id):
        seen.append(workspace_id)
        return IntelligenceBrainReadModel(workspace_id)

    client = TestClient(_app(factory, _ctx("species", species=True)))
    response = client.get(
        "/api/v1/intelligence/brain/overview", params={"workspace_id": "ws-b"}
    )
    assert response.status_code == 200
    assert response.json()["workspace_id"] == "ws-b"
    assert seen == ["ws-b"]


def test_missing_workspace_is_denied():
    client = TestClient(_app(lambda workspace_id: IntelligenceBrainReadModel(workspace_id), _ctx("")))
    response = client.get("/api/v1/intelligence/brain/overview")
    assert response.status_code == 403


# ── response contract ───────────────────────────────────────────────────


def test_overview_is_advisory_and_no_store():
    client = TestClient(_app(lambda workspace_id: IntelligenceBrainReadModel(workspace_id), _ctx()))
    response = client.get("/api/v1/intelligence/brain/overview")
    assert response.status_code == 200
    body = response.json()
    assert body["advisory_only"] is True
    assert body["execution_authority"] == "none"
    assert body["sources"]["evidence_graph"]["state"] == STATE_UNAVAILABLE
    assert "evidence_graph_not_configured" in body["unknowns"]
    assert response.headers["cache-control"] == "no-store"
    assert "Authorization" in response.headers["vary"]


def test_receipts_route_preserves_truthful_fields_and_redacts():
    model = _model_with_attempts()
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    response = client.get("/api/v1/intelligence/brain/receipts", params={"limit": 10})
    assert response.status_code == 200
    body = response.json()
    item = body["items"][0]
    assert item["provider"] == "provider-a"
    assert item["model"] == "model-a"
    assert item["status"] == "succeeded"
    assert item["fallback_attempts"] == 1
    assert item["latency_ms"] == 42.5
    assert item["usage"]["total_tokens"] == 9
    assert item["payload"]["text"].startswith("[redacted")
    assert body["advisory_only"] is True
    assert body["execution_authority"] == "none"


def test_receipts_route_rejects_invalid_filters():
    model = _model_with_attempts()
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    assert (
        client.get(
            "/api/v1/intelligence/brain/receipts", params={"source": "unknown-source"}
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/intelligence/brain/receipts", params={"limit": 200, "offset": 1}
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/intelligence/brain/receipts", params={"limit": 201}
        ).status_code
        == 422
    )


def test_activity_route_validates_kind_and_paginates():
    model = IntelligenceBrainReadModel("ws-a")
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    ok = client.get("/api/v1/intelligence/brain/activity", params={"limit": 5, "offset": 0})
    assert ok.status_code == 200
    assert ok.json()["page"]["total"] is None
    assert ok.json()["source"]["state"] == STATE_UNAVAILABLE

    bad_kind = client.get("/api/v1/intelligence/brain/activity", params={"kind": "neuron"})
    assert bad_kind.status_code == 400

    bad_limit = client.get("/api/v1/intelligence/brain/activity", params={"limit": 0})
    assert bad_limit.status_code == 422


def test_missing_decision_and_node_return_404():
    model = _model_with_attempts()
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    assert client.get("/api/v1/intelligence/brain/decisions/missing").status_code == 404
    # Evidence graph is not configured in this model: the source is unavailable.
    assert client.get("/api/v1/intelligence/brain/activity/node-1").status_code == 503


def test_source_failure_is_reported_as_503_not_fabricated():
    def broken_factory(_workspace_id):
        raise RuntimeError("store_unreachable")

    client = TestClient(_app(broken_factory, _ctx()))
    response = client.get("/api/v1/intelligence/brain/overview")
    assert response.status_code == 503
    assert "intelligence_brain_unavailable" in response.json()["detail"]


def test_cognition_route_projects_workforce_events():
    model = _model_with_attempts()
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    response = client.get("/api/v1/intelligence/brain/cognition", params={"limit": 10})
    assert response.status_code == 200
    body = response.json()
    assert body["advisory_only"] is True
    assert body["source"]["state"] == "EMPTY"
    assert body["items"] == []

    invalid = client.get(
        "/api/v1/intelligence/brain/cognition", params={"source": "unknown"}
    )
    assert invalid.status_code == 422


def test_decisions_route_defaults_to_governance_and_supports_director():
    model = _model_with_attempts()
    client = TestClient(_app(lambda workspace_id: model, _ctx()))
    governance = client.get("/api/v1/intelligence/brain/decisions")
    assert governance.status_code == 200
    # The response echoes the canonical persisted source key for the
    # governance_decisions alias.
    assert governance.json()["filters"]["source"] == "council_decisions"
    assert [item["id"] for item in governance.json()["items"]] == ["governance-1"]

    director = client.get(
        "/api/v1/intelligence/brain/decisions", params={"source": "director_decisions"}
    )
    assert director.status_code == 200
    assert director.json()["source"]["state"] == "EMPTY"

    invalid_filter = client.get(
        "/api/v1/intelligence/brain/decisions",
        params={"source": "director_decisions", "action_name": "publish_post"},
    )
    assert invalid_filter.status_code == 400


def test_contract_endpoint_is_static_and_read_only():
    client = TestClient(_app(lambda workspace_id: IntelligenceBrainReadModel(workspace_id), _ctx()))
    response = client.get("/api/v1/intelligence/brain/contract")
    assert response.status_code == 200
    body = response.json()
    assert body["read_only"] is True
    assert body["advisory_only"] is True
    assert body["execution_authority"] == "none"
    assert all(endpoint.startswith("GET ") for endpoint in body["endpoints"])
