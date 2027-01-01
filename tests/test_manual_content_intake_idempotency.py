"""Regression tests for manual Director intake idempotency.

A client retry that presents the same ``Idempotency-Key`` must map to one
durable Director mission request (identical ``request_id`` and
``request_fingerprint``), so the inbox's ``ON CONFLICT`` dedupe collapses it.
Both manual entry points previously minted a fresh ``uuid4`` nonce per call and
ignored the key entirely, turning every retry into a new mission.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.director.scheduled_mission_requests import (
    build_manual_mission_request,
    derive_manual_request_nonce,
)

BRAND_ID = "brand-a"
WORKSPACE_ID = "workspace-a"


# ── Nonce derivation ─────────────────────────────────────────────────────────


def test_derive_nonce_is_deterministic_per_workspace_and_key():
    first = derive_manual_request_nonce(WORKSPACE_ID, "retry-key-1")
    again = derive_manual_request_nonce(WORKSPACE_ID, "retry-key-1")

    assert first == again
    assert first != derive_manual_request_nonce(WORKSPACE_ID, "retry-key-2")
    assert first != derive_manual_request_nonce("workspace-b", "retry-key-1")


def test_derive_nonce_requires_key_and_workspace():
    assert derive_manual_request_nonce(WORKSPACE_ID, None) is None
    assert derive_manual_request_nonce(WORKSPACE_ID, "   ") is None
    assert derive_manual_request_nonce("", "retry-key-1") is None


def test_same_key_and_payload_yield_identical_request_identity():
    common = dict(
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        platform="facebook",
        objective="Write about grace.",
        expected_outcome="A reviewable draft; no publication.",
        publication_intent=True,
    )
    first = build_manual_mission_request(
        request_nonce=derive_manual_request_nonce(WORKSPACE_ID, "retry-key-1"),
        **common,
    )
    second = build_manual_mission_request(
        request_nonce=derive_manual_request_nonce(WORKSPACE_ID, "retry-key-1"),
        **common,
    )

    assert first["request_id"] == second["request_id"]
    assert first["request_fingerprint"] == second["request_fingerprint"]
    assert first["idempotency_key"] == second["idempotency_key"]


# ── Intake helper ────────────────────────────────────────────────────────────


def _fake_director(supabase):
    async def _get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=supabase))

    return _get_director


class _RecordingSupabase:
    def __init__(self):
        self.rpc_calls = []

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        request = params["p_request"]
        receipt = {
            "received": True,
            "replayed": False,
            "request_id": request["request_id"],
            "status": "received",
        }
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=receipt))


class _FakeEventBus:
    async def publish_event(self, _name, _payload, source=None):
        return "event-1"


class _EventBusContainer:
    def try_resolve(self, _type):
        return _FakeEventBus()


@pytest.mark.asyncio
async def test_submit_manual_content_mission_dedupes_same_idempotency_key(monkeypatch):
    from services.director import manual_content_intake as intake

    supabase = _RecordingSupabase()
    monkeypatch.setattr("services.director.get_director", _fake_director(supabase))

    kwargs = dict(
        container=_EventBusContainer(),
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        platform="facebook",
        objective="Write about grace.",
    )

    first = await intake.submit_manual_content_mission(
        idempotency_key="retry-key-1", **kwargs
    )
    second = await intake.submit_manual_content_mission(
        idempotency_key="retry-key-1", **kwargs
    )

    assert first["ok"] is True
    assert first["request_id"] == second["request_id"]
    persisted = [params["p_request"] for _name, params in supabase.rpc_calls]
    assert persisted[0]["request_id"] == persisted[1]["request_id"]
    assert persisted[0]["request_fingerprint"] == persisted[1]["request_fingerprint"]


@pytest.mark.asyncio
async def test_submit_manual_content_mission_without_key_mints_new_requests(monkeypatch):
    from services.director import manual_content_intake as intake

    supabase = _RecordingSupabase()
    monkeypatch.setattr("services.director.get_director", _fake_director(supabase))

    kwargs = dict(
        container=_EventBusContainer(),
        workspace_id=WORKSPACE_ID,
        brand_id=BRAND_ID,
        platform="facebook",
        objective="Write about grace.",
    )

    first = await intake.submit_manual_content_mission(**kwargs)
    second = await intake.submit_manual_content_mission(**kwargs)

    assert first["request_id"] != second["request_id"]


# ── HTTP entry points pass the Idempotency-Key through ───────────────────────


class _FakeRepo:
    def __init__(self, value):
        self.find_by_id = Mock(return_value=value)


class _FakeContainer:
    def __init__(self, brand, profile):
        from repositories.ai_profile_repository import AIProfileRepository
        from repositories.brand_repository import BrandRepository

        self._map = {
            BrandRepository: _FakeRepo(brand),
            AIProfileRepository: _FakeRepo(profile),
        }

    def resolve(self, cls):
        return self._map[cls]

    def try_resolve(self, _cls):
        return _FakeEventBus()


class _FakeRequest:
    def __init__(self, workspace_id, headers=None):
        self.headers = dict(headers or {})
        self.state = SimpleNamespace(
            request_context=SimpleNamespace(workspace_id=workspace_id),
        )


def _brand():
    return SimpleNamespace(
        id=BRAND_ID,
        name="Test Brand",
        workspace_id=WORKSPACE_ID,
        status="active",
        ai_profile_id="profile-1",
        platform="facebook",
    )


@pytest.mark.asyncio
async def test_bot_post_forwards_idempotency_key_to_intake(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    from api.routers.bot_control import force_post

    supabase = _RecordingSupabase()
    monkeypatch.setattr("services.director.get_director", _fake_director(supabase))

    container = _FakeContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id=WORKSPACE_ID)
    )

    async def _call():
        return await force_post(
            request=_FakeRequest(WORKSPACE_ID, {"Idempotency-Key": "retry-key-1"}),
            body={"brand_id": BRAND_ID},
            container=container,
            _auth=SimpleNamespace(workspace_id=WORKSPACE_ID),
        )

    await _call()
    await _call()

    persisted = [params["p_request"] for _name, params in supabase.rpc_calls]
    assert len(persisted) == 2
    assert persisted[0]["request_id"] == persisted[1]["request_id"]


@pytest.mark.asyncio
async def test_workflow_trigger_forwards_idempotency_key_to_intake(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    from api.routers.workflows import workflow_trigger

    supabase = _RecordingSupabase()
    monkeypatch.setattr("services.director.get_director", _fake_director(supabase))

    container = _FakeContainer(
        _brand(), SimpleNamespace(name="profile", workspace_id=WORKSPACE_ID)
    )

    async def _call():
        return await workflow_trigger(
            request=_FakeRequest(WORKSPACE_ID, {"Idempotency-Key": "retry-key-9"}),
            body={"brand_id": BRAND_ID},
            container=container,
            _auth=SimpleNamespace(workspace_id=WORKSPACE_ID),
        )

    await _call()
    await _call()

    persisted = [params["p_request"] for _name, params in supabase.rpc_calls]
    assert len(persisted) == 2
    assert persisted[0]["request_id"] == persisted[1]["request_id"]
