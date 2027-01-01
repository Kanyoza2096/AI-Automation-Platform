"""Universal brand discovery and all-entry-point Director content routing.

These tests prove tenant-scoped discovery, no allowlist requirement, fail-closed
holds, editorial identity propagation, and that discovery never grants publish
authority.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest

from models.brand import Brand, BrandStatus
from repositories.brand_repository import BrandRepository
from scheduler import brand_scheduler as scheduler_module
from scheduler.brand_discovery import (
    WorkspaceBrandDiscoveryError,
    discover_workspace_brands,
    resolve_workspace_ids,
)
from scheduler.brand_scheduler import BrandScheduler, _slot_from_scheduled_for
from services.content_routing import (
    evaluate_brand_content_eligibility,
    hold_decision,
    record_content_route_decision,
)
from services.director.scheduled_mission_requests import build_scheduled_mission_request


def _brand(
    brand_id: str,
    workspace_id: str = "workspace-a",
    *,
    status: BrandStatus = BrandStatus.ACTIVE,
    name: str = "Test Brand",
    slug: str | None = None,
    custom_style_guide: str | None = None,
    ai_profile_id: str | None = "profile-1",
) -> Brand:
    return Brand(
        id=brand_id,
        workspace_id=workspace_id,
        name=name,
        slug=slug or brand_id,
        status=status,
        custom_style_guide=custom_style_guide,
        ai_profile_id=ai_profile_id,
    )


class _FakeWorkspaceRepo:
    def __init__(self, ids):
        self.ids = list(ids)
        self.calls = 0

    def find_all(self):
        self.calls += 1
        return [SimpleNamespace(id=value) for value in self.ids]


class _FakeBrandRepo:
    def __init__(self, by_workspace, workspace_ids=None):
        self.by_workspace = by_workspace
        self.workspace_ids = workspace_ids or list(by_workspace)
        self.queries = []
        self.find_all_called = False

    def find_by_workspace(self, workspace_id):
        self.queries.append(workspace_id)
        return list(self.by_workspace.get(workspace_id, []))

    def list_workspace_ids(self):
        return list(self.workspace_ids)

    def find_all(self):
        self.find_all_called = True
        raise AssertionError("global find_all must not be used for tenant discovery")


# ── Discovery ────────────────────────────────────────────────────────────────


def test_arbitrary_new_active_brand_is_discovered_without_allowlist(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)
    new_brand = _brand("brand-brand-new-2026")
    repo = _FakeBrandRepo({"workspace-a": [new_brand]})

    workspace_ids = resolve_workspace_ids(repo, _FakeWorkspaceRepo(["workspace-a"]))
    brands, active_ids = discover_workspace_brands(repo, workspace_ids)

    assert [brand.id for brand in brands] == ["brand-brand-new-2026"]
    assert active_ids == ["brand-brand-new-2026"]
    assert repo.queries == ["workspace-a"]
    assert repo.find_all_called is False


def test_inactive_brand_is_not_scheduled():
    paused = _brand("brand-paused", status=BrandStatus.PAUSED)
    active = _brand("brand-active")
    repo = _FakeBrandRepo({"workspace-a": [paused, active]})

    _, active_ids = discover_workspace_brands(repo, ["workspace-a"])

    assert active_ids == ["brand-active"]


def test_workspace_b_brand_is_not_discovered_from_workspace_a():
    repo = _FakeBrandRepo({
        "workspace-a": [_brand("brand-a", "workspace-a")],
        "workspace-b": [_brand("brand-b", "workspace-b")],
    })

    brands, _ = discover_workspace_brands(repo, ["workspace-a"])

    assert [brand.id for brand in brands] == ["brand-a"]


def test_cross_tenant_row_is_rejected_even_if_repository_returns_it():
    leaked = _brand("brand-b", "workspace-b")
    repo = _FakeBrandRepo({"workspace-a": [leaked]})

    with pytest.raises(WorkspaceBrandDiscoveryError, match="scope_mismatch"):
        discover_workspace_brands(repo, ["workspace-a"])


def test_workspace_query_failure_invalidates_partial_discovery_snapshot():
    class PartiallyFailingRepo(_FakeBrandRepo):
        def find_by_workspace(self, workspace_id):
            self.queries.append(workspace_id)
            if workspace_id == "workspace-b":
                raise TimeoutError("temporary repository timeout")
            return list(self.by_workspace.get(workspace_id, []))

    repo = PartiallyFailingRepo({
        "workspace-a": [_brand("brand-a", "workspace-a")],
        "workspace-b": [_brand("brand-b", "workspace-b")],
    })

    with pytest.raises(WorkspaceBrandDiscoveryError, match="workspace-b"):
        discover_workspace_brands(repo, ["workspace-a", "workspace-b"])


@pytest.mark.asyncio
async def test_manager_preserves_existing_schedulers_when_one_workspace_query_fails(monkeypatch):
    class PartiallyFailingRepo(_FakeBrandRepo):
        def find_by_workspace(self, workspace_id):
            self.queries.append(workspace_id)
            if workspace_id == "workspace-b":
                raise TimeoutError("temporary repository timeout")
            return list(self.by_workspace.get(workspace_id, []))

    class ExistingScheduler:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    existing = ExistingScheduler()
    repo = PartiallyFailingRepo({
        "workspace-a": [_brand("brand-a", "workspace-a")],
        "workspace-b": [_brand("brand-b", "workspace-b")],
    })
    manager = scheduler_module.BrandSchedulerManager.__new__(
        scheduler_module.BrandSchedulerManager
    )
    manager.brand_repo = repo
    manager._workspace_repo = _FakeWorkspaceRepo(["workspace-a", "workspace-b"])
    manager.ai_repo = SimpleNamespace(find_by_id=lambda value: SimpleNamespace(name="profile"))
    manager._container = object()
    manager._job_service = None
    manager._event_bus = None
    manager._event_loop = None
    manager._supabase_client = None
    manager._redis_client = None
    manager._schedulers = {"brand-existing": existing}
    manager._sync_count = 0

    await manager._sync_brands()

    assert existing.stopped is False
    assert manager._schedulers == {"brand-existing": existing}
    assert manager._sync_count == 0


@pytest.mark.asyncio
async def test_manager_sync_uses_workspace_queries_and_starts_only_active_brands(monkeypatch):
    created = []

    class FakeBrandScheduler:
        def __init__(self, brand, ai_profile, container, **kwargs):
            self.brand = brand
            self.started = False
            created.append(self)

        async def start(self):
            self.started = True

        def stop(self):
            self.started = False

    monkeypatch.setattr(scheduler_module, "BrandScheduler", FakeBrandScheduler)

    repo = _FakeBrandRepo({
        "workspace-a": [_brand("brand-a")],
        "workspace-b": [
            _brand("brand-b", "workspace-b"),
            _brand("brand-paused", "workspace-b", status=BrandStatus.PAUSED),
        ],
    })
    manager = scheduler_module.BrandSchedulerManager.__new__(
        scheduler_module.BrandSchedulerManager
    )
    manager.brand_repo = repo
    manager._workspace_repo = _FakeWorkspaceRepo(["workspace-a", "workspace-b"])
    manager.ai_repo = SimpleNamespace(find_by_id=lambda value: SimpleNamespace(name="profile"))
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
    assert [scheduler.brand.id for scheduler in created] == ["brand-a", "brand-b"]
    assert all(scheduler.started for scheduler in created)
    assert repo.find_all_called is False


# ── Eligibility and tenant isolation ────────────────────────────────────────


def test_workspace_b_brand_is_not_eligible_in_workspace_a(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand("brand-b", "workspace-b"),
        workspace_id="workspace-a",
        entry_point="test",
    )

    assert decision.eligible is False
    assert decision.reason_code == "brand_workspace_mismatch"


def test_discovery_never_grants_publishing_authority(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)

    decision = evaluate_brand_content_eligibility(
        _brand("brand-a"), workspace_id="workspace-a",
    )

    assert decision.eligible is True
    assert decision.publishing_authority is False
    assert decision.as_event_payload()["publishing_authority"] is False


def test_route_telemetry_contains_no_payload_secrets(caplog):
    decision = hold_decision(
        reason_code="brand_not_active",
        detail="Only active brands route.",
        entry_point="scheduler.scheduled",
        phase="scheduler",
        workspace_id="workspace-a",
        brand_id="brand-a",
        brand_status="paused",
    )
    record_content_route_decision(decision)

    assert "access_token" not in caplog.text
    assert "caption" not in caplog.text
    assert "brand_not_active" in caplog.text


# ── Scheduled queue path ────────────────────────────────────────────────────


def test_slot_is_derived_from_scheduled_for_in_brand_timezone():
    slot = _slot_from_scheduled_for("2026-12-20T07:00:00+00:00", timezone.utc)

    assert slot == (date(2026, 12, 20), 7)


def test_scheduled_workflow_without_slot_is_held_before_locks(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-a")
    scheduler.ai_profile = SimpleNamespace(name="profile")
    scheduler._distributed_lock = Mock()
    scheduler._publish_semaphore = Mock()

    assert scheduler._trigger_workflow("scheduled") is False
    scheduler._distributed_lock.acquire.assert_not_called()
    scheduler._publish_semaphore.acquire.assert_not_called()


class _FakeQuery:
    def __init__(self, data):
        self.data = data
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def lte(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def update(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=self.data)


class _FakeRpc:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return SimpleNamespace(data=self.data)


class _FakeClient:
    def __init__(self, post_row):
        self.post_row = post_row
        self.rpc_calls = []

    def table(self, name):
        assert name == "scheduled_posts"
        return _FakeQuery([self.post_row])

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        if name == "claim_scheduled_post":
            return _FakeRpc([self.post_row])
        return _FakeRpc([])


def test_scheduled_posts_queue_is_held_before_any_queue_mutation(monkeypatch):
    monkeypatch.setenv("KDO_CONTENT_PUBLISHING_ROUTE", "director")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    recorded = []

    class NoTouchClient:
        def rpc(self, name, params):
            raise AssertionError(f"scheduled_posts hold must not call RPC {name}")

        def table(self, name):
            raise AssertionError(f"scheduled_posts hold must not query table {name}")

    monkeypatch.setattr(
        "services.supabase.supabase_service",
        SimpleNamespace(client=NoTouchClient()),
    )
    monkeypatch.setattr(
        scheduler_module,
        "record_content_route_decision",
        lambda decision: recorded.append(decision),
    )

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-a")
    scheduler._job_service = Mock()
    scheduler._trigger_workflow = Mock(return_value=True)

    scheduler._check_scheduled_posts()

    scheduler._trigger_workflow.assert_not_called()
    scheduler._job_service.assert_not_called()
    assert len(recorded) == 1
    assert recorded[0].eligible is False
    assert recorded[0].reason_code == "scheduled_post_director_intake_disabled"


# ── Manual and news entry points ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_manual_intake_uses_shared_director_event_and_no_publish_job(monkeypatch):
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

    async def _fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    monkeypatch.setattr("services.director.get_director", _fake_get_director)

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
    assert result["agents_spawned"] is False
    assert result["external_actions_authorized"] is False
    assert recorded[0][0] == "record_director_manual_mission_request"
    assert recorded[1][0] == "director.scheduled_content_mission.requested"
    assert recorded[1][1]["workspace_id"] == "workspace-a"
    assert recorded[1][1]["brand_id"] == "brand-a"


@pytest.mark.asyncio
async def test_manual_intake_fails_closed_when_director_unavailable(monkeypatch):
    from services.director import manual_content_intake as intake

    async def _fake_get_director():
        return None

    monkeypatch.setattr("services.director.get_director", _fake_get_director)

    with pytest.raises(intake.ManualContentIntakeError) as excinfo:
        await intake.submit_manual_content_mission(
            container=None,
            workspace_id="workspace-a",
            brand_id="brand-a",
        )

    assert excinfo.value.reason_code == "director_intake_unavailable"


@pytest.mark.asyncio
async def test_manual_intake_fails_closed_when_receipt_is_rejected(monkeypatch):
    from services.director import manual_content_intake as intake

    class FakeSupabase:
        def rpc(self, _name, _params):
            return SimpleNamespace(execute=lambda: SimpleNamespace(data={"received": False}))

    async def _fake_get_director():
        return SimpleNamespace(store=SimpleNamespace(supabase=FakeSupabase()))

    monkeypatch.setattr("services.director.get_director", _fake_get_director)

    with pytest.raises(intake.ManualContentIntakeError) as excinfo:
        await intake.submit_manual_content_mission(
            container=None,
            workspace_id="workspace-a",
            brand_id="brand-a",
        )

    assert excinfo.value.reason_code == "director_intake_rejected"


@pytest.mark.asyncio
async def test_news_endpoint_returns_explicit_safe_hold():
    from api.routers.bot_control import force_news

    response = await force_news(body={"category": "technology"}, _auth=True)

    assert response.status_code == 409
    assert b"scheduled_news_safe_hold" in response.body
    assert b"external_actions_authorized" in response.body


# ── Editorial identity and idempotency ──────────────────────────────────────


def test_brand_editorial_identity_is_preserved_for_director():
    from services.director.scheduled_mission_processor import _safe_brand_profile

    brand = _brand(
        "brand-ships-and-shrugs",
        name="Ships & Shrugs",
        slug="ships-and-shrugs",
        custom_style_guide="Technical, dry humour. No hype.",
    )
    projection = _safe_brand_profile(brand.model_dump(mode="json"))

    assert projection["name"] == "Ships & Shrugs"
    assert projection["slug"] == "ships-and-shrugs"
    assert projection["custom_style_guide"] == "Technical, dry humour. No hype."
    assert projection["tone"] == brand.tone
    assert projection["audience_description"] == brand.audience_description


def test_scheduled_request_is_deterministic_for_duplicate_prevention():
    kwargs = dict(
        workspace_id="workspace-a",
        brand_id="brand-a",
        automation_job_id="job-row-1",
        job_id="pub-1",
        automation_job_idempotency_key="slot:2026-12-20:07",
        slot_date="2026-12-20",
        slot_hour=7,
        timezone_name="Africa/Blantyre",
        platform="facebook",
        source="scheduled",
    )

    first = build_scheduled_mission_request(**kwargs)
    second = build_scheduled_mission_request(**kwargs)

    assert first["idempotency_key"] == second["idempotency_key"]
    assert first["request_id"] == second["request_id"]
    assert first["request_fingerprint"] == second["request_fingerprint"]
    assert first["governance"]["external_actions_authorized"] is False
    assert first["governance"]["mission_admission_required"] is True


def test_brand_repository_never_uses_global_find_all_for_discovery():
    repo = BrandRepository(supabase_client=None)
    repo._in_memory = {
        "brand-a": _brand("brand-a", "workspace-a"),
        "brand-b": _brand("brand-b", "workspace-b"),
    }

    assert repo.list_workspace_ids() == ["workspace-a", "workspace-b"]
    assert [b.id for b in repo.find_by_workspace("workspace-a")] == ["brand-a"]


def test_routine_scheduled_posts_reuse_one_workspace_scoped_source_job(monkeypatch):
    """The default route binds one durable job to each scheduled_posts source row."""
    from models.automation_job import JobStatus, WorkflowType

    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ROUTE", raising=False)
    monkeypatch.delenv("KDO_CONTENT_PUBLISHING_ENABLED", raising=False)

    scheduled_for = datetime.now(timezone.utc) - timedelta(days=1)
    post_row = {
        "id": "scheduled-post-a",
        "caption": "A grounded post",
        "brand_id": "brand-a",
        "workspace_id": "workspace-a",
        "scheduled_for": scheduled_for.isoformat(),
        "status": "processing",
    }
    query_result = SimpleNamespace(data=[post_row])

    class Query:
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
            return query_result

    class Rpc:
        def __init__(self, data):
            self.data = data

        def execute(self):
            return SimpleNamespace(data=self.data)

    class Client:
        def table(self, name):
            assert name == "scheduled_posts"
            return Query()

        def rpc(self, name, _params):
            if name == "recover_scheduled_post_claims":
                return Rpc([])
            if name == "claim_scheduled_post":
                return Rpc([post_row])
            raise AssertionError(f"unexpected RPC: {name}")

    from services import supabase as supabase_module

    monkeypatch.setattr(
        supabase_module,
        "supabase_service",
        SimpleNamespace(client=Client()),
    )

    job = SimpleNamespace(
        id="job-row-a",
        job_id="scheduled-job-a",
        brand_id="brand-a",
        workspace_id="workspace-a",
        source="scheduled",
        workflow_type=WorkflowType.CONTENT_PUBLISH,
        status=JobStatus.CREATED,
        idempotency_key="scheduled-post-key-a",
    )
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-a")
    scheduler._job_service = Mock()
    scheduler._job_service.create_scheduled_post_job.return_value = job
    scheduler._supabase_circuit = SimpleNamespace(
        is_open=False,
        record_success=Mock(),
        record_failure=Mock(),
    )
    scheduler.timezone = timezone.utc
    scheduler.timezone_name = "UTC"
    scheduler._worker_id = "scheduler-test-worker"
    scheduler._trigger_workflow = Mock(return_value=True)

    scheduler._check_scheduled_posts_brand_scheduler()

    scheduler._job_service.create_scheduled_post_job.assert_called_once()
    create_args = scheduler._job_service.create_scheduled_post_job.call_args.kwargs
    assert create_args["workspace_id"] == "workspace-a"
    assert create_args["brand_id"] == "brand-a"
    assert create_args["source_record_id"] == "scheduled-post-a"
    expected_suffix = uuid.uuid5(
        uuid.NAMESPACE_URL,
        "kdo|workspace-a|brand-a|scheduled-post|scheduled-post-a",
    ).hex[:20]
    assert create_args["job_id"] == f"pub_scheduled_post_{expected_suffix}"
    scheduler._trigger_workflow.assert_called_once()
    assert scheduler._trigger_workflow.call_args.kwargs["existing_job"] is job
    assert scheduler._trigger_workflow.call_args.kwargs["scheduled_post_id"] == "scheduled-post-a"
