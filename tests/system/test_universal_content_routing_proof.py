"""Phase 5 proof: universal brand discovery and content-entry convergence.

This suite composes the real Phase 4 routing modules on deterministic
in-process doubles. It proves the programme-level contract:

- active brands are discovered per workspace, without an allowlist;
- inactive and cross-tenant brands never enter a workspace scheduler;
- scheduled slots, the scheduled_posts queue, manual intake and news converge
  on the shared Director route or an explicit safe hold;
- Director unavailability and ineligible brands fail closed without a legacy
  direct publish;
- discovery is not publishing authority, and editorial identity survives.
"""
from __future__ import annotations

from datetime import date, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from models.brand import Brand, BrandStatus
from scheduler import brand_scheduler as scheduler_module
from scheduler.brand_discovery import discover_workspace_brands, resolve_workspace_ids
from scheduler.brand_scheduler import BrandScheduler
from services.content_routing import evaluate_brand_content_eligibility
from services.director.scheduled_mission_processor import _safe_brand_profile
from services.director.scheduled_mission_requests import build_scheduled_mission_request


def _brand(
    brand_id: str,
    workspace_id: str,
    *,
    status: BrandStatus = BrandStatus.ACTIVE,
    name: str = "Test Brand",
    slug: str | None = None,
    custom_style_guide: str | None = None,
) -> Brand:
    return Brand(
        id=brand_id,
        workspace_id=workspace_id,
        name=name,
        slug=slug or brand_id,
        status=status,
        custom_style_guide=custom_style_guide,
        ai_profile_id="profile-1",
    )


class _WorkspaceRepo:
    def __init__(self, ids):
        self.ids = list(ids)

    def find_all(self):
        return [SimpleNamespace(id=value) for value in self.ids]


class _BrandRepo:
    def __init__(self, by_workspace):
        self.by_workspace = by_workspace
        self.queries: list[str] = []
        self.global_read = False

    def find_by_workspace(self, workspace_id):
        self.queries.append(workspace_id)
        return list(self.by_workspace.get(workspace_id, []))

    def list_workspace_ids(self):
        return list(self.by_workspace)

    def find_all(self):
        self.global_read = True
        raise AssertionError("tenant discovery must not use a global brand read")


@pytest.mark.asyncio
async def test_new_active_brand_is_discovered_per_workspace_without_allowlist(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)
    created = []

    class FakeScheduler:
        def __init__(self, brand, ai_profile, container, **_kwargs):
            self.brand = brand
            self.started = False
            created.append(self)

        async def start(self):
            self.started = True

        def stop(self):
            self.started = False

    monkeypatch.setattr(scheduler_module, "BrandScheduler", FakeScheduler)
    repo = _BrandRepo({
        "workspace-a": [_brand("brand-new", "workspace-a")],
        "workspace-b": [
            _brand("brand-b", "workspace-b"),
            _brand("brand-paused", "workspace-b", status=BrandStatus.PAUSED),
        ],
    })
    manager = scheduler_module.BrandSchedulerManager.__new__(
        scheduler_module.BrandSchedulerManager
    )
    manager.brand_repo = repo
    manager._workspace_repo = _WorkspaceRepo(["workspace-a", "workspace-b"])
    manager.ai_repo = SimpleNamespace(find_by_id=lambda _value: SimpleNamespace(name="profile"))
    manager._container = object()
    manager._job_service = None
    manager._event_bus = None
    manager._event_loop = None
    manager._supabase_client = None
    manager._redis_client = None
    manager._schedulers = {}
    manager._sync_count = 0

    await manager._sync_brands()

    assert sorted(repo.queries) == ["workspace-a", "workspace-b"]
    assert [scheduler.brand.id for scheduler in created] == ["brand-new", "brand-b"]
    assert repo.global_read is False
    assert all(scheduler.started for scheduler in created)


def test_cross_tenant_row_is_rejected_by_discovery():
    leaked = _brand("brand-b", "workspace-b")
    repo = _BrandRepo({"workspace-a": [leaked]})

    workspace_ids = resolve_workspace_ids(repo, _WorkspaceRepo(["workspace-a"]))
    brands, active_ids = discover_workspace_brands(repo, workspace_ids)

    assert brands == []
    assert active_ids == []


class _Query:
    def __init__(self, data):
        self.data = data

    def select(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def lte(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def update(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=self.data)


class _Rpc:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return SimpleNamespace(data=self.data)


class _ScheduledPostClient:
    def __init__(self, row):
        self.row = row

    def table(self, name):
        assert name == "scheduled_posts"
        return _Query([self.row])

    def rpc(self, name, _params):
        assert name == "claim_scheduled_post"
        return _Rpc([self.row])


def test_scheduled_posts_queue_uses_the_slot_aware_director_path(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    row = {
        "id": "post-1",
        "caption": "caption",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "scheduled_for": "2026-12-20T07:00:00+00:00",
    }
    monkeypatch.setattr(
        "services.supabase.supabase_service",
        SimpleNamespace(client=_ScheduledPostClient(row)),
    )
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-a", "workspace-a")
    scheduler.ai_profile = SimpleNamespace(name="profile")
    scheduler._job_service = Mock()
    scheduler._supabase_circuit = Mock(is_open=False)
    scheduler.timezone = timezone.utc
    scheduler.timezone_name = "UTC"
    scheduler._worker_id = "worker-1"
    scheduler._trigger_workflow = Mock(return_value=True)

    scheduler._check_scheduled_posts()

    scheduler._trigger_workflow.assert_called_once()
    _, kwargs = scheduler._trigger_workflow.call_args
    assert kwargs["today"] == date(2026, 12, 20)
    assert kwargs["hour"] == 7
    assert kwargs["scheduled_post_id"] == "post-1"


def test_inactive_brand_is_held_before_any_publish_lock(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-paused", "workspace-a", status=BrandStatus.PAUSED)
    scheduler.ai_profile = SimpleNamespace(name="profile")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()

    assert scheduler._trigger_workflow("scheduled", today=date(2026, 12, 20), hour=7) is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


@pytest.mark.asyncio
async def test_manual_intake_enters_director_without_creating_a_publish_job(monkeypatch):
    from services.director import manual_content_intake as intake

    recorded = []

    class FakeSupabase:
        def rpc(self, name, params):
            recorded.append((name, params))
            return SimpleNamespace(execute=lambda: SimpleNamespace(
                data={"received": True, "replayed": False}
            ))

    class FakeEventBus:
        async def publish_event(self, name, payload, source=None):
            recorded.append((name, payload, source))
            return "event-1"

    class FakeContainer:
        def try_resolve(self, _type):
            return FakeEventBus()

    async def _director():
        return SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    monkeypatch.setattr("services.director.get_director", _director)

    result = await intake.submit_manual_content_mission(
        container=FakeContainer(),
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Write about grace.",
    )

    assert result["ok"] is True
    assert result["publishing_job_created"] is False
    assert result["mission_admitted"] is False
    assert result["external_actions_authorized"] is False
    assert recorded[0][0] == "record_director_manual_mission_request"
    assert recorded[1][0] == "director.scheduled_content_mission.requested"
    assert recorded[1][1]["workspace_id"] == "workspace-a"


@pytest.mark.asyncio
async def test_manual_intake_fails_closed_when_director_is_unavailable(monkeypatch):
    from services.director import manual_content_intake as intake

    async def _director():
        return None

    monkeypatch.setattr("services.director.get_director", _director)

    with pytest.raises(intake.ManualContentIntakeError) as excinfo:
        await intake.submit_manual_content_mission(
            container=None, workspace_id="workspace-a", brand_id="brand-a",
        )

    assert excinfo.value.reason_code == "director_intake_unavailable"


@pytest.mark.asyncio
async def test_scheduled_news_remains_an_explicit_safe_hold():
    from api.routers.bot_control import force_news

    response = await force_news(body={"category": "technology"}, _auth=True)

    assert response.status_code == 409
    assert b"scheduled_news_safe_hold" in response.body
    assert b"external_actions_authorized" in response.body


def test_discovery_is_not_publishing_authority_and_identity_is_preserved(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    brand = _brand(
        "brand-ships",
        "workspace-a",
        name="Ships & Shrugs",
        slug="ships-and-shrugs",
        custom_style_guide="Technical, dry humour. No hype.",
    )

    decision = evaluate_brand_content_eligibility(brand, workspace_id="workspace-a")
    assert decision.eligible is True
    assert decision.publishing_authority is False

    projection = _safe_brand_profile(brand.model_dump(mode="json"))
    assert projection["name"] == "Ships & Shrugs"
    assert projection["slug"] == "ships-and-shrugs"
    assert projection["custom_style_guide"] == "Technical, dry humour. No hype."

    kwargs = dict(
        workspace_id="workspace-a",
        brand_id="brand-ships",
        automation_job_id="job-row-1",
        job_id="pub-1",
        automation_job_idempotency_key="slot:2026-12-20:07",
        slot_date="2026-12-20",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )
    assert (
        build_scheduled_mission_request(**kwargs)["idempotency_key"]
        == build_scheduled_mission_request(**kwargs)["idempotency_key"]
    )
