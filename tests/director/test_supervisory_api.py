from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app


class FakePersistentSupervisorStore:
    def __init__(self, state=None):
        self.state = state
        self.loaded = []
        self.reconciled = []

    async def load_state(self, identity, **kwargs):
        self.loaded.append((identity, kwargs))
        return self.state

    async def reconcile_unknown_cycle(self, **kwargs):
        self.reconciled.append(kwargs)
        return {
            "cycle_id": kwargs["cycle_id"],
            "status": "failed",
            "version": kwargs["expected_version"] + 1,
            "replayed": False,
        }


def _app(monkeypatch, fake_store, *, workspace_id="ws-a", role="owner",
         species_privileges=False, platform_role=None, principal_id="human-123",
         auth_valid=True):
    monkeypatch.setenv("MASTER_API_TOKEN", "supervision-master-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "supervision-service-token")
    monkeypatch.setattr(
        "services.director.supervision.store.PersistentSupervisorStore",
        lambda _director_store: fake_store,
    )
    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def trusted_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=workspace_id,
            principal_id=principal_id,
            role=role,
            species_privileges=species_privileges,
            platform_role=platform_role,
        )
        request.state.auth_identity = SimpleNamespace(valid=auth_valid)
        return await call_next(request)

    return app


def test_supervisor_state_is_scoped_and_pagination_is_explicit(monkeypatch):
    fake = FakePersistentSupervisorStore({
        "aggregate": {"version": 4, "status": "outcome_unknown"},
        "transitions": [{"sequence_number": 1}],
        "transitions_page": {"offset": 5, "limit": 2, "has_more": True, "next_offset": 7},
        "receipts": [],
        "receipts_page": {"offset": 0, "limit": 3, "has_more": False, "next_offset": None},
    })
    client = TestClient(_app(monkeypatch, fake, workspace_id="ws-alpha", role="viewer"))

    response = client.get(
        "/supervision/state?transition_offset=5&transition_limit=2&receipt_limit=3",
        headers={"Authorization": "Bearer valid-session"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["scope_type"] == "workspace"
    assert payload["scope_id"] == "ws-alpha"
    assert payload["authority"] == "advisory"
    assert payload["grants_execution_authority"] is False
    assert payload["transitions_page"]["has_more"] is True
    identity, paging = fake.loaded[0]
    assert identity.scope.scope_id == "ws-alpha"
    assert paging == {
        "transition_offset": 5, "transition_limit": 2,
        "receipt_offset": 0, "receipt_limit": 3,
    }


def test_supervisor_state_requires_auth_and_bounded_pages(monkeypatch):
    fake = FakePersistentSupervisorStore()
    unauthenticated = TestClient(_app(monkeypatch, fake, auth_valid=False))
    assert unauthenticated.get("/supervision/state").status_code == 401

    # Exercise pagination validation through the token-auth fallback path;
    # this request intentionally has no workspace context.
    client = TestClient(_app(monkeypatch, fake, workspace_id=None))
    bad_page = client.get(
        "/supervision/state?receipt_limit=1000",
        headers={"Authorization": "Bearer supervision-master-token"},
    )
    assert bad_page.status_code == 400
    assert fake.loaded == []


def test_supervisor_state_returns_explicit_uninitialized_for_empty_partition(monkeypatch):
    fake = FakePersistentSupervisorStore(state=None)
    client = TestClient(_app(monkeypatch, fake, workspace_id="ws-empty"))

    response = client.get(
        "/supervision/state",
        headers={"Authorization": "Bearer valid-session"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "uninitialized",
        "supervisor_id": "director-ambient",
        "scope_type": "workspace",
        "scope_id": "ws-empty",
        "authority": "advisory",
        "grants_execution_authority": False,
    }


def test_workspace_viewer_cannot_reconcile_supervisor_cycle(monkeypatch):
    fake = FakePersistentSupervisorStore()
    client = TestClient(_app(monkeypatch, fake, workspace_id="ws-a", role="viewer"))

    response = client.post(
        "/supervision/cycles/cycle-a/reconcile",
        headers={"Authorization": "Bearer valid-session"},
        json={
            "expected_version": 2,
            "idempotency_key": "operator-decision-1",
            "evidence_refs": ["audit:cycle-a"],
            "reason_code": "confirmed_not_committed",
        },
    )

    assert response.status_code == 403
    assert fake.reconciled == []


def test_workspace_operator_reconciliation_uses_trusted_actor_and_workspace_scope(monkeypatch):
    fake = FakePersistentSupervisorStore()
    client = TestClient(_app(
        monkeypatch, fake, workspace_id="ws-owner", role="owner",
        principal_id="signed-human-owner",
    ))

    response = client.post(
        "/supervision/cycles/cycle-a/reconcile",
        headers={"Authorization": "Bearer valid-session"},
        json={
            "expected_version": 2,
            "idempotency_key": "operator-decision-1",
            "evidence_refs": ["audit:cycle-a", "review:case-42"],
            "reason_code": "confirmed_not_committed",
            "actor_id": "forged-client-actor",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["authority"] == "advisory"
    assert payload["grants_execution_authority"] is False
    assert payload["provider_replay_performed"] is False
    request = fake.reconciled[0]
    assert request["identity"].scope.scope_id == "ws-owner"
    assert request["actor_id"] == "signed-human-owner"
    assert request["evidence_refs"] == ["audit:cycle-a", "review:case-42"]
    assert request["actor_id"] != "forged-client-actor"


def test_platform_supervisor_state_requires_platform_authority(monkeypatch):
    fake = FakePersistentSupervisorStore(state=None)
    app = _app(
        monkeypatch, fake, workspace_id=None, role="admin",
        species_privileges=True, platform_role="super_admin",
        principal_id="platform-human",
    )
    client = TestClient(app)

    response = client.get(
        "/supervision/state",
        headers={"Authorization": "Bearer supervision-master-token"},
    )

    assert response.status_code == 200
    assert response.json()["scope_type"] == "platform"
    assert response.json()["scope_id"] == "platform"
    assert response.json()["supervisor_id"] == "director-platform-supervisor"
    assert fake.loaded[0][0].scope.scope_id == "platform"
    assert fake.loaded[0][0].supervisor_id == "director-platform-supervisor"


def test_platform_reconciliation_requires_human_platform_actor(monkeypatch):
    fake = FakePersistentSupervisorStore()
    app = _app(
        monkeypatch, fake, workspace_id=None, role="admin",
        species_privileges=True, platform_role="super_admin",
        principal_id=None,
    )
    client = TestClient(app)

    response = client.post(
        "/supervision/cycles/cycle-a/reconcile",
        headers={"Authorization": "Bearer supervision-master-token"},
        json={
            "expected_version": 2,
            "idempotency_key": "platform-decision-1",
            "evidence_refs": ["audit:platform-cycle"],
            "reason_code": "confirmed_not_committed",
        },
    )

    assert response.status_code == 403
    assert fake.reconciled == []
