"""Global Facebook plugin health is runtime-scoped, not tenant-account health."""
import time


def test_facebook_global_health_reports_runtime_without_claiming_account_probe():
    from plugins.facebook.plugin import FacebookPlugin

    plugin = FacebookPlugin(facebook_service=object())

    result = plugin.health_check()

    assert result["status"] == "healthy"
    assert result["scope"] == "plugin_runtime"
    assert result["active"] is True
    assert result["account_health"] == "tenant_scoped"
    assert result["credential_probe"] == "not_performed"


def test_stopped_facebook_plugin_is_degraded():
    from plugins.facebook.plugin import FacebookPlugin

    plugin = FacebookPlugin(facebook_service=object())
    plugin.stop()

    result = plugin.health_check()

    assert result["status"] == "degraded"
    assert result["active"] is False


def test_health_monitor_ignores_only_its_own_metaengine_feedback_cycle():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._checks_completed = 1
    monitor._last_health_check_time = time.monotonic()
    monitor._last_health_snapshot = {
        "Redis": "ok",
        "Supabase": "ok",
        "Gemini": "ok",
        "Plugin:facebook": "ok",
        "health_monitor": "unknown",
        "meta_engine": "unknown",
    }
    monitor._last_service_diagnostics = {
        "meta_engine": {
            "degraded_engines": ["health_monitor"],
            "unknown_engines": [],
            "offline_engines": [],
        }
    }

    result = monitor.health_check()

    assert result["status"] == "healthy"


def test_health_monitor_ignores_metaengine_unknown_only_from_health_monitor():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._checks_completed = 1
    monitor._last_health_check_time = time.monotonic()
    monitor._last_health_snapshot = {
        "Redis": "ok",
        "Supabase": "ok",
        "Gemini": "ok",
        "Plugin:facebook": "ok",
        "health_monitor": "unknown",
        "meta_engine": "unknown",
    }
    monitor._last_service_diagnostics = {
        "meta_engine": {
            "degraded_engines": [],
            "unknown_engines": ["health_monitor"],
            "offline_engines": [],
        }
    }

    result = monitor.health_check()

    assert result["status"] == "healthy"


def test_health_monitor_still_degrades_for_independent_unknown_services():
    from services.health_monitor_service import HealthMonitorService

    monitor = HealthMonitorService(container=None)
    monitor._checks_completed = 1
    monitor._last_health_check_time = time.monotonic()
    monitor._last_health_snapshot = {
        "Redis": "ok",
        "Supabase": "ok",
        "Gemini": "ok",
        "Plugin:facebook": "ok",
        "Plugin:other": "unknown",
        "health_monitor": "unknown",
        "meta_engine": "unknown",
    }
    monitor._last_service_diagnostics = {
        "meta_engine": {
            "degraded_engines": ["health_monitor"],
            "unknown_engines": [],
            "offline_engines": [],
        }
    }

    result = monitor.health_check()

    assert result["status"] == "degraded"
    assert result["unknown_services"] == 1
    assert result["unknown_service_names"] == ["Plugin:other"]
