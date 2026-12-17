"""Focused tests for the Stage 1 read-only inspection gateway."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.inspection_routes as inspection_routes
from core.inspection_context import (
    InspectionRequestContext,
    clear_inspection_context,
    get_inspection_context,
    is_inspection_request,
    set_inspection_context,
)
from core.rate_limiter import RateLimiter
from core.request_context import (
    RequestContext,
    clear_request_context,
    get_request_context,
    set_request_context,
)
from core.species_auth import AuthIdentity, SpeciesAuth
from core.workspace_context import (
    clear_workspace_context,
    get_workspace_context,
    set_workspace_context,
)
from middleware.request_context_middleware import RequestContextMiddleware
from routes.inspection_routes import router
from service_container import ServiceContainer
from services.workspace_inspection_read_model import COLLECTIONS, redact


# ── durable-store fake (exercises the real SupabaseTableSource adapter) ───


class _FakeQuery:
    def __init__(self, rows: list[dict], table: str, record=None):
        self._rows = rows
        self.table = table
        self._record = record
        self._filters: list[tuple[str, object]] = []
        self._columns: str = "*"
        self._order: str | None = None
        self._desc = False
        self._range: tuple[int, int] | None = None

    def select(self, columns: str, count: str | None = None):
        self._columns = columns
        return self

    def eq(self, key: str, value):
        self._filters.append((key, value))
        return self

    def gte(self, key: str, value):
        self._filters.append((key, value))
        return self

    def lte(self, key: str, value):
        self._filters.append((key, value))
        return self

    def order(self, column: str, desc: bool = False):
        self._order = column
        self._desc = desc
        return self

    def range(self, start: int, end: int):
        self._range = (start, end)
        return self

    def execute(self):
        if self._record:
            self._record(
                {
                    "table": self.table,
                    "filters": list(self._filters),
                    "columns": self._columns,
                    "range": self._range,
                }
            )
        rows = [
            row
            for row in self._rows
            if all(row.get(key) == value for key, value in self._filters)
        ]
        if self._order:
            rows = sorted(
                rows,
                key=lambda row: row.get(self._order) or "",
                reverse=self._desc,
            )
        total = len(rows)
        if self._range:
            start, end = self._range
            rows = rows[start:end + 1]
        if self._columns != "*":
            columns = [column.strip() for column in self._columns.split(",")]
            rows = [{column: row.get(column) for column in columns} for row in rows]
        return SimpleNamespace(data=rows, count=total)


class _FakeDb:
    def __init__(self, tables: dict[str, list[dict]]):
        self.tables = tables
        self.tables_requested: list[str] = []
        self.query_log: list[dict] = []

    def table(self, name: str):
        self.tables_requested.append(name)
        return _FakeQuery(
            self.tables.get(name, []),
            name,
            record=self.query_log.append,
        )


class _FakeSharedRedis:
    """Minimal shared-Redis transport for the canonical RateLimiter."""

    def __init__(self, *, available: bool = True, fail: bool = False):
        self.config = SimpleNamespace(enabled=True)
        self.mode = "upstash"
        self._available = available
        self.fail = fail
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, int]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    def incr_with_expiry(self, key: str, seconds: int) -> int:
        self.calls.append((key, seconds))
        if self.fail:
            raise RuntimeError("redis transport failed")
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


DECISION_ROWS = [
    {
        "decision_id": "d1",
        "workspace_id": "ws-a",
        "source": "council",
        "action_name": "publish",
        "approved": True,
        "correlation_id": "corr-1",
        "risk_level": "low",
        "reason": "approved",
        "votes": [],
        "metadata": {},
        "outcome": None,
        "outcome_at": None,
        "outcome_score": None,
        "outcome_source": None,
        "platform_post_id": None,
        "created_at": "2026-01-01T00:00:00Z",
    },
    {
        "decision_id": "d2",
        "workspace_id": "ws-a",
        "source": "council",
        "action_name": "publish",
        "approved": True,
        "correlation_id": "corr-2",
        "risk_level": "low",
        "reason": "approved",
        "votes": [],
        "metadata": {},
        "outcome": None,
        "outcome_at": None,
        "outcome_score": None,
        "outcome_source": None,
        "platform_post_id": None,
        "created_at": "2026-01-02T00:00:00Z",
    },
    {
        "decision_id": "d3",
        "workspace_id": "ws-a",
        "source": "council",
        "action_name": "publish",
        "approved": True,
        "correlation_id": "corr-3",
        "risk_level": "high",
        "reason": "call +1 415-555-2671 or owner@example.com; Bearer abc.def.ghi",
        "votes": [
            {
                "actor": "alice",
                "token": "vote-secret",
                "phone": "+1 415 555 2671",
            }
        ],
        "metadata": {
            "api_key": "super-secret",
            "contact_email": "owner@example.com",
            "note": "Bearer abc.def.ghi",
            "phone": "+1 415-555-2671",
        },
        "outcome": "approved after call +1 415-555-2671",
        "outcome_at": None,
        "outcome_score": None,
        "outcome_source": None,
        "platform_post_id": None,
        "created_at": "2026-01-03T00:00:00Z",
    },
    {
        "decision_id": "other-workspace",
        "workspace_id": "ws-b",
        "source": "council",
        "action_name": "publish",
        "approved": True,
        "correlation_id": "corr-x",
        "risk_level": "low",
        "reason": "other-workspace-marker",
        "votes": [],
        "metadata": {},
        "outcome": None,
        "outcome_at": None,
        "outcome_score": None,
        "outcome_source": None,
        "platform_post_id": None,
        "created_at": "2026-01-04T00:00:00Z",
    },
]


@pytest.fixture
def fake_auth(monkeypatch):
    def fake_validate(
        self,
        *,
        bearer_token: str = "",
        api_key_header: str = "",
        supabase_client=None,
        key_store=None,
        requested_workspace_id=None,
    ):
        token = (bearer_token or api_key_header or "").strip()
        if token == "user-a-token":
            return AuthIdentity(
                valid=True,
                method="supabase_jwt",
                workspace_id="ws-a",
                role="viewer",
                user_id="user-a",
                permissions=["read"],
            )
        if token == "user-b-token":
            return AuthIdentity(
                valid=True,
                method="supabase_jwt",
                workspace_id="ws-b",
                role="viewer",
                user_id="user-b",
                permissions=["read"],
            )
        if token == "species-token":
            return AuthIdentity(
                valid=True,
                method="master",
                workspace_id=None,
                role="species",
                user_id="species",
                permissions=["species"],
                is_species=True,
            )
        return AuthIdentity(valid=False, error="Invalid credentials")

    monkeypatch.setattr(SpeciesAuth, "validate", fake_validate)


def _build_app(*, limiter: bool = True, shared_redis=None) -> FastAPI:
    app = FastAPI()
    app.state.boot_completed = True
    container = ServiceContainer()
    if limiter:
        redis = shared_redis if shared_redis is not None else _FakeSharedRedis()
        container.register_instance(RateLimiter, RateLimiter(redis=redis))
    app.state.container = container
    app.add_middleware(RequestContextMiddleware)
    app.include_router(router)

    @app.get("/api/v1/other")
    async def other():
        return {"ok": True}

    return app


def _client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _headers(token: str = "user-a-token", correlation: str = "corr-test") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Correlation-ID": correlation,
    }


@pytest.fixture
def organism_spy(monkeypatch):
    from core.organism import organism_registry

    calls: list[str] = []

    async def fake_ensure_started(workspace_id: str, **kwargs):
        calls.append(workspace_id)
        return object()

    monkeypatch.setattr(organism_registry, "ensure_started", fake_ensure_started)
    return calls


# --- middleware lifecycle ---


def test_authenticated_inspection_get_does_not_start_organism(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 200
    assert organism_spy == []


def test_non_inspection_authenticated_request_still_starts_organism(
    fake_auth, organism_spy
):
    with _client(_build_app()) as client:
        response = client.get("/api/v1/other", headers=_headers())
    assert response.status_code == 200
    assert organism_spy == ["ws-a"]


def test_post_to_inspection_path_is_not_treated_as_inspection_and_is_rejected(
    fake_auth, organism_spy
):
    with _client(_build_app()) as client:
        response = client.post(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 405
    assert organism_spy == ["ws-a"]


# --- authentication / tenancy ---


def test_unauthenticated_inspection_get_is_rejected(fake_auth, organism_spy):
    with _client(_build_app()) as client:
        response = client.get("/api/v1/inspection/workspace/ws-a/decisions")
    assert response.status_code == 401
    assert organism_spy == []


def test_inspection_workspace_mismatch_is_rejected(fake_auth, organism_spy, monkeypatch):
    db = _FakeDb({"decisions": DECISION_ROWS})
    monkeypatch.setattr(inspection_routes, "_db", lambda: db)
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-b/decisions",
            headers=_headers(),
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "inspection_workspace_mismatch"
    assert db.tables_requested == []


def test_inspection_platform_scope_is_not_exposed(fake_auth, organism_spy):
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/platform/decisions",
            headers=_headers("species-token"),
        )
    assert response.status_code == 403
    assert response.json()["detail"] == "inspection_platform_scope_not_exposed"


def test_client_workspace_header_cannot_select_another_tenant(
    fake_auth, organism_spy, monkeypatch
):
    db = _FakeDb({"decisions": DECISION_ROWS})
    monkeypatch.setattr(inspection_routes, "_db", lambda: db)
    headers = {**_headers(), "X-Workspace-ID": "ws-b"}
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=headers,
        )
    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_id"] == "ws-a"
    assert "other-workspace-marker" not in response.text


# --- response contract ---


def test_inspection_response_is_bounded_no_store_and_redacted(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions?limit=2&offset=0",
            headers=_headers(correlation="corr-bounded"),
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    vary = response.headers["vary"]
    assert "Authorization" in vary
    assert "Cookie" in vary
    assert response.headers["x-correlation-id"] == "corr-bounded"

    payload = response.json()
    assert payload["workspace_id"] == "ws-a"
    assert payload["collection"] == "decisions"
    assert payload["correlation_id"] == "corr-bounded"
    assert payload["request_id"] == "corr-bounded"
    assert payload["observed_at"]
    assert payload["source"]["table"] == "decisions"
    assert payload["source"]["tenant_scope"] == "workspace_id"
    assert payload["source"]["read_only"] is True
    assert payload["pagination"] == {
        "limit": 2,
        "offset": 0,
        "returned": 2,
        "total": 3,
        "next_offset": 2,
    }
    assert payload["coverage"]["complete"] is False
    assert payload["authority"] == {
        "read_only": True,
        "action_authority_granted": False,
        "mutation_allowed": False,
        "execution_allowed": False,
    }

    assert [item["decision_id"] for item in payload["items"]] == ["d3", "d2"]
    latest = payload["items"][0]
    # Unclassified free text and opaque JSON are excluded at projection time.
    assert "reason" not in latest
    assert "votes" not in latest
    assert "metadata" not in latest
    assert "outcome" not in latest
    assert "platform_post_id" not in latest

    assert "super-secret" not in response.text
    assert "owner@example.com" not in response.text
    assert "vote-secret" not in response.text
    assert "abc.def.ghi" not in response.text
    assert "415-555-2671" not in response.text
    assert "415 555 2671" not in response.text


def test_inspection_second_page_is_bounded(fake_auth, organism_spy, monkeypatch):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions?limit=2&offset=2",
            headers=_headers(),
        )
    assert response.status_code == 200
    pagination = response.json()["pagination"]
    assert pagination["returned"] == 1
    assert pagination["total"] == 3
    assert pagination["next_offset"] is None


def test_inspection_sources_lists_bounded_allowlist(fake_auth, organism_spy):
    with _client(_build_app()) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/sources",
            headers=_headers(),
        )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["stage"] == "stage1_read_only"
    assert {item["name"] for item in payload["collections"]} == {
        "decisions",
        "executions",
        "action-intents",
        "agents",
        "runs",
    }
    assert all(item["durable"] and item["tenant_scoped"] for item in payload["collections"])


def test_inspection_routes_are_get_only():
    for route in router.routes:
        assert route.methods == {"GET"}, route.path


def test_inspection_module_has_no_execution_or_mutation_hooks():
    source = Path(inspection_routes.__file__).read_text()
    for forbidden in (
        "ensure_started",
        "organism_registry",
        "drain_once",
        "claim_action_outbox",
        "begin_external_execution",
        "complete_external_execution",
        "publish_outbox",
        "spawn",
        "dispatch",
        "admission",
    ):
        assert forbidden not in source


def test_is_inspection_request_is_get_only_and_namespaced():
    def request(method: str, path: str):
        return SimpleNamespace(method=method, url=SimpleNamespace(path=path))

    assert is_inspection_request(
        request("GET", "/api/v1/inspection/workspace/ws-a/decisions")
    )
    assert not is_inspection_request(
        request("POST", "/api/v1/inspection/workspace/ws-a/decisions")
    )
    assert not is_inspection_request(request("GET", "/api/v1/command-center/read-model"))
    assert not is_inspection_request(request("GET", "/api/v1/inspection"))


# --- rate limiting is fail-closed on a shared backend ---


def test_inspection_rate_limit_fails_closed_without_limiter(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    with _client(_build_app(limiter=False)) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 503
    assert response.json()["detail"] == "inspection_unavailable:rate_limiter_unavailable"


def test_inspection_rate_limit_fails_closed_without_shared_redis(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    # Replace the default ready fake with a local-fallback-only limiter to
    # prove the process-local window is not accepted.
    app = _build_app(limiter=True, shared_redis=None)
    app.state.container.register_instance(RateLimiter, RateLimiter(redis=None))
    with _client(app) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 503
    assert response.json()["detail"] == "inspection_unavailable:shared_rate_limiter_unavailable"


def test_inspection_rate_limit_fails_closed_when_redis_unavailable(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    redis = _FakeSharedRedis(available=False)
    with _client(_build_app(shared_redis=redis)) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 503
    assert response.json()["detail"] == "inspection_unavailable:shared_rate_limiter_unavailable"
    assert redis.calls == []


def test_inspection_rate_limit_fails_closed_when_redis_errors(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    redis = _FakeSharedRedis(fail=True)
    with _client(_build_app(shared_redis=redis)) as client:
        response = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert response.status_code == 503
    assert response.json()["detail"] == "inspection_unavailable:shared_rate_limiter_unavailable"


def test_inspection_rate_limit_uses_shared_redis_and_returns_429(
    fake_auth, organism_spy, monkeypatch
):
    monkeypatch.setattr(inspection_routes, "_db", lambda: _FakeDb({"decisions": DECISION_ROWS}))
    monkeypatch.setattr(inspection_routes, "INSPECTION_READS_PER_MINUTE", 1)
    redis = _FakeSharedRedis()
    with _client(_build_app(shared_redis=redis)) as client:
        first = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
        second = client.get(
            "/api/v1/inspection/workspace/ws-a/decisions",
            headers=_headers(),
        )
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["detail"] == "inspection_rate_limited"
    assert second.headers["retry-after"] == "60"
    assert redis.calls == [
        ("ratelimit:inspection:read:user-a:ws-a", 60),
        ("ratelimit:inspection:read:user-a:ws-a", 60),
    ]


# --- query-time workspace scoping ---

FORBIDDEN_PROJECTION_COLUMNS = frozenset(
    {
        "reason",
        "votes",
        "metadata",
        "outcome",
        "parameters",
        "output",
        "error",
        "evidence",
        "objective",
        "last_error",
        "purpose",
        "declared_capabilities",
        "trigger",
        "disposition",
        "provider_request_id",
        "provider_object_id",
        "platform_post_id",
        "identity_fingerprint",
        "event_json",
        "result_summary_json",
        "idempotency_key",
    }
)


@pytest.mark.parametrize("name", list(COLLECTIONS))
def test_every_collection_filters_workspace_at_query_time(
    name, fake_auth, organism_spy, monkeypatch
):
    collection = COLLECTIONS[name]
    db = _FakeDb({collection.table: []})
    monkeypatch.setattr(inspection_routes, "_db", lambda: db)
    with _client(_build_app()) as client:
        response = client.get(
            f"/api/v1/inspection/workspace/ws-a/{name}",
            headers=_headers(),
        )
    assert response.status_code == 200
    assert len(db.query_log) == 1
    query = db.query_log[0]
    assert query["table"] == collection.table
    assert ("workspace_id", "ws-a") in query["filters"]
    assert query["range"] is not None


def test_collection_projection_excludes_unclassified_free_text_and_opaque_json():
    for collection in COLLECTIONS.values():
        configured = {column.strip() for column in collection.columns.split(",")}
        assert configured.isdisjoint(FORBIDDEN_PROJECTION_COLUMNS), collection.name
        assert "workspace_id" not in configured, collection.name


def test_inspection_endpoints_do_not_expose_forbidden_columns(
    fake_auth, organism_spy, monkeypatch
):
    marker = "PII-MARKER +1 415-555-2671 owner@example.com Bearer abc.def.ghi"
    rows_by_table: dict[str, list[dict]] = {}
    for collection in COLLECTIONS.values():
        row = {column.strip(): "value" for column in collection.columns.split(",")}
        row["workspace_id"] = "ws-a"
        row[collection.id_column] = f"{collection.name}-1"
        row[collection.order_column] = "2026-01-01T00:00:00Z"
        for forbidden in FORBIDDEN_PROJECTION_COLUMNS:
            row[forbidden] = marker
        rows_by_table[collection.table] = [row]

    db = _FakeDb(rows_by_table)
    monkeypatch.setattr(inspection_routes, "_db", lambda: db)
    with _client(_build_app()) as client:
        for name in COLLECTIONS:
            response = client.get(
                f"/api/v1/inspection/workspace/ws-a/{name}",
                headers=_headers(),
            )
            assert response.status_code == 200
            assert marker not in response.text
            assert "415-555-2671" not in response.text
            item = response.json()["items"][0]
            assert set(item).isdisjoint(FORBIDDEN_PROJECTION_COLUMNS)


# --- redaction boundary ---


def test_redact_masks_phone_and_credentials_in_free_text_and_nested():
    payload = {
        "note": "call +1 415-555-2671 or (415) 555-2671",
        "email": "owner@example.com",
        "auth": {"api_key": "super-secret", "nested": {"token": "abc"}},
        "contact": {"phone": "+1 415 555 2671", "address": "1 Main St"},
        "safe_count": 3,
    }
    out = redact(payload)

    assert out["note"] == "call [redacted:phone] or [redacted:phone]"
    assert out["email"].startswith("[redacted")
    assert out["auth"]["api_key"].startswith("[redacted")
    assert out["auth"]["nested"]["token"].startswith("[redacted")
    assert out["contact"]["phone"].startswith("[redacted")
    assert out["contact"]["address"].startswith("[redacted")
    assert out["safe_count"] == 3

    serialized = json.dumps(out)
    assert "415" not in serialized
    assert "super-secret" not in serialized
    assert "owner@example.com" not in serialized


# --- context vars use token reset, not clear-to-None ---


def test_request_context_token_restores_outer_context():
    outer = RequestContext(principal_id="outer", workspace_id="ws-outer")
    inner = RequestContext(principal_id="inner", workspace_id="ws-inner")
    clear_request_context()
    outer_token = set_request_context(outer)
    try:
        inner_token = set_request_context(inner)
        assert get_request_context() == inner
        clear_request_context(inner_token)
        assert get_request_context() == outer
    finally:
        clear_request_context(outer_token)
    assert get_request_context() is None


def test_workspace_context_token_restores_outer_context():
    clear_workspace_context()
    outer_token = set_workspace_context("ws-outer")
    try:
        inner_token = set_workspace_context("ws-inner")
        assert get_workspace_context().workspace_id == "ws-inner"
        clear_workspace_context(inner_token)
        assert get_workspace_context().workspace_id == "ws-outer"
    finally:
        clear_workspace_context(outer_token)
    with pytest.raises(PermissionError):
        get_workspace_context()


def test_inspection_context_token_restores_outer_context():
    clear_inspection_context()
    outer = InspectionRequestContext(
        path="/outer",
        method="GET",
        workspace_id="ws-outer",
        principal_id="outer",
        correlation_id="corr-outer",
    )
    inner = InspectionRequestContext(
        path="/inner",
        method="GET",
        workspace_id="ws-inner",
        principal_id="inner",
        correlation_id="corr-inner",
    )
    outer_token = set_inspection_context(outer)
    try:
        inner_token = set_inspection_context(inner)
        assert get_inspection_context() == inner
        clear_inspection_context(inner_token)
        assert get_inspection_context() == outer
    finally:
        clear_inspection_context(outer_token)
    assert get_inspection_context() is None


def test_reset_context_tokens_restores_in_reverse_order():
    from middleware.request_context_middleware import _reset_context_tokens

    first = RequestContext(principal_id="first", workspace_id="ws-first")
    second = RequestContext(principal_id="second", workspace_id="ws-second")
    clear_request_context()
    tokens = []
    for ctx in (first, second):
        tokens.append((clear_request_context, set_request_context(ctx)))
    _reset_context_tokens(tokens)
    assert get_request_context() is None
