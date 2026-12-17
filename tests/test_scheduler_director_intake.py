from types import SimpleNamespace

import pytest

from core.event_consumer import EventConsumer
from services.director.scheduled_mission_requests import build_scheduled_mission_request


def _request():
    return build_scheduled_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        automation_job_id="job_a",
        job_id="pub_20261209_abcdef12",
        automation_job_idempotency_key="brand-a-2026-12-09-7-content",
        slot_date="2026-12-09",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )


def test_event_consumer_persists_valid_scheduled_request(monkeypatch):
    calls = []

    class FakeRpc:
        def execute(self):
            return SimpleNamespace(data={
                "received": True,
                "replayed": False,
                "request_id": _request()["request_id"],
                "status": "received",
            })

    class FakeSupabase:
        def rpc(self, name, args):
            calls.append((name, args))
            return FakeRpc()

    director = SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    async def fake_get_director():
        return director

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    processor_calls = []

    class FakeProposalProcessor:
        def __init__(self, *, director_store, supabase_client):
            assert director_store is director.store
            assert supabase_client is director.store.supabase

        async def process(self, request):
            processor_calls.append(dict(request))
            return True

    import services.director.scheduled_mission_processor as processor_module
    monkeypatch.setattr(
        processor_module,
        "ScheduledMissionProposalProcessor",
        FakeProposalProcessor,
    )

    request = _request()
    request["_nerve"] = {
        "workspace_id": request["workspace_id"],
        "brand_id": request["brand_id"],
        "correlation_id": request["correlation_id"],
        "event_name": "director.scheduled_content_mission.requested",
    }
    consumer = EventConsumer(supabase_client=FakeSupabase())
    assert consumer._handle_scheduled_content_mission_request(request) is True
    assert len(calls) == 1
    name, args = calls[0]
    assert name == "record_director_scheduled_mission_request"
    assert args["p_request"]["workspace_id"] == "workspace-a"
    assert "_nerve" not in args["p_request"]
    assert args["p_request"]["governance"]["external_actions_authorized"] is False
    assert processor_calls and processor_calls[0]["request_id"] == request["request_id"]


def test_event_consumer_does_not_persist_tampered_request(monkeypatch):
    class UnexpectedSupabase:
        def rpc(self, *_args, **_kwargs):
            pytest.fail("RPC must not run for an invalid envelope")

    async def fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=UnexpectedSupabase()))

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    request = _request()
    request["workspace_id"] = "workspace-b"
    consumer = EventConsumer()
    assert consumer._handle_scheduled_content_mission_request(request) is False


def test_event_consumer_durably_holds_permanent_inbox_conflict(monkeypatch):
    calls = []

    class FakeRpc:
        def __init__(self, result):
            self.result = result

        def execute(self):
            return SimpleNamespace(data=self.result)

    class FakeSupabase:
        def rpc(self, name, args):
            calls.append((name, args))
            if name == "record_director_scheduled_mission_request":
                return FakeRpc({
                    "received": False,
                    "error": "idempotency_fingerprint_conflict",
                })
            if name == "record_director_scheduled_mission_intake_hold":
                return FakeRpc({
                    "held": True,
                    "status": "held_for_reconciliation",
                    "reason_code": "idempotency_fingerprint_conflict",
                })
            pytest.fail(f"unexpected RPC: {name}")

    async def fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    request = _request()
    consumer = EventConsumer()
    assert consumer._handle_scheduled_content_mission_request(request) is True
    assert [name for name, _args in calls] == [
        "record_director_scheduled_mission_request",
        "record_director_scheduled_mission_intake_hold",
    ]
    hold_request = calls[1][1]["p_request"]
    assert hold_request["request_id"] == request["request_id"]
    assert calls[1][1]["p_reason_code"] == "idempotency_fingerprint_conflict"


def test_event_consumer_keeps_conflict_retryable_if_hold_is_not_durable(monkeypatch):
    class FakeRpc:
        def __init__(self, result):
            self.result = result

        def execute(self):
            return SimpleNamespace(data=self.result)

    class FakeSupabase:
        def rpc(self, name, _args):
            if name == "record_director_scheduled_mission_request":
                return FakeRpc({
                    "received": False,
                    "error": "automation_job_scope_or_state_mismatch",
                })
            return FakeRpc({"held": False, "error": "hold_identity_invalid"})

    async def fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    consumer = EventConsumer()
    assert consumer._handle_scheduled_content_mission_request(_request()) is False



def test_event_consumer_keeps_request_retryable_until_proposal_is_durable(monkeypatch):
    class FakeRpc:
        def execute(self):
            return SimpleNamespace(data={
                "received": True,
                "replayed": False,
                "request_id": _request()["request_id"],
                "status": "received",
            })

    class FakeSupabase:
        def rpc(self, *_args, **_kwargs):
            return FakeRpc()

    director = SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    async def fake_get_director():
        return director

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    class RetryableProposalProcessor:
        def __init__(self, **_kwargs):
            pass

        async def process(self, _request):
            return False

    import services.director.scheduled_mission_processor as processor_module
    monkeypatch.setattr(
        processor_module,
        "ScheduledMissionProposalProcessor",
        RetryableProposalProcessor,
    )

    consumer = EventConsumer()
    assert consumer._handle_scheduled_content_mission_request(_request()) is False



def test_event_consumer_persists_manual_request_without_automation_job(monkeypatch):
    from uuid import uuid4
    from services.director.scheduled_mission_requests import build_manual_mission_request

    calls = []

    class FakeRpc:
        def execute(self):
            return SimpleNamespace(data={
                "received": True,
                "replayed": False,
                "request_id": request["request_id"],
                "status": "received",
            })

    class FakeSupabase:
        def rpc(self, name, args):
            calls.append((name, args))
            return FakeRpc()

    director = SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    async def fake_get_director():
        return director

    import services.director as director_package
    monkeypatch.setattr(director_package, "get_director", fake_get_director)

    processed = []

    class FakeProposalProcessor:
        def __init__(self, **_kwargs):
            pass

        async def process(self, value):
            processed.append(dict(value))
            return True

    import services.director.scheduled_mission_processor as processor_module
    monkeypatch.setattr(
        processor_module, "ScheduledMissionProposalProcessor", FakeProposalProcessor
    )

    request = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Prepare a content proposal.",
        expected_outcome="A reviewable draft; no publication.",
        request_nonce=str(uuid4()),
    )
    request["_nerve"] = {
        "workspace_id": request["workspace_id"],
        "brand_id": request["brand_id"],
        "correlation_id": request["correlation_id"],
        "event_name": "director.scheduled_content_mission.requested",
    }
    consumer = EventConsumer()
    assert consumer._handle_scheduled_content_mission_request(request) is True
    assert calls[0][0] == "record_director_manual_mission_request"
    persisted = calls[0][1]["p_request"]
    assert "automation_job_id" not in persisted
    assert "scheduled_slot" not in persisted
    assert persisted["trigger_source"] == "manual"
    assert processed[0]["request_id"] == request["request_id"]
