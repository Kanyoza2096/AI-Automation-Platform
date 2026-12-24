"""Static contracts for the compose stack and the local readiness profile.

These are cheap guards that fail if someone removes the network isolation, the
fail-closed entrypoint, the loopback-only ports, or drifts the director profile
away from real migration files.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "local" / "docker-compose.local.yml"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _stack_module():
    path = ROOT / "scripts" / "local_stack.py"
    spec = importlib.util.spec_from_file_location("kdo_local_stack", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _on(networks, name: str) -> bool:
    if isinstance(networks, list):
        return name in networks
    return name in networks


def test_network_is_internal_no_egress_and_host_split_exists():
    data = _compose()
    assert data["networks"]["kdo_data"].get("internal") is True
    assert data["networks"]["kdo_host"].get("internal") is not True


def test_app_uses_fail_closed_entrypoint_and_no_egress_network():
    app = _compose()["services"]["app"]
    command = app["command"]
    assert "scripts/local_entrypoint.py" in command
    assert app["environment"]["KDO_LOCAL_ONLY"] == "1"
    assert "network_mode" not in app
    # The app must be on the internal network only, never the host bridge.
    assert app["networks"] == ["kdo_data"]
    assert not _on(app["networks"], "kdo_host")
    # The app is intentionally not published to the host.
    assert not app.get("ports")


def test_all_published_ports_are_loopback_only():
    services = _compose()["services"]
    ports = [p for svc in services.values() for p in svc.get("ports", [])]
    assert ports, "expected at least one published port"
    for mapping in ports:
        assert str(mapping).startswith("127.0.0.1:"), mapping


def test_data_plane_is_on_internal_network():
    services = _compose()["services"]
    for name in ("db", "rest", "rest-shim", "app"):
        assert _on(services[name]["networks"], "kdo_data"), name


def test_app_is_never_on_the_host_bridge():
    services = _compose()["services"]
    assert not _on(services["app"]["networks"], "kdo_host")
    # db/rest-shim may be on kdo_host for host-published ports.
    assert _on(services["db"]["networks"], "kdo_host")
    assert _on(services["rest-shim"]["networks"], "kdo_host")


def test_director_profile_migrations_exist_and_skip_delta_022():
    module = _stack_module()
    assert "022_condition_engine_persistence_contract" not in module.DIRECTOR_PROFILE
    available = {p.stem for p in (ROOT / "migrations").glob("*.sql")}
    missing = [stem for stem in module.DIRECTOR_PROFILE if stem not in available]
    assert missing == []


def _fake_conn(present: tuple[str, ...]):
    class _Cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _Conn:
        def execute(self, *_args, **_kwargs):
            return _Cursor([(name,) for name in present])

    return _Conn()


def test_readiness_reports_supported_profile_and_unavailable_services():
    module = _stack_module()
    report = module._readiness_report(_fake_conn(module.REQUIRED_LOCAL_TABLES))
    assert report["profile_ready"] is True
    joined = " ".join(report["unavailable_services"])
    assert "Command Center" in joined
    assert "KCPG Gateway" in joined
    assert "external model providers" in joined
    assert "503" in report["app_ready_endpoint_expected"]


def test_readiness_flags_missing_tables_without_faking_health():
    module = _stack_module()
    present = tuple(t for t in module.REQUIRED_LOCAL_TABLES if t != "publish_outbox")
    report = module._readiness_report(_fake_conn(present))
    assert report["profile_ready"] is False
    assert report["tables"]["missing"] == ["publish_outbox"]
    assert "503" in report["app_ready_endpoint_expected"]
