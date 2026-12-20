from types import SimpleNamespace

from scheduler.brand_scheduler import BrandSchedulerManager


def test_manager_rebinds_existing_schedulers_to_container_services(monkeypatch):
    from services.job_service import JobService
    from core.redis_client import UpstashRedisClient

    job_service = object()
    redis_client = object()

    class Container:
        def try_resolve(self, service_type):
            if service_type is JobService:
                return job_service
            if service_type is UpstashRedisClient:
                return redis_client
            return None

    # Avoid creating a real Supabase client in this dependency-wiring unit test.
    import services.supabase
    monkeypatch.setattr(
        services.supabase,
        "get_service_client_from_settings",
        lambda: None,
    )

    scheduler = SimpleNamespace(
        _job_service=None,
        _distributed_lock=SimpleNamespace(redis=None),
    )
    manager = BrandSchedulerManager.__new__(BrandSchedulerManager)
    manager._schedulers = {"brand-1": scheduler}

    manager.set_container(Container())

    assert scheduler._job_service is job_service
    assert scheduler._distributed_lock.redis is redis_client

def test_manager_does_not_erase_existing_dependencies_when_resolution_is_empty(monkeypatch):
    existing_job_service = object()
    existing_redis_client = object()

    class Container:
        def try_resolve(self, service_type):
            return None

    import services.supabase
    monkeypatch.setattr(
        services.supabase,
        "get_service_client_from_settings",
        lambda: None,
    )

    scheduler = SimpleNamespace(
        _job_service=existing_job_service,
        _distributed_lock=SimpleNamespace(redis=existing_redis_client),
    )
    manager = BrandSchedulerManager.__new__(BrandSchedulerManager)
    manager._schedulers = {"brand-1": scheduler}

    manager.set_container(Container())

    assert scheduler._job_service is existing_job_service
    assert scheduler._distributed_lock.redis is existing_redis_client


def test_disabled_routing_holds_before_selecting_a_publish_factory(monkeypatch):
    from scheduler.brand_scheduler import BrandScheduler

    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "false")

    for platform in ("website", "facebook"):
        selected = []

        class Container:
            def resolve(self, name):
                selected.append(name)
                return lambda **kwargs: object()

        scheduler = BrandScheduler.__new__(BrandScheduler)
        scheduler.brand = SimpleNamespace(
            id=f"brand-{platform}",
            name=f"Brand {platform}",
            workspace_id="workspace-1",
            platform=platform,
            status="active",
        )
        scheduler.ai_profile = None
        scheduler._container = Container()
        scheduler._job_service = object()
        scheduler._distributed_lock = SimpleNamespace(
            acquire=lambda **kwargs: True, release=lambda: None
        )
        scheduler._publish_semaphore = SimpleNamespace(
            acquire=lambda blocking=False: True, release=lambda: None
        )
        scheduler._emit = lambda *args, **kwargs: None

        # A disabled global control is a safe hold: no factory is selected and
        # no workflow is executed.
        assert scheduler._trigger_workflow(source="routing-test") is False
        assert selected == []
