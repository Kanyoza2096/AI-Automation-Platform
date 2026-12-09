from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app


HEADERS = {"Authorization": "Bearer valid-user-session"}


class FakeQuery:
    def __init__(self, rows):
        self.rows = list(rows)
        self.filters = {}
        self.limit_value = None
        self.range_value = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, name, value):
        self.filters[name] = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def range(self, start, end):
        self.range_value = (start, end)
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ]
        if self.range_value:
            start, end = self.range_value
            rows = rows[start:end + 1]
        if self.limit_value is not None:
            rows = rows[:self.limit_value]
        return SimpleNamespace(data=rows)


class FakeSupabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "director_scheduled_mission_proposals"
        return FakeQuery(self.rows)


def _build_app(monkeypatch, workspace_id="workspace-a"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    director.store.supabase = FakeSupabase([{
        "proposal_id": "sched_prop_123",
        "request_id": "request-123",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "review_required",
        "payload": {
            "advisory_only": True,
            "authority": "none",
            "mission_admitted": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
        },
        "created_at": "2026-12-09T12:00:00+00:00",
        "updated_at": "2026-12-09T12:00:00+00:00",
    }])
    app = create_app(director)

    @app.middleware("http")
    async def canonical_workspace_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=workspace_id,
            principal_id="trusted-human-1",
            principal_type="human",
            auth_method="supabase_jwt",
            role="owner",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def test_scheduled_proposal_list_is_filtered_to_authenticated_workspace(monkeypatch):
    client = TestClient(_build_app(monkeypatch))
    response = client.get("/scheduled-mission-proposals?limit=10", headers=HEADERS)

    assert response.status_code == 200
    payload = response.json()
    assert payload["workspace_id"] == "workspace-a"
    assert len(payload["proposals"]) == 1
    assert payload["proposals"][0]["proposal_id"] == "sched_prop_123"
    assert payload["admission_required"] is True
    assert payload["external_action_authority_granted"] is False


def test_scheduled_proposal_detail_cannot_cross_workspace_boundary(monkeypatch):
    client = TestClient(_build_app(monkeypatch, workspace_id="workspace-b"))
    response = client.get(
        "/scheduled-mission-proposals/sched_prop_123",
        headers=HEADERS,
    )

    assert response.status_code == 404


def test_scheduled_proposal_read_requires_authenticated_workspace_identity(monkeypatch):
    app = _build_app(monkeypatch)

    @app.middleware("http")
    async def remove_workspace_identity(request, call_next):
        request.state.request_context.workspace_id = None
        return await call_next(request)

    response = TestClient(app).get(
        "/scheduled-mission-proposals",
        headers=HEADERS,
    )
    assert response.status_code == 403
