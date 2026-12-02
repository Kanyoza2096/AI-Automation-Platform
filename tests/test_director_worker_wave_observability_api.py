from types import SimpleNamespace

from fastapi.testclient import TestClient


def _app(monkeypatch, fake_store):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED", "1")
    from services.director import Director, create_app
    app = create_app(Director(supabase_client=None))
    async def load_snapshot(**kwargs):
        return SimpleNamespace(state_snapshot={})

    app.state.director_mission_runtime = SimpleNamespace(
        store=fake_store,
        load_snapshot=load_snapshot,
    )

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a", principal_id="trusted-operator",
            role="operator", species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


class FakeStore:
    def __init__(self, wave, stale=None):
        self.wave = wave
        self.stale = stale or []
        self.calls = []

    async def list_worker_waves(self, **kwargs):
        self.calls.append(("list", kwargs))
        return [self.wave]

    async def get_worker_wave(self, **kwargs):
        self.calls.append(("get", kwargs))
        if kwargs["wave_id"] == self.wave["wave_id"]:
            return self.wave
        return None

    async def assess_stale_worker_waves(self, **kwargs):
        self.calls.append(("assess", kwargs))
        return self.stale

    async def reconcile_worker_wave(self, **kwargs):
        self.calls.append(("reconcile", kwargs))
        return {
            "wave_id": kwargs["wave_id"], "status": "needs_reconciliation",
            "recovery": "outcome_unknown", "automatic_retry_permitted": False,
        }


def _wave():
    return {
        "wave_id": "wave-a",
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "status": "needs_reconciliation",
        "selected_agent_ids": ["agent-a"],
        "estimated_tokens": 1200,
        "result_summary": {"summary": "One advisory agent is held.", "completed_count": 0},
        "stop_reason": "timeout: raw exception detail should not leak",
        "idempotency_key": "secret-idempotency",
        "request_fingerprint": "secret-fingerprint",
        "agents": [{
            "agent_id": "agent-a", "task_id": "task-a", "engine_id": "research",
            "capability": "read_only", "status": "outcome_unknown", "estimated_tokens": 1200,
            "objective_sha256": "secret-hash", "input_sha256": "secret-hash",
            "attempt_id": "secret-attempt",
            "result_summary": {"summary": "Bounded advisory summary with Bearer abc123 and token=secret and https://example.test/?token=secret.", "evidence_refs": [{"id": "e-1", "type": "source", "url": "https://example.test/?token=secret"}, "https://example.test/?token=secret"]},
        }],
    }


def test_worker_wave_index_is_read_only_and_sanitized(monkeypatch):
    fake = FakeStore(_wave())
    client = TestClient(_app(monkeypatch, fake))
    response = client.get(
        "/missions/mission-a/orchestration/worker-waves",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["waves"][0]["wave_id"] == "wave-a"
    assert "idempotency_key" not in payload["waves"][0]
    assert "request_fingerprint" not in payload["waves"][0]
    assert payload["waves"][0]["stop_reason_code"] == "timeout"
    assert fake.calls[0][1]["workspace_id"] == "workspace-a"
    assert fake.calls[0][1]["mission_id"] == "mission-a"


def test_worker_wave_detail_hides_private_hashes_and_attempt_identity(monkeypatch):
    fake = FakeStore(_wave(), stale=[{"wave_id": "wave-a", "recovery_classification": "outcome_unknown"}])
    client = TestClient(_app(monkeypatch, fake))
    response = client.get(
        "/missions/mission-a/orchestration/worker-waves/wave-a",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    payload = response.json()["wave"]
    agent = payload["agents"][0]
    assert "abc123" not in agent["result_summary"]["summary"]
    assert "token=secret" not in agent["result_summary"]["summary"]
    assert "https://example.test" not in agent["result_summary"]["summary"]
    assert agent["result_summary"]["evidence_refs"] == [{"id": "e-1", "type": "source"}]
    assert "objective_sha256" not in agent
    assert "input_sha256" not in agent
    assert "attempt_id" not in agent
    assert "idempotency_key" not in payload
    assert payload["resource_limits"]["mission_agents_max"] == 8
    assert payload["recovery_assessment"]["classification"] == "outcome_unknown"
    assert payload["recovery_assessment"]["automatic_retry_permitted"] is False
    assert payload["external_action_authority_granted"] is False


def test_worker_wave_detail_hides_cross_scope_wave(monkeypatch):
    fake = FakeStore(_wave())
    client = TestClient(_app(monkeypatch, fake))
    response = client.get(
        "/missions/mission-a/orchestration/worker-waves/foreign-wave",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 404



def test_operator_reconciliation_is_workspace_scoped_and_never_retries_unknown_wave(monkeypatch):
    fake = FakeStore(
        _wave(),
        stale=[{
            "wave_id": "wave-a",
            "recovery_classification": "outcome_unknown",
            "automatic_retry_permitted": False,
        }],
    )
    client = TestClient(_app(monkeypatch, fake))
    response = client.post(
        "/missions/mission-a/orchestration/worker-waves/wave-a/reconcile",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["automatic_retry_permitted"] is False
    assert payload["adapter_execution_started"] is False
    assert payload["external_action_authority_granted"] is False
    assert payload["reconciliation"]["recovery"] == "outcome_unknown"
    assert [call[0] for call in fake.calls] == ["assess", "reconcile"]
    assert fake.calls[0][1] == {
        "workspace_id": "workspace-a", "mission_id": "mission-a", "limit": 100,
    }
    assert fake.calls[1][1] == {
        "workspace_id": "workspace-a", "mission_id": "mission-a", "wave_id": "wave-a",
    }


def test_operator_reconciliation_rejects_non_stale_wave_without_mutation(monkeypatch):
    fake = FakeStore(_wave(), stale=[])
    client = TestClient(_app(monkeypatch, fake))
    response = client.post(
        "/missions/mission-a/orchestration/worker-waves/wave-a/reconcile",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 409
    assert [call[0] for call in fake.calls] == ["assess"]


def test_worker_wave_observability_flag_defaults_closed(monkeypatch):
    fake = FakeStore(_wave())
    app = _app(monkeypatch, fake)
    monkeypatch.setenv("KDO_DIRECTOR_WORKER_WAVE_OBSERVABILITY_ENABLED", "0")
    response = TestClient(app).get(
        "/missions/mission-a/orchestration/worker-waves",
        headers={"Authorization": "Bearer valid-user-session"},
    )
    assert response.status_code == 404
    assert fake.calls == []
