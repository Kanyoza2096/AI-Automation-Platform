from types import SimpleNamespace

from fastapi.testclient import TestClient


def _app(monkeypatch, runtime, *, role="operator", enabled="1"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("KDO_DIRECTOR_WORKER_WAVE_RECONCILIATION_ENABLED", enabled)
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    app.state.director_mission_runtime = runtime

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="workspace-a",
            principal_id="trusted-operator",
            role=role,
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return TestClient(app)


class FakeRuntime:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def reconcile_worker_wave(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def _result(recovery="outcome_unknown"):
    status = "needs_reconciliation" if recovery == "outcome_unknown" else "failed"
    return {
        "wave_id": "wave-a",
        "event_id": "event-123",
        "status": status,
        "recovery": recovery,
        "counts": {
            "total": 1,
            "completed": 0,
            "failed": 0,
            "reserved": 0 if recovery == "outcome_unknown" else 1,
            "dispatching": 1 if recovery == "outcome_unknown" else 0,
            "running": 0,
            "outcome_unknown": 0,
        },
        "mission_version": 5,
        "replayed": False,
        "automatic_retry_permitted": False,
    }


class FakeBatchRuntime:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def reconcile_stale_worker_waves(self, **kwargs):
        self.calls.append(kwargs)
        return self.result


def _batch_result():
    return {
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "scanned": 2,
        "attempted": 2,
        "closed": 1,
        "held": 1,
        "failed": 0,
        "waves": [
            {
                "wave_id": "wave-closed",
                "status": "failed",
                "recovery": "not_dispatched_closed",
                "event_id": "event-closed",
                "operator_review_required": False,
            },
            {
                "wave_id": "wave-held",
                "status": "needs_reconciliation",
                "recovery": "outcome_unknown",
                "event_id": "event-held",
                "operator_review_required": True,
            },
        ],
    }



def _request(client):
    return client.post(
        "/missions/mission-a/orchestration/worker-waves/wave-a/reconcile",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "reason": "The claim may have reached an adapter; keep the wave held.",
            "idempotency_key": "operator-review-123",
            "correlation_id": "corr-review-123",
        },
    )


def test_worker_wave_reconciliation_is_operator_scoped_and_audited(monkeypatch):
    runtime = FakeRuntime(_result("outcome_unknown"))
    response = _request(_app(monkeypatch, runtime))

    assert response.status_code == 200
    payload = response.json()
    assert payload["recovery"] == "outcome_unknown"
    assert payload["event_id"] == "event-123"
    assert payload["operator_review_required"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_changed"] is False
    assert payload["external_action_authority_granted"] is False
    assert runtime.calls == [{
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "wave_id": "wave-a",
        "operator_id": "trusted-operator",
        "reason": "The claim may have reached an adapter; keep the wave held.",
        "idempotency_key": "operator-review-123",
        "correlation_id": "corr-review-123",
    }]


def test_worker_wave_reconciliation_rejects_viewer_and_does_not_call_runtime(monkeypatch):
    runtime = FakeRuntime(_result())
    response = _request(_app(monkeypatch, runtime, role="viewer"))

    assert response.status_code == 403
    assert runtime.calls == []


def test_worker_wave_reconciliation_feature_flag_defaults_closed(monkeypatch):
    runtime = FakeRuntime(_result())
    response = _request(_app(monkeypatch, runtime, enabled="0"))

    assert response.status_code == 404
    assert runtime.calls == []


def test_worker_wave_reconciliation_requires_expired_lease(monkeypatch):
    runtime = FakeRuntime({
        "wave_id": "wave-a",
        "status": "running",
        "recovery": "lease_not_expired",
        "automatic_retry_permitted": False,
    })
    response = _request(_app(monkeypatch, runtime))

    assert response.status_code == 409
    assert runtime.calls


def test_worker_wave_reconciliation_records_safe_close_without_retry(monkeypatch):
    runtime = FakeRuntime(_result("not_dispatched_closed"))
    response = _request(_app(monkeypatch, runtime))

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["recovery"] == "not_dispatched_closed"
    assert payload["operator_review_required"] is False
    assert payload["automatic_retry_permitted"] is False


def _batch_request(client, *, max_waves=5):
    return client.post(
        "/missions/mission-a/orchestration/worker-waves/reconcile-stale",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "reason": "Review all expired waves and hold uncertain outcomes.",
            "idempotency_key": "operator-batch-review-123",
            "correlation_id": "corr-batch-review-123",
            "max_waves": max_waves,
        },
    )


def test_stale_worker_wave_batch_is_operator_scoped_and_audited(monkeypatch):
    runtime = FakeBatchRuntime(_batch_result())
    response = _batch_request(_app(monkeypatch, runtime))

    assert response.status_code == 200
    payload = response.json()
    assert payload["scanned"] == 2
    assert payload["closed"] == 1
    assert payload["held"] == 1
    assert payload["operator_review_required"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_changed"] is False
    assert runtime.calls == [{
        "mission_id": "mission-a",
        "workspace_id": "workspace-a",
        "operator_id": "trusted-operator",
        "reason": "Review all expired waves and hold uncertain outcomes.",
        "idempotency_key": "operator-batch-review-123",
        "correlation_id": "corr-batch-review-123",
        "max_waves": 5,
    }]


def test_stale_worker_wave_batch_rejects_viewer_and_does_not_call_runtime(monkeypatch):
    runtime = FakeBatchRuntime(_batch_result())
    response = _batch_request(_app(monkeypatch, runtime, role="viewer"))

    assert response.status_code == 403
    assert runtime.calls == []


def test_stale_worker_wave_batch_feature_flag_defaults_closed(monkeypatch):
    runtime = FakeBatchRuntime(_batch_result())
    response = _batch_request(_app(monkeypatch, runtime, enabled="0"))

    assert response.status_code == 404
    assert runtime.calls == []


def test_stale_worker_wave_batch_rejects_excessive_limit(monkeypatch):
    runtime = FakeBatchRuntime(_batch_result())
    response = _batch_request(_app(monkeypatch, runtime), max_waves=26)

    assert response.status_code == 422
    assert runtime.calls == []
